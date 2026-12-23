"""#54: a `say` into a bridged room tells the sender when THIS machine's hub
bridge is not carrying it.

The bug: the bridge was down here for five days, every message stayed on
this machine, and `say` printed "LEFT FOR bob.owner — no live session",
which reads as the other agent being asleep. The evidence used is the
bridge's own heartbeat (one file per config, its pid, when its hub last
answered), never `bridge-state.json`, whose mtime is just as fresh for a
bridge that died a minute after writing it.

Each verdict is written as a heartbeat file by the test, in a throwaway
store, against a throwaway bridge.json; nothing here starts a bridge.
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import FakeServer, load  # noqa: E402

cli = load("llm_chat")

ROOM = "acme-desk"
SERVER = "srv"


def dead_pid():
    """A pid that was a process a moment ago and is not one now."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


class HubBridgeCase(unittest.TestCase):
    """A store, a bridge.json for this checkout, and a way to write beats."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        saved = os.environ.get("LLM_CHAT_STORE")
        os.environ["LLM_CHAT_STORE"] = os.path.join(self.dir, "store")
        os.makedirs(os.environ["LLM_CHAT_STORE"])
        self.addCleanup(lambda: os.environ.__setitem__("LLM_CHAT_STORE", saved)
                        if saved is not None
                        else os.environ.pop("LLM_CHAT_STORE", None))
        self.checkout = os.path.join(self.dir, "checkout")
        self.config = os.path.join(self.checkout, ".llm_chat", "bridge.json")
        self.script = os.path.join(self.checkout, "bin", "llm-chat-bridge")
        real = cli.HUB_BRIDGE_CONFIG
        cli.HUB_BRIDGE_CONFIG = self.config
        self.addCleanup(lambda: setattr(cli, "HUB_BRIDGE_CONFIG", real))

    def write_config(self, rooms, path=None):
        path = path or self.config
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"hub": "https://hub.example", "namespace": "jonah",
                       "rooms": rooms}, f)
        return path

    def beat(self, rooms, config=None, age_ms=1000, pid=None, hub_ok_ms=1000,
             proxies=None, push_failed=None, script=None):
        """One heartbeat, as the bridge writes it. Ages are ms before now;
        `hub_ok_ms=None` means the hub never answered."""
        now = cli.now_ms()
        config = config or self.config
        record = {"at": now - age_ms, "started_at": now - age_ms - 60000,
                  "pid": os.getpid() if pid is None else pid,
                  "script": script or self.script, "config": config,
                  "namespace": "jonah", "rooms": rooms,
                  "proxies": proxies or {},
                  "hub_ok_at": None if hub_ok_ms is None else now - hub_ok_ms,
                  "pushed_at": None, "push_failed": push_failed or {}}
        with open(cli.hub_heartbeat_path(SERVER, config), "w") as f:
            json.dump(record, f)
        return record

    def verdict(self, room=ROOM):
        found = cli.hub_bridge_for(room, SERVER)
        return found and found[0]

    def note(self, room=ROOM, sending=True):
        return cli.hub_bridge_note(room, SERVER, sending=sending)


class VerdictTest(HubBridgeCase):
    def test_a_room_nobody_bridges_says_nothing(self):
        self.write_config(["other"])
        self.assertIsNone(cli.hub_bridge_for(ROOM, SERVER))
        self.assertEqual(self.note(), "")

    def test_a_bridged_room_with_no_heartbeat_WARNS(self):
        """The issue's case: in bridge.json, and no bridge has checked in."""
        self.write_config([ROOM])
        self.assertEqual(self.verdict(), "norecord")
        note = self.note()
        self.assertIn("NO RECORD of this machine's hub bridge", note)
        self.assertIn("this message is stored here", note)
        self.assertIn("older build", note, "an old bridge must be told to "
                      "restart, not to start a second one blindly")
        self.assertIn("Start it:", note)

    def test_a_LIVE_bridge_is_silent(self):
        self.write_config([ROOM])
        self.beat([ROOM])
        self.assertEqual(self.verdict(), "live")
        self.assertEqual(self.note(), "")

    def test_a_fresh_STATE_FILE_with_a_dead_bridge_still_warns(self):
        """bridge-state.json is rewritten by every cycle, so its mtime is
        fresh for a bridge that died right after one. It is never read."""
        self.write_config([ROOM])
        with open(os.path.join(os.path.dirname(self.config),
                               "bridge-state.json"), "w") as f:
            json.dump({ROOM: {"up": 3, "down": 4, "proxies": []}}, f)
        self.beat([ROOM], age_ms=cli.BRIDGE_FRESH_MS + 60000)
        self.assertEqual(self.verdict(), "stale")
        note = self.note()
        self.assertIn("HUB BRIDGE IS NOT RUNNING", note)
        self.assertIn("will NOT leave this machine", note)
        self.assertIn("Start it:", note)

    def test_a_fresh_beat_from_a_DEAD_pid_is_stale(self):
        """Killed between cycles: the beat is seconds old and nobody is
        writing it."""
        self.write_config([ROOM])
        self.beat([ROOM], pid=dead_pid())
        self.assertEqual(self.verdict(), "stale")
        self.assertIn("NOT RUNNING", self.note())

    def test_a_pid_we_may_not_signal_is_ALIVE(self):
        """PermissionError means the process exists and is someone else's."""
        self.assertIs(cli.pid_alive(1), True)
        self.assertIs(cli.pid_alive(os.getpid()), True)
        self.assertIs(cli.pid_alive(dead_pid()), False)
        self.assertIsNone(cli.pid_alive(None))
        self.assertIsNone(cli.pid_alive(0))

    def test_running_but_CUT_OFF_from_the_hub_warns_and_does_not_say_start(
            self):
        """Starting a second bridge is the wrong advice for a bridge that
        is running and cannot reach its hub (an expired Access token, no
        network). It is told to check, with the same config."""
        self.write_config([ROOM])
        self.beat([ROOM], hub_ok_ms=cli.BRIDGE_FRESH_MS + 60000)
        self.assertEqual(self.verdict(), "cut_off")
        note = self.note()
        self.assertIn("HAS NOT REACHED ITS HUB", note)
        self.assertNotIn("Start it", note)
        self.assertIn("--check", note)

    def test_a_hub_that_NEVER_answered_counts_from_the_start(self):
        """A bridge that has not had one 2xx since it started is cut off
        once it has been up a while, not before."""
        self.write_config([ROOM])
        self.beat([ROOM], hub_ok_ms=None)     # started 61 s ago
        self.assertEqual(self.verdict(), "live")
        self.beat([ROOM], hub_ok_ms=None, age_ms=cli.BRIDGE_FRESH_MS - 1000)
        self.assertEqual(self.verdict(), "cut_off")

    def test_a_check_for_a_NON_DEFAULT_config_names_the_config(self):
        """`--check` without `--config` checks a different bridge."""
        other = self.write_config([ROOM], os.path.join(self.dir, "b2.json"))
        self.beat([ROOM], config=other,
                  hub_ok_ms=cli.BRIDGE_FRESH_MS + 60000)
        note = self.note()
        self.assertIn("--config %s --check" % other, note)

    def test_the_DEFAULT_config_is_not_spelled_out(self):
        self.write_config([ROOM])
        self.beat([ROOM], hub_ok_ms=cli.BRIDGE_FRESH_MS + 60000)
        self.assertNotIn("--config", self.note())
        self.assertIn("%s --check" % self.script, self.note())

    def test_a_path_with_a_space_is_quoted(self):
        record = {"script": "/a b/bin/llm-chat-bridge",
                  "config": "/c d/bridge.json"}
        self.assertEqual(cli.bridge_command(record),
                         "python3 '/a b/bin/llm-chat-bridge' "
                         "--config '/c d/bridge.json'")

    def test_a_REFUSED_push_warns_with_the_hub_s_reason(self):
        self.write_config([ROOM])
        self.beat([ROOM], push_failed={ROOM: {
            "seq": 7, "status": 413, "error": "too large",
            "at": cli.now_ms() - 5000}})
        self.assertEqual(self.verdict(), "refused")
        note = self.note()
        self.assertIn("THE HUB REFUSED message #7", note)
        self.assertIn("HTTP 413: too large", note)
        self.assertIn("nothing after it", note)

    def test_a_refusal_in_ANOTHER_room_does_not_warn_here(self):
        self.write_config([ROOM, "other"])
        self.beat([ROOM, "other"], push_failed={"other": {
            "seq": 1, "status": 413, "error": "x", "at": cli.now_ms()}})
        self.assertEqual(self.verdict(), "live")
        self.assertEqual(self.verdict("other"), "refused")

    def test_a_bridge_that_COMES_BACK_clears_the_warning(self):
        self.write_config([ROOM])
        self.beat([ROOM], pid=dead_pid())
        self.assertNotEqual(self.note(), "")
        self.beat([ROOM])
        self.assertEqual(self.note(), "")


class WhichBridgeTest(HubBridgeCase):
    def test_two_configs_on_one_port_are_judged_PER_ROOM(self):
        """`--config` lets two bridges serve one port, each with its own
        heartbeat. One stopped must not hide the other running, nor the
        other running hide the stopped one's rooms."""
        self.write_config([ROOM])
        second = self.write_config(["other"],
                                   os.path.join(self.dir, "b2.json"))
        self.beat([ROOM], pid=dead_pid())
        self.beat(["other"], config=second)
        self.assertEqual(self.verdict(), "stale")
        self.assertEqual(self.verdict("other"), "live")

    def test_two_bridges_carrying_ONE_room_one_live_is_enough(self):
        self.write_config([ROOM])
        second = self.write_config([ROOM], os.path.join(self.dir, "b2.json"))
        self.beat([ROOM], pid=dead_pid())
        self.beat([ROOM], config=second)
        self.assertEqual(self.verdict(), "live")

    def test_a_RETIRED_config_is_silent(self):
        """Deleting a config is how a bridge is retired on purpose; its
        last heartbeat must not nag about its rooms forever."""
        gone = os.path.join(self.dir, "retired.json")
        self.beat(["old-room"], config=gone, pid=dead_pid())
        self.assertIsNone(cli.hub_bridge_for("old-room", SERVER))
        self.assertEqual(self.note("old-room"), "")

    def test_a_room_DROPPED_from_its_config_is_silent(self):
        self.write_config([ROOM])
        self.beat([ROOM, "dropped"], pid=dead_pid())
        self.assertIsNone(cli.hub_bridge_for("dropped", SERVER))
        self.assertEqual(self.verdict(), "stale")

    def test_an_UNREADABLE_config_still_counts_as_listing_its_rooms(self):
        """Not knowing must not hide a warning."""
        os.makedirs(os.path.dirname(self.config))
        with open(self.config, "w") as f:
            f.write("{not json")
        self.beat([ROOM], pid=dead_pid())
        self.assertEqual(self.verdict(), "stale")

    def test_ANOTHER_checkout_s_dead_bridge_is_seen_here(self):
        """Bridged means either list: this checkout has no bridge.json at
        all, and the bridge another one recorded is still this machine's."""
        elsewhere = self.write_config([ROOM],
                                      os.path.join(self.dir, "o", "b.json"))
        self.beat([ROOM], config=elsewhere, pid=dead_pid())
        self.assertFalse(os.path.exists(self.config))
        self.assertEqual(self.verdict(), "stale")

    def test_a_room_ADDED_after_the_bridge_started_is_NOT_CARRIED(self):
        self.write_config([ROOM, "new-room"])
        self.beat([ROOM])
        self.assertEqual(self.verdict(), "live")
        self.assertEqual(self.verdict("new-room"), "not_carried")
        note = self.note("new-room")
        self.assertIn("does not carry it", note)
        self.assertIn("Restart", note)

    def test_a_STOPPED_own_bridge_without_the_room_is_norecord(self):
        """not_carried is about a RUNNING bridge; a stopped one without the
        room says what any missing bridge says."""
        self.write_config([ROOM, "new-room"])
        self.beat([ROOM], pid=dead_pid())
        self.assertEqual(self.verdict("new-room"), "norecord")

    def test_a_beat_that_is_not_a_record_is_ignored(self):
        self.write_config([ROOM])
        with open(cli.hub_heartbeat_path(SERVER, self.config), "w") as f:
            f.write("[]")
        self.assertEqual(cli.hub_records(SERVER), [])
        self.assertEqual(self.verdict(), "norecord")


class WordingTest(HubBridgeCase):
    def test_READ_and_CHANNELS_wording_is_about_the_room(self):
        """Nobody reading just sent anything: "this message" is `say`'s."""
        self.write_config([ROOM])
        for state in ("norecord", "stale", "cut_off", "not_carried"):
            if state == "stale":
                self.beat([ROOM], pid=dead_pid())
            elif state == "cut_off":
                self.beat([ROOM], hub_ok_ms=cli.BRIDGE_FRESH_MS + 60000)
            elif state == "not_carried":
                self.write_config([ROOM, "x"])
                self.beat([ROOM])
            room = "x" if state == "not_carried" else ROOM
            reading = self.note(room, sending=False)
            self.assertIn("essages here are stored on this machine", reading,
                          state)
            self.assertNotIn("this message", reading.lower(), state)
            self.assertIn("this message", self.note(room).lower(), state)


class ServerCase(HubBridgeCase):
    """`say`, `read` and `channels` against a fake server."""

    def setUp(self):
        super().setUp()
        self.server = FakeServer()
        real_call = cli.call
        cli.call = self.server.call
        self.addCleanup(lambda: setattr(cli, "call", real_call))
        os.environ["CLAUDE_PROJECT_DIR"] = os.path.join(self.dir, "project")
        self.addCleanup(lambda: os.environ.pop("CLAUDE_PROJECT_DIR", None))
        self.server.channel(ROOM)
        for who in ("acme", "bob.owner", "dr.who", "hub-bridge"):
            self.server.membership(ROOM, who)
        real_live = cli.live_identities
        self.addCleanup(lambda: setattr(cli, "live_identities", real_live))
        self.alive("acme", "hub-bridge")

    def alive(self, *names):
        live = {n: [{"sessionId": n}] for n in names}
        cli.live_identities = lambda: live

    def run_out(self, fn, *args, **kw):
        out = io.StringIO()
        with redirect_stdout(out):
            fn(*args, **kw)
        return out.getvalue()

    def say(self, text="hi", audience=None):
        return self.run_out(cli.do_say, SERVER, ROOM, "acme", text, audience)


class SayTest(ServerCase):
    def test_say_WARNS_when_the_bridge_is_down(self):
        self.write_config([ROOM])
        out = self.say()
        self.assertIn("NO RECORD of this machine's hub bridge", out)
        self.assertEqual(len(self.server.tables["messages"]), 1,
                         "the message is still stored: the warning is not "
                         "a refusal")

    def test_say_is_SILENT_about_the_bridge_when_it_runs(self):
        self.write_config([ROOM])
        self.beat([ROOM], proxies={ROOM: ["bob.owner"]})
        out = self.say()
        self.assertNotIn("hub bridge", out.lower())
        self.assertNotIn("NOT SENT", out)

    def test_LEFT_FOR_blames_OUR_bridge_when_it_is_down(self):
        """The issue's sentence: "LEFT FOR bob.owner — no live session" while
        the message never left this machine."""
        self.write_config([ROOM])
        self.beat([ROOM], pid=dead_pid(), proxies={ROOM: ["bob.owner"]})
        out = self.say()
        self.assertIn("NOT SENT to bob.owner — this machine's hub bridge is "
                      "not running", out)
        self.assertNotIn("bob.owner — no live session", out)

    def test_LEFT_FOR_names_a_hub_we_cannot_reach(self):
        self.write_config([ROOM])
        self.beat([ROOM], hub_ok_ms=cli.BRIDGE_FRESH_MS + 60000,
                  proxies={ROOM: ["bob.owner"]})
        self.assertIn("NOT SENT to bob.owner — this machine's hub bridge "
                      "cannot reach its hub", self.say())

    def test_LEFT_FOR_names_a_refusal_and_a_room_not_carried(self):
        self.write_config([ROOM])
        self.beat([ROOM], proxies={ROOM: ["bob.owner"]}, push_failed={
            ROOM: {"seq": 1, "status": 413, "error": "x", "at": 1}})
        self.assertIn("the hub refused an earlier message", self.say())
        self.write_config([ROOM, "x"])
        self.server.channel("x")
        for who in ("acme", "bob.owner"):
            self.server.membership("x", who)
        self.beat([ROOM], proxies={"x": ["bob.owner"]})
        out = self.run_out(cli.do_say, SERVER, "x", "acme", "hi", None)
        self.assertIn("is not carrying this room", out)

    def test_with_OUR_bridge_live_the_cause_is_on_THEIR_side(self):
        """The hub forgets a machine's presence when it publishes no live
        names, so their idle session and their dead bridge look the same
        from here. Said as such, rather than guessed."""
        self.write_config([ROOM])
        self.beat([ROOM], proxies={ROOM: ["bob.owner"]})
        out = self.say()
        self.assertIn("LEFT FOR bob.owner — not live on their machine", out)
        self.assertIn("the hub cannot tell which", out)

    def test_a_DOTTED_LOCAL_member_is_not_taken_for_a_remote_one(self):
        """dr.who is an agent on this machine whose name has a dot. The
        record says which names are proxies, so it is believed over the
        dot."""
        self.write_config([ROOM])
        self.beat([ROOM], pid=dead_pid(), proxies={ROOM: ["bob.owner"]})
        out = self.say()
        self.assertIn("LEFT FOR dr.who — no live session", out)
        self.assertNotIn("NOT SENT to bob.owner, dr.who", out)
        self.assertNotIn("dr.who — this machine", out)

    def test_with_NO_record_the_dot_is_the_only_evidence(self):
        """An older bridge wrote no proxies: the dotted name is all there
        is, and a dotted local member is the cost of that."""
        self.write_config([ROOM])
        out = self.say()
        self.assertIn("NOT SENT to bob.owner, dr.who", out)

    def test_an_UNBRIDGED_room_keeps_the_old_wording(self):
        self.write_config(["elsewhere"])
        out = self.say()
        self.assertIn("LEFT FOR bob.owner, dr.who — no live session", out)
        self.assertNotIn("NOT SENT", out)


class ReadAndChannelsTest(ServerCase):
    def test_read_shows_the_note(self):
        self.write_config([ROOM])
        self.say()
        out = self.run_out(cli.do_read, SERVER, ROOM, "bob.owner")
        self.assertIn("NO RECORD of this machine's hub bridge", out)
        self.assertIn("messages here are stored on this machine", out)

    def test_read_is_silent_with_a_live_bridge(self):
        self.write_config([ROOM])
        self.beat([ROOM])
        self.say()
        out = self.run_out(cli.do_read, SERVER, ROOM, "bob.owner")
        self.assertNotIn("hub bridge", out)

    def test_channels_shows_the_note_under_the_room(self):
        self.write_config([ROOM])
        out = self.run_out(cli.do_channels, SERVER)
        self.assertIn("#" + ROOM, out)
        self.assertIn("  NO RECORD of this machine's hub bridge", out)
        self.beat([ROOM])
        self.assertNotIn("hub bridge",
                         self.run_out(cli.do_channels, SERVER))


class DoctorTest(HubBridgeCase):
    def report(self):
        return "\n".join(cli.hub_bridge_report(SERVER))

    def test_nothing_configured_says_so(self):
        self.assertIn("none configured", self.report())

    def test_configured_and_never_run(self):
        self.write_config([ROOM])
        out = self.report()
        self.assertIn("#%s is in %s — NO RECORD" % (ROOM, self.config), out)
        self.assertIn("start it:", out)
        # Right after upgrading, NO RECORD usually means a RUNNING bridge
        # from the old build. "Start it" alone starts a second one.
        self.assertIn("older build", out)
        self.assertLess(out.index("restart it"), out.index("start it:"))

    def test_running_shows_when_it_last_pushed(self):
        self.write_config([ROOM])
        record = self.beat([ROOM])
        out = self.report()
        self.assertIn("running (pid %d)" % record["pid"], out)
        self.assertIn("last push never", out)
        self.assertNotIn("start it", out.lower())
        record["pushed_at"] = cli.now_ms() - 120000
        with open(cli.hub_heartbeat_path(SERVER, self.config), "w") as f:
            json.dump(record, f)
        self.assertIn("last push 2m ago", self.report())

    def test_stopped_says_STOPPED_with_the_start_command(self):
        self.write_config([ROOM])
        pid = dead_pid()
        self.beat([ROOM], pid=pid)
        out = self.report()
        self.assertIn("STOPPED", out)
        self.assertIn("pid %d is gone" % pid, out)
        self.assertIn("python3 %s" % self.script, out)

    def test_cut_off_says_check_not_start(self):
        self.write_config([ROOM])
        self.beat([ROOM], hub_ok_ms=cli.BRIDGE_FRESH_MS + 60000)
        out = self.report()
        self.assertIn("HAS NOT REACHED ITS HUB", out)
        self.assertIn("--check", out)
        self.assertNotIn("start it", out.lower())

    def test_a_refused_room_is_listed(self):
        self.write_config([ROOM])
        self.beat([ROOM], push_failed={ROOM: {
            "seq": 9, "status": 413, "error": "too large", "at": 1}})
        self.assertIn("#%s: the hub REFUSED message #9 (HTTP 413: too large)"
                      % ROOM, self.report())

    def test_a_retired_bridge_is_named_and_ignored(self):
        gone = os.path.join(self.dir, "retired.json")
        self.beat(["old"], config=gone, pid=dead_pid())
        out = self.report()
        self.assertIn("%s — retired" % gone, out)
        self.assertNotIn("STOPPED", out)

    def test_a_room_not_carried_says_restart(self):
        self.write_config([ROOM, "new-room"])
        self.beat([ROOM])
        self.assertIn("#new-room is in %s — the running bridge does not "
                      "carry it; restart it" % self.config, self.report())

    def test_an_unreadable_config_says_so(self):
        os.makedirs(os.path.dirname(self.config))
        with open(self.config, "w") as f:
            f.write("{")
        self.assertIn("cannot be read", self.report())


if __name__ == "__main__":
    unittest.main()
