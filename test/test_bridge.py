"""Bridging rooms between machines through the hub.

Two machines are simulated in-process: each has its own fake llm_chat server
and its own project, and runs the real CLI code (`cli.run`) for every call the
bridge makes. The hub is the real hub, on a temporary SQLite file, reached
through its `handle` method rather than HTTP. So everything between "an agent
says something on Jonah's Mac" and "Bob's agent is woken" is production
code; only the two network hops are short-circuited.
"""
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import FakeServer, load  # noqa: E402

cli = load("llm_chat")
bridge_mod = load("llm-chat-bridge")
hub_mod = load(os.path.join("hub", "llm_chat_hub.py"), "llm_chat_hub")

ROOM = "acme-desk"


class Machine:
    """One Mac: its own llm_chat server and its own bridge project."""

    def __init__(self, name, root):
        self.name = name
        self.fake = FakeServer()
        self.project = os.path.join(root, name)
        os.makedirs(self.project, exist_ok=True)
        self.store = os.path.join(self.project, "store")

    def run(self, args, server=None, text=None, project=None):
        """The bridge's CLI seam, served by the real CLI against this
        machine's fake server. Without `project` it is an agent of this
        machine acting from its own repo."""
        if project is None:
            who = args[args.index("--as") + 1] if "--as" in args else "anon"
            project = os.path.join(self.project, "agents", who)
        os.makedirs(project, exist_ok=True)
        path = None
        if text is not None:
            path = os.path.join(project, ".relay")
            with open(path, "w") as f:
                f.write(text)
            args = list(args) + ["--file", path]
        saved = (sys.argv, cli.call, os.environ.get("CLAUDE_PROJECT_DIR"),
                 os.environ.pop("CLAUDE_CODE_SESSION_ID", None),
                 os.environ.get("LLM_CHAT_STORE"))
        sys.argv = ["llm_chat"] + list(args)
        cli.call = self.fake.call
        os.environ["CLAUDE_PROJECT_DIR"] = project
        # EACH MAC HAS ITS OWN HOME. Room state (cursors, --once records)
        # lives beside the store; two machines in one process must not share
        # it, and neither may write into the real home.
        os.environ["LLM_CHAT_STORE"] = self.store
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.run()
        finally:
            sys.argv, cli.call = saved[0], saved[1]
            if saved[2] is None:
                os.environ.pop("CLAUDE_PROJECT_DIR", None)
            else:
                os.environ["CLAUDE_PROJECT_DIR"] = saved[2]
            if saved[3] is not None:
                os.environ["CLAUDE_CODE_SESSION_ID"] = saved[3]
            if saved[4] is None:
                os.environ.pop("LLM_CHAT_STORE", None)
            else:
                os.environ["LLM_CHAT_STORE"] = saved[4]
        return code or 0, out.getvalue(), err.getvalue()

    def say(self, identity, text, *flags):
        code, out, err = self.run(["say", ROOM, text, "--as", identity]
                                  + list(flags))
        assert code == 0, err
        return out

    def messages(self):
        return sorted(self.fake.tables.get("messages", []),
                      key=lambda m: m["seq"])


class HubClient:
    """The bridge's hub seam, served by the real hub's `handle`."""

    def __init__(self, hub, namespace, fail=None):
        self.hub, self.namespace, self.fail = hub, namespace, fail

    def request(self, method, path, body=None):
        if self.fail and self.fail(method, path):
            return 500, {"error": "simulated outage"}
        url = urllib.parse.urlparse(path)
        try:
            return self.hub.handle(method, url.path,
                                   urllib.parse.parse_qs(url.query),
                                   {"X-Hub-Namespace": self.namespace}, body)
        except hub_mod.Refused as refused:
            return refused.status, {"error": str(refused)}


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        store = hub_mod.Store(os.path.join(self.tmp.name, "hub.db"))
        self.addCleanup(store.db.close)
        self.hub = hub_mod.Hub(store, hub_mod.insecure_namespaces)
        real_host = cli.host_sessions
        cli.host_sessions = lambda: []
        self.addCleanup(lambda: setattr(cli, "host_sessions", real_host))
        self.jonah = self.machine("jonah", "acme")
        self.bob = self.machine("bob", "owner")

    def machine(self, name, agent):
        m = Machine(name, self.tmp.name)
        m.fake.channel(ROOM, created_by=agent)
        m.fake.membership(ROOM, agent)
        m.bridge = bridge_mod.Bridge(
            {"hub": "dev", "namespace": name, "rooms": [ROOM],
             "reader": "hub-bridge", "poll_sec": 1},
            hub=HubClient(self.hub, name), cli=m.run,
            state_path=os.path.join(m.project, "bridge-state.json"),
            projects=os.path.join(m.project, "bridge"))
        return m

    def cycle(self, *machines):
        with redirect_stderr(io.StringIO()):
            for m in machines or (self.jonah, self.bob):
                m.bridge.cycle()

    def said_on_hub(self):
        """The hub's messages, without the member announcements."""
        return [m for m in self.hub.store.since(ROOM, 0)
                if m["kind"] != "join"]

    def from_(self, machine, sender):
        return [m for m in machine.messages() if m["from_identity"] == sender]

    # ── the acceptance test acme asked for ────────────────────────────────────
    def test_each_side_WAKES_the_other_and_nothing_ECHOES(self):
        self.cycle()                                   # readers join
        self.bob.say("owner", "is the desk live?")
        self.cycle(self.bob, self.jonah)
        [arrived] = self.from_(self.jonah, "bob.owner")
        self.assertEqual(arrived["text"], "is the desk live?")
        chan = self.jonah.fake.get_channel(ROOM)
        self.assertTrue(cli.wakes(arrived, "acme", chan),
                        "a plain message from Bob's agent wakes Jonah's")

        self.jonah.say("acme", "yes, claim posted", "--to", "bob.owner")
        self.cycle(self.jonah, self.bob)
        [back] = self.from_(self.bob, "jonah.acme")
        self.assertEqual(back["audience"], "owner",
                         "addressed on Jonah's Mac to bob.owner, it must "
                         "arrive on Bob's addressed to owner")
        self.assertTrue(cli.wakes(back, "owner",
                                  self.bob.fake.get_channel(ROOM)))

        for machine in (self.jonah, self.bob):
            self.assertEqual(
                [m["text"] for m in machine.messages()
                 if m["from_identity"].startswith(machine.name + ".")], [],
                "a machine's own message must never come back into its room "
                "under a proxy name")
        before = (len(self.jonah.messages()), len(self.bob.messages()))
        for _ in range(4):
            self.cycle()
        self.assertEqual((len(self.jonah.messages()),
                          len(self.bob.messages())), before,
                         "nothing may be relayed back where it came from")
        self.assertEqual(len(self.said_on_hub()), 2)

    def test_an_address_to_SOMEONE_ELSE_does_not_wake_the_local_agent(self):
        self.cycle()
        self.bob.fake.membership(ROOM, "reviewer")
        self.bob.say("owner", "for you", "--to", "reviewer")
        self.cycle(self.bob, self.jonah)
        [arrived] = self.from_(self.jonah, "bob.owner")
        self.assertEqual(arrived["audience"], "bob.reviewer")
        self.assertFalse(cli.wakes(arrived, "acme",
                                   self.jonah.fake.get_channel(ROOM)))

    def test_a_remote_agent_is_ADDRESSABLE_before_it_has_spoken(self):
        """The proxy used to appear only when one of its messages arrived, so
        the first contact could not be `--to bob.owner`."""
        self.cycle(self.bob, self.jonah)
        self.assertIsNotNone(
            self.jonah.fake.get_membership(ROOM, "bob.owner"))
        self.assertEqual(self.from_(self.jonah, "bob.owner"), [],
                         "an announcement posts nothing")
        self.jonah.say("acme", "first contact", "--to", "bob.owner")
        self.cycle(self.jonah, self.bob)
        [arrived] = self.from_(self.bob, "jonah.acme")
        self.assertEqual(arrived["audience"], "owner")

    def test_the_backlog_before_the_bridge_is_NOT_shipped(self):
        self.jonah.say("acme", "private note from before the bridge")
        self.cycle()
        self.assertEqual(self.said_on_hub(), [])

    # ── a room deleted and opened again (HUB-001d) ───────────────────────────
    def reopen(self, machine, agent, born):
        """The room deleted, and opened again by `agent` at `born`."""
        for table in ("channels", "memberships", "messages"):
            machine.fake.tables[table] = []
        machine.fake.channel(ROOM, created_by=agent, created_at=born)
        machine.fake.membership(ROOM, agent)

    def members(self, machine):
        return {m["identity"] for m in machine.fake.tables["memberships"]
                if m["channel"] == ROOM}

    def test_a_room_OPENED_AGAIN_is_carried_from_its_first_message(self):
        self.cycle()
        self.jonah.say("acme", "old one")
        self.jonah.say("acme", "old two")
        self.cycle(self.jonah, self.bob)
        self.reopen(self.jonah, "acme", born=5000)
        self.jonah.say("acme", "new one")
        self.jonah.say("acme", "new two")
        self.cycle(self.jonah, self.bob)
        self.cycle(self.jonah, self.bob)
        want = ["old one", "old two", "new one", "new two"]
        self.assertEqual([m["text"] for m in self.said_on_hub()], want)
        self.assertEqual([m["text"] for m in
                          self.from_(self.bob, "jonah.acme")], want,
                         "the other machine keys what it stores on the "
                         "number, so a number used twice is a message lost")

    def test_a_room_opened_again_still_has_its_REMOTE_members(self):
        """Their announcements are behind the down mark and never come again,
        so without this `say --to bob.owner` is refused in the new room."""
        self.cycle()
        self.cycle()
        self.assertIn("bob.owner", self.members(self.jonah))
        self.reopen(self.jonah, "acme", born=5000)
        self.cycle(self.jonah)
        self.assertIn("bob.owner", self.members(self.jonah))
        self.jonah.say("acme", "still there?", "--to", "bob.owner")
        self.cycle(self.jonah, self.bob)
        self.assertEqual(self.from_(self.bob, "jonah.acme")[-1]["audience"],
                         "owner")

    def test_a_remote_member_who_LEFT_is_not_brought_back(self):
        self.cycle()
        self.bob.say("owner", "hello")
        self.bob.fake.membership(ROOM, "other")
        self.bob.fake.get_channel(ROOM)["created_by"] = "other"
        self.cycle(self.bob, self.jonah)
        self.bob.run(["leave", ROOM, "--as", "owner"])
        self.cycle(self.bob, self.jonah)
        self.reopen(self.jonah, "acme", born=5000)
        self.cycle(self.jonah)
        self.assertNotIn("bob.owner", self.members(self.jonah))
        self.assertIn("bob.other", self.members(self.jonah))
        self.bob.say("owner", "back again")
        self.cycle(self.bob, self.jonah)
        self.assertEqual([m["text"] for m in
                          self.from_(self.jonah, "bob.owner")], ["back again"])
        self.reopen(self.jonah, "acme", born=9000)
        self.cycle(self.jonah)
        self.assertIn("bob.owner", self.members(self.jonah),
                      "speaking again undoes the leave")

    def test_a_remote_member_who_cannot_be_added_is_TRIED_AGAIN(self):
        self.cycle()
        self.cycle()
        self.reopen(self.jonah, "acme", born=5000)
        self.jonah.say("acme", "new one")
        real = self.jonah.bridge._cli
        self.jonah.bridge._cli = lambda args, *rest: (
            (3, "", "no answer") if args[:1] == ["join"]
            and "bob.owner" in args else real(args, *rest))
        self.cycle(self.jonah)
        self.assertEqual(self.said_on_hub(), [])
        self.jonah.bridge._cli = real
        self.cycle(self.jonah)
        self.assertIn("bob.owner", self.members(self.jonah))
        self.assertEqual([m["text"] for m in self.said_on_hub()], ["new one"])

    def test_a_DELETED_room_is_not_made_again_by_the_bridge(self):
        self.cycle()
        for table in ("channels", "memberships", "messages"):
            self.jonah.fake.tables[table] = []
        err = io.StringIO()
        with redirect_stderr(err):
            self.jonah.bridge.cycle()
            self.jonah.bridge.cycle()
        self.assertEqual(self.jonah.fake.tables["channels"], [])
        self.assertEqual(err.getvalue().count("was deleted"), 1,
                         "said once, not on every poll")

    def test_marks_from_BEFORE_the_room_was_recorded_carry_on(self):
        """An upgrade: the marks say nothing about which room they are of.
        The same room goes on, with the numbers the hub already knows."""
        self.reopen(self.jonah, "acme", born=5000)
        self.cycle()
        self.jonah.say("acme", "one")
        self.cycle(self.jonah)
        st = self.jonah.bridge.state[ROOM]
        for key in ("born", "base", "left"):
            st.pop(key)
        self.jonah.say("acme", "two")
        self.cycle(self.jonah)
        self.assertEqual([(m["text"], m["origin_seq"]) for m in
                          self.said_on_hub()], [("one", 5001), ("two", 2)])
        self.assertEqual(st["born"], 5000)

    def test_marks_from_before_of_a_room_ALREADY_opened_again(self):
        """The room an older bridge was stuck on: its reader never joined it."""
        self.cycle()
        self.jonah.say("acme", "old one")
        self.cycle(self.jonah)
        st = self.jonah.bridge.state[ROOM]
        for key in ("born", "base", "left"):
            st.pop(key)
        self.reopen(self.jonah, "acme", born=5000)
        self.jonah.say("acme", "new one")
        self.jonah.say("acme", "new two")
        self.cycle(self.jonah)
        self.assertEqual([m["text"] for m in self.said_on_hub()],
                         ["old one", "new one", "new two"])

    def test_a_room_that_cannot_be_LISTED_ships_no_backlog(self):
        """The mark starts at the room's end. When the end cannot be told, the
        bridge waits; starting at 0 would send what was said before it."""
        self.jonah.say("acme", "private note from before the bridge")
        real, asked = self.jonah.bridge._cli, []

        def cli(args, *rest):
            """The first listing fails; so does the one after the join."""
            if args[:1] == ["channels"]:
                asked.append(args)
                if len(asked) in (1, 3):
                    return 3, "", "no answer"
            return real(args, *rest)
        self.jonah.bridge._cli = cli
        for _ in range(4):
            self.cycle(self.jonah)
        self.assertEqual(self.said_on_hub(), [])
        self.jonah.say("acme", "said once it is bridged")
        self.cycle(self.jonah)
        self.assertEqual([m["text"] for m in self.said_on_hub()],
                         ["said once it is bridged"])

    def hears_as_it_joins(self, machine, agent, text, unlisted=()):
        """`agent` speaks the moment the bridge's member is in the room. The
        listings numbered in `unlisted` get no answer."""
        real, asked = machine.bridge._cli, []

        def cli(args, *rest):
            if args[:1] == ["channels"]:
                asked.append(args)
                if len(asked) in unlisted:
                    return 3, "", "no answer"
            answer = real(args, *rest)
            if args[:2] == ["join", ROOM] and text not in [
                    m["text"] for m in machine.messages()]:
                machine.fake.membership(ROOM, agent)
                machine.say(agent, text)
            return answer
        machine.bridge._cli = cli

    def test_what_is_said_AS_THE_BRIDGE_JOINS_is_carried(self):
        """Whoever sees the bridge's member may speak to the other machine at
        once. The end was read after the join, and such a message was under
        it and never left."""
        self.jonah.say("acme", "private note from before the bridge")
        self.hears_as_it_joins(self.jonah, "acme", "are you there?")
        self.cycle(self.jonah)
        self.assertEqual([m["text"] for m in self.said_on_hub()],
                         ["are you there?"])

    def test_a_listing_that_fails_AFTER_the_join_does_not_move_the_end(self):
        self.jonah.say("acme", "private note from before the bridge")
        self.hears_as_it_joins(self.jonah, "acme", "are you there?",
                               unlisted=(2,))
        self.cycle(self.jonah)
        self.assertEqual(self.said_on_hub(), [])
        self.cycle(self.jonah)
        self.assertEqual([m["text"] for m in self.said_on_hub()],
                         ["are you there?"])

    def test_a_room_the_bridge_MAKES_is_carried_from_its_first_message(self):
        for table in ("channels", "memberships", "messages"):
            self.jonah.fake.tables[table] = []
        self.hears_as_it_joins(self.jonah, "acme", "are you there?")
        self.cycle(self.jonah)
        self.assertEqual([m["text"] for m in self.said_on_hub()],
                         ["are you there?"])

    def test_a_room_OPENED_AGAIN_as_the_bridge_joins_starts_at_its_first(self):
        self.jonah.say("acme", "private note from before the bridge")
        self.hears_as_it_joins(self.jonah, "acme", "to the old room",
                               unlisted=(2,))
        self.cycle(self.jonah)
        self.reopen(self.jonah, "acme", born=5000)
        self.jonah.say("acme", "to the new room")
        self.cycle(self.jonah)
        self.assertIn("to the new room",
                      [m["text"] for m in self.said_on_hub()])

    def test_a_join_that_FAILED_shares_nothing_said_before_the_next(self):
        """Until the bridge's member is in the room, nobody there knows that
        what they say will leave the machine."""
        real, tried = self.jonah.bridge._cli, []

        def cli(args, *rest):
            if args[:1] == ["join"]:
                tried.append(args)
                if len(tried) == 1:
                    return 3, "", "no answer"
            return real(args, *rest)
        self.jonah.bridge._cli = cli
        self.cycle(self.jonah)
        self.jonah.say("acme", "still private")
        self.cycle(self.jonah)
        self.assertEqual(self.said_on_hub(), [])

    # ── departures, topic, close ─────────────────────────────────────────────
    def test_a_TOPIC_change_is_replayed_as_a_topic_change(self):
        self.cycle()
        code, _, err = self.bob.run(["topic", ROOM, "claims and offers",
                                        "--as", "owner"])
        self.assertEqual(code, 0, err)
        self.cycle(self.bob, self.jonah)
        self.assertEqual(self.jonah.fake.get_channel(ROOM)["topic"],
                         "claims and offers")

    def test_a_LEAVE_is_replayed_as_a_leave(self):
        self.cycle()
        self.bob.say("owner", "hello")
        self.cycle(self.bob, self.jonah)
        self.bob.fake.membership(ROOM, "other")     # so owner may leave
        self.bob.fake.get_channel(ROOM)["created_by"] = "other"
        code, _, err = self.bob.run(["leave", ROOM, "--as", "owner"])
        self.assertEqual(code, 0, err)
        self.cycle(self.bob, self.jonah)
        self.assertEqual(
            self.jonah.fake.get_membership(ROOM, "bob.owner")["done"], 1)

    def test_a_CLOSE_is_replayed_as_a_close(self):
        self.cycle()
        self.bob.say("owner", "hello")
        self.cycle(self.bob, self.jonah)
        code, _, err = self.bob.run(["close", ROOM, "--as", "owner",
                                        "--reason", "desk retired"])
        self.assertEqual(code, 0, err)
        self.cycle(self.bob, self.jonah)
        chan = self.jonah.fake.get_channel(ROOM)
        self.assertEqual(chan["closed"], 1)
        self.assertEqual(chan["closed_reason"], "desk retired")

    # ── failure handling ─────────────────────────────────────────────────────
    def test_the_up_mark_never_passes_a_message_the_hub_REFUSED(self):
        self.cycle()
        self.jonah.bridge.hub.fail = lambda method, path: method == "POST"
        self.jonah.say("acme", "first")
        self.cycle(self.jonah)
        self.assertEqual(self.said_on_hub(), [])
        self.jonah.bridge.hub.fail = None
        self.cycle(self.jonah)
        self.assertEqual([m["text"] for m in self.said_on_hub()],
                         ["first"])

    def test_a_down_relay_that_FAILS_is_retried_not_skipped(self):
        self.cycle()
        self.bob.say("owner", "one")
        self.cycle(self.bob)
        self.jonah.fake.channel("unrelated")       # noise: harmless
        real = self.jonah.bridge.deliver
        self.jonah.bridge.deliver = lambda room, message: False
        self.cycle(self.jonah)
        self.assertEqual(self.from_(self.jonah, "bob.owner"), [])
        self.jonah.bridge.deliver = real
        self.cycle(self.jonah)
        self.assertEqual(len(self.from_(self.jonah, "bob.owner")), 1)

    def test_a_hub_message_delivered_TWICE_is_stored_once(self):
        """HUB-002. A say that exited 4, or was killed, may be stored all the
        same, and the next poll delivers the same hub message again."""
        self.cycle()
        self.bob.say("owner", "one")
        self.cycle(self.bob, self.jonah)
        self.assertEqual(len(self.from_(self.jonah, "bob.owner")), 1)
        message = next(m for m in self.said_on_hub() if m["text"] == "one")
        with redirect_stderr(io.StringIO()):
            self.assertTrue(self.jonah.bridge.deliver(ROOM, message))
        self.assertEqual(len(self.from_(self.jonah, "bob.owner")), 1)

    def test_an_addressee_who_LEFT_does_not_wedge_the_room(self):
        self.cycle()
        self.jonah.say("acme", "hello")
        self.cycle(self.jonah, self.bob)
        self.jonah.fake.membership(ROOM, "other")
        self.jonah.fake.get_channel(ROOM)["created_by"] = "other"
        self.jonah.run(["leave", ROOM, "--as", "acme"])
        self.cycle(self.jonah)                     # the departure goes up
        self.bob.say("owner", "still there?", "--to", "jonah.acme")
        self.bob.say("owner", "next")
        self.cycle(self.bob, self.jonah)
        texts = [m["text"] for m in self.from_(self.jonah, "bob.owner")]
        self.assertEqual(texts[-2:], ["still there?", "next"])

    def test_a_BROADCAST_room_is_refused(self):
        """Checked every cycle, not only at start: a room switched to
        broadcast after it was bridged must stop leaving the machine. The
        message comes AFTER the reader joined, so only the refusal can be
        what keeps it off the hub."""
        self.cycle(self.jonah)
        self.jonah.fake.get_channel(ROOM)["broadcast"] = 1
        self.jonah.say("acme", "announcement")
        self.cycle(self.jonah)
        self.assertEqual(self.said_on_hub(), [])

    # ── liveness ─────────────────────────────────────────────────────────────
    def test_a_REMOTE_agent_reads_as_live_while_its_bridge_publishes(self):
        self.cycle()
        self.bob.say("owner", "hi")
        self.cycle(self.bob, self.jonah)
        cli.host_sessions = lambda: [{"pid": 1, "cwd": self.bob.project,
                                      "sessionId": "sid-owner"}]
        d = os.path.join(self.bob.project, ".llm_chat", "sessions",
                         "sid-owner")
        os.makedirs(d)
        with open(os.path.join(d, "joined.json"), "w") as f:
            json.dump({ROOM: {"identity": "owner"}}, f)
        with redirect_stderr(io.StringIO()):
            self.bob.bridge.publish_presence()
        store = os.path.join(self.tmp.name, "store")
        saved = os.environ.get("LLM_CHAT_STORE")
        os.environ["LLM_CHAT_STORE"] = store
        self.addCleanup(lambda: os.environ.__setitem__("LLM_CHAT_STORE", saved)
                        if saved is not None
                        else os.environ.pop("LLM_CHAT_STORE", None))
        path = cli.remote_presence_path()
        self.jonah.bridge.fetch_presence(path)
        cli.host_sessions = lambda: []
        live = cli.live_identities()
        here, away, unknown = cli.liveness_split(["bob.owner", "acme"], live)
        self.assertEqual(here, ["bob.owner"])
        self.assertIn("hub-bridge", live, "the running bridge is live too")

        with open(path) as f:
            record = json.load(f)
        record["updated"] -= cli.REMOTE_FRESH_SEC + 1
        with open(path, "w") as f:
            json.dump(record, f)
        self.assertNotIn("bob.owner", cli.live_identities(),
                         "a stopped bridge claims nothing")

    def test_a_bridge_never_reports_its_OWN_machine_as_remote(self):
        self.hub.store.set_presence("jonah", ["jonah.acme"])
        self.hub.store.set_presence("bob", ["bob.owner"])
        path = os.path.join(self.tmp.name, "remote.json")
        self.jonah.bridge.fetch_presence(path)
        with open(path) as f:
            self.assertEqual(sorted(json.load(f)["live"]), ["bob.owner"])

    # ── heartbeat (#54) ──────────────────────────────────────────────────────
    def test_a_refused_push_is_RECORDED_and_cleared_once_it_goes(self):
        """The cycle's GETs keep the hub answering while one message is
        refused every retry; only this says the room carries nothing."""
        self.cycle()
        self.jonah.bridge.hub.fail = lambda method, path: method == "POST"
        self.jonah.say("acme", "first")
        self.cycle(self.jonah)
        failed = self.jonah.bridge.push_failed[ROOM]
        self.assertEqual((failed["status"], failed["error"]),
                         (500, "simulated outage"))
        self.assertIsNone(self.jonah.bridge.pushed_at)
        self.jonah.bridge.hub.fail = None
        self.cycle(self.jonah)
        self.assertEqual(self.jonah.bridge.push_failed, {})
        self.assertIsNotNone(self.jonah.bridge.pushed_at)

    def test_the_record_carries_the_PROXIES_and_never_argv(self):
        self.cycle()
        self.bob.say("owner", "hi")
        self.cycle(self.bob, self.jonah)
        config = os.path.join(self.tmp.name, "bridge.json")
        record = bridge_mod.heartbeat_record(self.jonah.bridge, 5, config)
        self.assertEqual(record["proxies"], {ROOM: ["bob.owner"]})
        self.assertEqual(record["rooms"], [ROOM])
        self.assertEqual(record["pid"], os.getpid())
        self.assertEqual(record["started_at"], 5)
        self.assertEqual(record["config"], config)
        self.assertEqual(record["script"],
                         os.path.abspath(bridge_mod.__file__))
        self.assertNotIn("argv", record)

    def test_the_CLI_reads_what_the_bridge_WRITES(self):
        """End to end through the real record: with jonah's bridge beating,
        a say to bob.owner is left on their side; once its pid is gone the
        same say says it never left here."""
        store = os.path.join(self.tmp.name, "store")
        saved = os.environ.get("LLM_CHAT_STORE")
        os.environ["LLM_CHAT_STORE"] = store
        self.addCleanup(lambda: os.environ.__setitem__("LLM_CHAT_STORE", saved)
                        if saved is not None
                        else os.environ.pop("LLM_CHAT_STORE", None))
        self.jonah.store = store  # jonah's CLI reads the record written here
        config = os.path.join(self.tmp.name, "bridge.json")
        with open(config, "w") as f:
            json.dump({"rooms": [ROOM]}, f)
        real = cli.HUB_BRIDGE_CONFIG
        cli.HUB_BRIDGE_CONFIG = config
        self.addCleanup(lambda: setattr(cli, "HUB_BRIDGE_CONFIG", real))
        self.cycle()
        self.bob.say("owner", "hi")
        self.cycle(self.bob, self.jonah)
        path = bridge_mod.heartbeat_path(cli.DEFAULT_SERVER, config)
        heart = bridge_mod.Heartbeat(path)
        record = bridge_mod.heartbeat_record(
            self.jonah.bridge, int(__import__("time").time() * 1000), config)
        self.assertTrue(heart.beat(record))
        out = self.jonah.say("acme", "you there?")
        self.assertIn("LEFT FOR bob.owner — not live on their machine", out)
        self.assertNotIn("HUB BRIDGE", out)
        import subprocess
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        record["pid"] = gone.pid
        heart.beat(record)
        out = self.jonah.say("acme", "you there?")
        self.assertIn("NOT SENT to bob.owner", out)
        self.assertIn("HUB BRIDGE IS NOT RUNNING", out)

    def test_the_heartbeat_is_PRIVATE_and_written_whole(self):
        path = os.path.join(self.tmp.name, "store", "port-1.hub-bridge-x.json")
        self.assertTrue(bridge_mod.Heartbeat(path).beat({"rooms": [ROOM]}))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path) as f:
            self.assertEqual(json.load(f), {"rooms": [ROOM]})
        self.assertEqual([n for n in os.listdir(os.path.dirname(path))
                          if n != os.path.basename(path)], [],
                         "no temp file left behind")

    def test_a_heartbeat_that_cannot_be_written_COMPLAINS_ONCE(self):
        """And never raises: a diagnostic must not stop the bridge."""
        blocker = os.path.join(self.tmp.name, "file")
        open(blocker, "w").close()
        said = []
        heart = bridge_mod.Heartbeat(os.path.join(blocker, "hb.json"),
                                     say=said.append)
        self.assertFalse(heart.beat({"rooms": []}))
        self.assertFalse(heart.beat({"rooms": []}))
        self.assertEqual(len(said), 1)
        self.assertIn("could not write the heartbeat", said[0])
        heart.path = os.path.join(self.tmp.name, "ok.json")
        self.assertTrue(heart.beat({"rooms": []}))
        heart.path = os.path.join(blocker, "hb.json")
        heart.beat({"rooms": []})
        self.assertEqual(len(said), 2, "a recovery re-arms the complaint")

    def test_the_two_copies_of_the_heartbeat_path_agree(self):
        saved = os.environ.get("LLM_CHAT_STORE")
        os.environ["LLM_CHAT_STORE"] = "/x/store"
        try:
            path = bridge_mod.heartbeat_path("http://localhost:7717",
                                             "/x/bridge.json",
                                             {"LLM_CHAT_STORE": "/x/store"})
            self.assertEqual(path, cli.hub_heartbeat_path(
                "http://localhost:7717", "/x/bridge.json"))
            self.assertTrue(path.startswith("/x/store/port-7717.hub-bridge-"))
            self.assertNotEqual(path, bridge_mod.heartbeat_path(
                "http://localhost:7717", "/x/other.json",
                {"LLM_CHAT_STORE": "/x/store"}), "one file per config")
        finally:
            if saved is None:
                os.environ.pop("LLM_CHAT_STORE")
            else:
                os.environ["LLM_CHAT_STORE"] = saved

    def test_the_two_copies_of_the_presence_path_agree(self):
        env = {"LLM_CHAT_STORE": "/x/store"}
        saved = os.environ.get("LLM_CHAT_STORE")
        os.environ["LLM_CHAT_STORE"] = "/x/store"
        try:
            self.assertEqual(
                bridge_mod.presence_path("http://localhost:7717", env),
                cli.remote_presence_path("http://localhost:7717"))
        finally:
            if saved is None:
                os.environ.pop("LLM_CHAT_STORE")
            else:
                os.environ["LLM_CHAT_STORE"] = saved


class AudienceTest(unittest.TestCase):
    def test_up_namespaces_local_names_and_keeps_proxies(self):
        self.assertEqual(bridge_mod.audience_up("acme,bob.owner", "jonah",
                                                ["bob.owner"]),
                         "jonah.acme,bob.owner")
        for special in (None, "*", "-"):
            self.assertEqual(bridge_mod.audience_up(special, "jonah", []),
                             special)

    def test_the_audience_becomes_the_same_flags_on_the_far_side(self):
        self.assertEqual(bridge_mod.audience_flags(None), [])
        self.assertEqual(bridge_mod.audience_flags("*"), ["--to-all"])
        self.assertEqual(bridge_mod.audience_flags("-"), ["--to-none"])
        self.assertEqual(bridge_mod.audience_flags("a,b"), ["--to", "a,b"])

    def test_down_strips_this_machine_and_keeps_the_others(self):
        self.assertEqual(bridge_mod.audience_down("jonah.acme,ann.x", "jonah"),
                         ("acme,ann.x", ["ann.x"]))


class DevModeTest(unittest.TestCase):
    """What only the Python hub's dev-insecure mode has. Everything the hub
    does over HTTP is in test_hub_parity.py, run against every hub."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = hub_mod.Store(os.path.join(tmp.name, "h.db"))
        self.addCleanup(store.db.close)
        self.hub = hub_mod.Hub(store, hub_mod.insecure_namespaces)

    def test_no_namespace_header_is_refused_in_dev_mode(self):
        with self.assertRaises(hub_mod.Refused) as refused:
            self.hub.handle("GET", "/v1/whoami", {}, {}, None)
        self.assertEqual(refused.exception.status, 401)

    def test_dev_insecure_will_not_bind_beyond_loopback(self):
        saved = os.environ.get("HUB_AUTH")
        os.environ["HUB_AUTH"] = "dev-insecure"
        try:
            with self.assertRaises(SystemExit):
                hub_mod.main(["--host", "0.0.0.0"])
        finally:
            if saved is None:
                os.environ.pop("HUB_AUTH")
            else:
                os.environ["HUB_AUTH"] = saved


class OverHttpTest(unittest.TestCase):
    """The same hub, over real HTTP on a loopback port, reached by the
    bridge's real client. The smoke test did this by hand; this keeps it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        store = hub_mod.Store(os.path.join(tmp.name, "h.db"))
        self.addCleanup(store.db.close)
        hub = hub_mod.Hub(store, hub_mod.insecure_namespaces)
        # NOT the threading server production uses: that hands each request
        # to a new thread, where the coverage tracer cannot follow it.
        from http.server import HTTPServer
        self.server = HTTPServer(("127.0.0.1", 0), hub_mod.make_handler(hub))
        self.server.timeout = 0.05
        self.addCleanup(self.server.server_close)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.config = {"hub": self.url, "namespace": "jonah",
                       "rooms": [ROOM], "dev_namespace_header": True}

    def over_http(self, fn):
        """Run the CLIENT in a thread and serve on THIS one, so the handler
        runs where the coverage tracer can see it. Returns fn's result."""
        import threading
        result = {}
        worker = threading.Thread(target=lambda: result.update(v=fn()))
        with redirect_stderr(io.StringIO()):
            worker.start()
            while worker.is_alive():
                self.server.handle_request()
        return result.get("v")

    def served_in_background(self, fn):
        """The mirror image: the SERVER in a thread and the client here, so
        the client's code is the side the tracer sees."""
        import threading
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                self.server.handle_request()
        worker = threading.Thread(target=serve)
        with redirect_stderr(io.StringIO()):
            worker.start()
            try:
                return fn()
            finally:
                stop.set()
                worker.join()

    def client(self, **over):
        return bridge_mod.Hub(dict(self.config, **over))

    def test_append_read_and_presence_round_trip(self):
        hub = self.client()
        status, body = self.over_http(lambda: hub.request(
            "POST", "/v1/rooms/%s/messages" % ROOM,
            {"from": "jonah.acme", "text": "hi", "origin_seq": 1}))
        self.assertEqual((status, body["seq"]), (201, 1))
        status, body = self.over_http(lambda: hub.request(
            "GET", "/v1/rooms/%s/messages?since=0" % ROOM))
        self.assertEqual([m["text"] for m in body["messages"]], ["hi"])
        self.assertEqual(self.over_http(lambda: hub.request(
            "PUT", "/v1/presence", {"live": ["jonah.acme"]}))[0], 200)

    def post(self, text):
        return self.served_in_background(lambda: self.client().request(
            "POST", "/v1/rooms/%s/messages" % ROOM,
            {"from": "jonah.acme", "text": text, "origin_seq": 1}))

    def test_a_LONG_text_goes_as_utf_8(self):
        """Escaped, it is 120000 bytes, over the limit a hub deployed before
        this one has. That room then stopped at the message for good."""
        self.addCleanup(setattr, hub_mod, "MAX_BODY", hub_mod.MAX_BODY)
        hub_mod.MAX_BODY = 80000
        self.assertEqual(self.post("✓" * 20000)[0], 201)

    def test_a_refused_body_is_read_only_SO_FAR(self):
        """No credential has been looked at yet, so what a sender claims to
        be sending cannot decide how much is read."""
        handler = hub_mod.make_handler(None)
        served = handler.__new__(handler)
        read = []

        class Endless:
            def read(self, n):
                read.append(n)
                return b"x" * n
        served.rfile = Endless()
        served._throw_away(hub_mod.DRAIN_MAX * 3)
        self.assertEqual(sum(read), hub_mod.DRAIN_MAX)
        served.rfile = io.BytesIO(b"it hung up")
        served._throw_away(100)

    def test_a_refusal_arrives_as_its_status_and_reason(self):
        status, body = self.served_in_background(lambda: self.client().request(
            "POST", "/v1/rooms/%s/messages" % ROOM,
            {"from": "bob.owner", "text": "forged", "origin_seq": 1}))
        self.assertEqual(status, 403)
        self.assertIn("may only speak for jonah", body["error"])

    def test_check_says_who_this_machine_is_and_catches_a_mismatch(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.over_http(
                lambda: bridge_mod.check(self.config)), 0)
            self.assertEqual(self.over_http(lambda: bridge_mod.check(
                dict(self.config, namespace="bob",
                     dev_namespace_header=False))), 1)
            self.assertEqual(bridge_mod.check(None), 1)
        self.assertIn("this machine is 'jonah'", out.getvalue())

    def test_main_runs_check_from_a_config_path(self):
        path = os.path.join(self.dir, "bridge.json")
        with open(path, "w") as f:
            json.dump(self.config, f)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.over_http(lambda: bridge_mod.main(
                ["--check", "--config", path])), 0)
            self.assertEqual(bridge_mod.main(["--help"]), 0)

    def test_the_bridge_NAMES_itself_rather_than_sending_pythons_agent(self):
        """Cloudflare's bot protection answers `Python-urllib/x` with a 403
        before Access even looks at the token — measured on the first real
        deploy, where curl with the same token got a 200."""
        agent = self.client().headers.get("User-Agent", "")
        self.assertTrue(agent.startswith("llm-chat-bridge/"), agent)

    def test_an_UNREACHABLE_hub_is_a_status_not_a_crash(self):
        self.server.server_close()
        status, body = self.client().request("GET", "/v1/whoami")
        self.assertEqual(status, 0)
        self.assertIn("unreachable", body["error"])

    def test_a_200_that_is_NOT_JSON_is_a_refusal(self):
        """Cloudflare Access answers a token it did not accept with its HTML
        login page, as a 200. `--check` crashed on it."""
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class LoginPage(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<html>Sign in</html>")

            def log_message(self, *a):
                pass

        page = HTTPServer(("127.0.0.1", 0), LoginPage)
        self.addCleanup(page.server_close)
        import threading
        threading.Thread(target=page.handle_request, daemon=True).start()
        status, body = bridge_mod.Hub(dict(
            self.config, hub="http://127.0.0.1:%d" % page.server_address[1])
        ).request("GET", "/v1/whoami")
        self.assertEqual(status, 401)
        self.assertIn("login page", body["error"])

    def test_only_a_2xx_counts_as_the_hub_ANSWERING(self):
        """#54: a bridge cut off from its hub must not read as working. A
        login page (401), a refusal and an unreachable hub (0) all leave
        `ok_at` alone."""
        hub = self.client()
        self.assertIsNone(hub.ok_at)
        status, _ = self.over_http(lambda: hub.request("GET", "/v1/whoami"))
        self.assertEqual(status, 200)
        stamped = hub.ok_at
        self.assertIsNotNone(stamped)
        refused = self.client(dev_namespace_header=False)
        status, _ = self.over_http(
            lambda: refused.request("GET", "/v1/whoami"))
        self.assertEqual(status, 401)
        self.assertIsNone(refused.ok_at)
        self.server.server_close()
        status, _ = hub.request("GET", "/v1/whoami")
        self.assertEqual(status, 0)
        self.assertEqual(hub.ok_at, stamped)

    def test_an_access_credential_is_sent_and_a_missing_secret_refused(self):
        hub = bridge_mod.Hub(dict(self.config, access={
            "client_id": "abc.access",
            "client_secret_command": ["echo", "s3cret"]}))
        self.assertEqual(hub.headers["CF-Access-Client-Secret"], "s3cret")
        with self.assertRaises(SystemExit):
            bridge_mod.Hub(dict(self.config, access={"client_id": "abc"}))


class ConfigTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "bridge.json")

    def write(self, text):
        with open(self.path, "w") as f:
            f.write(text)

    def test_absent_is_None_and_defaults_fill_in(self):
        self.assertIsNone(bridge_mod.load_config(self.path))
        self.write('{"hub": "h", "namespace": "n", "rooms": ["r"]}')
        config = bridge_mod.load_config(self.path)
        self.assertEqual((config["reader"], config["poll_sec"]),
                         ("hub-bridge", 3))

    def test_missing_keys_and_bad_json_are_refused_by_name(self):
        self.write('{"hub": "h"}')
        with self.assertRaises(SystemExit) as stop:
            bridge_mod.load_config(self.path)
        self.assertIn("namespace, rooms", str(stop.exception))
        self.write("{not json")
        with self.assertRaises(SystemExit):
            bridge_mod.load_config(self.path)

    def test_the_cli_runs_as_a_subprocess_with_no_session(self):
        project = os.path.join(os.path.dirname(self.path), "p")
        code, out, _ = bridge_mod.run_cli(["fingerprint"], project=project)
        self.assertEqual(code, 0)
        self.assertTrue(out.strip())


class HubEnvTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "h.db")

    def build(self, **env):
        hub = hub_mod.build_from_env(dict(env, HUB_DB=self.db))
        self.addCleanup(hub.store.db.close)
        return hub

    def test_each_mode_builds_and_a_bad_config_is_refused(self):
        self.assertEqual(self.build(HUB_AUTH="dev-insecure",
                                    HUB_ROOMS="a,b").rooms, {"a", "b"})
        self.build(HUB_AUTH="access", CF_TEAM_DOMAIN="t", CF_ACCESS_AUD="x",
                   HUB_NAMESPACES='{"id.access": "jonah"}')
        for env in ({"HUB_AUTH": "access", "HUB_NAMESPACES": "{}"},
                    {"HUB_AUTH": "access",
                     "HUB_NAMESPACES": '{"id": "bad.ns"}'},
                    {"HUB_AUTH": "none"}):
            with self.subTest(env=env):
                with self.assertRaises(SystemExit):
                    self.build(**env)

    def test_the_certs_fetch_reads_json(self):
        path = os.path.join(os.path.dirname(self.db), "certs.json")
        with open(path, "w") as f:
            json.dump({"keys": []}, f)
        self.assertEqual(hub_mod.AccessVerifier._fetch("file://" + path),
                         {"keys": []})


if __name__ == "__main__":
    unittest.main()
