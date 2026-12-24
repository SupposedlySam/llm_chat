"""Waking an idle session: the listener the Stop hook arms, the doorbells, the
inbox post, the fallback, and the listener's records.

Every case runs the hooks `setup` registered through host.FakeHost and judges
what reaches the fake inbox, what the hook printed, and the documented files.
docs/delivery-model.md is the state model these cases walk.
"""
import glob
import os
import shutil
import socket
import tempfile
import threading

from .harness import proves
from .host import DEADLINE, HostCase, wait_until


class InboxWakeTest(HostCase):
    rows_judged = ("WAKE-001", "WAKE-002", "WAKE-003")

    @proves("WAKE-001")
    def test_a_turn_end_arms_a_listener_that_posts_into_the_inbox(self):
        room = self.opened()
        bob = self.host("bob", room)
        stops = bob.stop()
        # The hook hands off and returns: the host is not held for the wait.
        self.assertTrue(stops, "setup registered no Stop hook")
        for run in stops:
            self.assertEqual(run.code, 0, run)
        pid = bob.settled()
        self.assertTrue(pid and bob.running(pid), bob.record("wake.exit"))
        self.say(room, "the build is green", "--to", "bob")
        text = self.wake_of(bob)
        self.assertIn("the build is green", text)
        self.assertEqual(len(bob.inbox.posts), 1)

    @proves("WAKE-002")
    def test_a_wake_names_the_room_you_and_who_addressed_you(self):
        room = self.opened()
        bob = self.host("bob", room)
        bob.armed()
        self.say(room, "hello bob", "--to", "bob")
        text = self.wake_of(bob)
        self.assertIn("#%s (you are 'bob')" % room, text)
        self.assertIn("acme addressed you", text)
        self.assertIn("[acme → you] hello bob", text)

    @proves("WAKE-002", "DELIV-002")
    def test_a_room_wake_says_nobody_addressed_you_and_carries_the_message(self):
        room = self.opened()
        bob = self.host("bob", room)
        bob.armed()
        self.say(room, "release at noon")
        text = self.wake_of(bob)
        self.assertIn("#%s (you are 'bob')" % room, text)
        self.assertIn("none addressed to you", text)
        # On a wake a whole-room message comes in full, not as a pointer.
        self.assertIn("[acme → the whole room] release at noon", text)

    @proves("WAKE-003")
    def test_say_rings_the_doorbell_of_a_listening_member_only(self):
        room = self.opened()
        bob = self.host("bob", room)
        # Not listening yet: nothing to ring, and say does not claim one.
        self.assert_rang(self.say(room, "before"))
        # Taken while working, so the listener's opening pass finds nothing.
        self.assertIn("before", bob.tool_call())
        bob.armed()
        bells = glob.glob(os.path.join(self.sandbox, "tmp",
                                       "llm_chat-doorbells-*",
                                       "%s__bob.sock" % room))
        self.assertEqual(len(bells), 1, os.listdir(os.path.join(
            self.sandbox, "tmp")))
        said = self.say(room, "after", "--to", "bob")
        self.assert_rang(said, "bob")
        self.assertIn("after", self.wake_of(bob))

    @proves("WAKE-003")
    def test_a_doorbell_path_too_long_for_a_socket_gets_a_hashed_name(self):
        room = self.opened(room="acme-" + "x" * 59)
        bob = self.host("bob", room)
        bob.armed()
        bells = glob.glob(os.path.join(self.sandbox, "tmp",
                                       "llm_chat-doorbells-*", "*.sock"))
        names = [os.path.basename(b) for b in bells]
        self.assertEqual(len(names), 1, names)
        self.assertRegex(names[0], r"^h-[0-9a-f]{16}\.sock$")
        self.assertLessEqual(len(bells[0].encode()), 103)
        self.assert_rang(self.say(room, "long way", "--to", "bob"), "bob")
        self.assertIn("long way", self.wake_of(bob))

    @proves("WAKE-003")
    def test_the_heartbeat_finds_a_message_no_bell_announced(self):
        room = self.opened()
        bob = self.host("bob", room, env={"LLM_CHAT_HEARTBEAT_SEC": "1"})
        bob.armed()
        # A sender with another temp dir cannot see bob's doorbell.
        elsewhere = os.path.join(self.sandbox, "elsewhere")
        os.makedirs(elsewhere)
        said = self.ok("say", room, "quiet one", "--to", "bob",
                       env={"TMPDIR": elsewhere})
        self.assert_rang(said)
        self.assertIn("quiet one", self.wake_of(bob))


class LongTempDirTest(HostCase):
    rows_judged = ("WAKE-003b",)

    @proves("WAKE-003b")
    def test_a_temp_dir_too_long_for_any_bell_still_wakes_on_the_heartbeat(self):
        # So long that even the hashed `h-<16 hex>.sock` exceeds a socket
        # path: no bell can bind. Both sides share the temp dir.
        deep = os.path.join(self.sandbox, "t" * 90)
        os.makedirs(deep)
        room = self.opened()
        bob = self.host("bob", room, env={"TMPDIR": deep,
                                          "LLM_CHAT_HEARTBEAT_SEC": "1"})
        self.assertTrue(bob.armed(), bob.record("wake.exit"))
        self.assertTrue(bob.running(bob.listener_pid()),
                        "the listener died without a bell")
        self.assertEqual(glob.glob(os.path.join(deep, "*", "*.sock")), [])
        said = self.ok("say", room, "deep one", "--to", "bob",
                       env={"TMPDIR": deep})
        self.assert_rang(said)
        self.assertIn("deep one", self.wake_of(bob))


class FallbackWakeTest(HostCase):
    rows_judged = ("WAKE-001", "LEGACY-002")

    def exit_2_wake(self, bob, room, text):
        """Start Stop, wait for the listener, send, and return the Stop run:
        it must exit 2 with the wake on stderr."""
        runs = bob.start("Stop")
        self.assertTrue(runs, "setup registered no Stop hook")
        self.assertTrue(all(r.is_async for r in runs), runs)
        self.assertTrue(bob.settled(), bob.record("wake.exit"))
        self.say(room, text, "--to", "bob")
        run = runs[0].finish(DEADLINE)
        self.assertEqual(run.code, 2, run)
        self.assertIn(text, run.err)
        return run

    @proves("WAKE-001", "LEGACY-002")
    def test_without_an_inbox_the_stop_hook_exits_2_with_the_wake(self):
        room = self.opened()
        bob = self.host("bob", room, inbox=False)
        self.exit_2_wake(bob, room, "no inbox here")

    @proves("LEGACY-002")
    def test_wake_via_rewake_uses_exit_2_even_with_an_inbox(self):
        room = self.opened()
        bob = self.host("bob", room, env={"LLM_CHAT_WAKE_VIA": "rewake"})
        self.exit_2_wake(bob, room, "the old way")
        self.assertEqual(bob.inbox.posts, [])

    @proves("LEGACY-002")
    def test_an_inbound_setting_other_than_accept_uses_exit_2(self):
        room = self.opened()
        bob = self.host("bob", room)
        path = os.path.join(self.project("bob"), ".claude", "settings.json")
        with open(path, "w") as f:
            f.write('{"crossSessionInbound": "hold"}\n')
        self.exit_2_wake(bob, room, "held inbound")
        self.assertEqual(bob.inbox.posts, [])


class UndeliveredTest(HostCase):
    rows_judged = ("WAKE-004",)

    @proves("WAKE-004")
    def test_a_wake_the_inbox_cannot_take_is_saved_and_doctor_reports_it(self):
        room = self.opened()
        bob = self.host("bob", room)
        bob.armed()
        # The listener has looked at the message when the session goes away:
        # hold its first look, close the inbox, go. Its post is what fails,
        # and the message is claimed only after the post. A look is a list
        # filtered by room and seq; `say` lists the table unfiltered after
        # storing, and is not held.
        def look(request):
            return bool(request.get("where")) and any(
                r.get("text") == "nowhere to go"
                for r in self.server.rows("messages"))
        hold = self.server.hold("messages", "list", match=look)
        self.say(room, "nowhere to go", "--to", "bob")
        self.assertTrue(hold.wait(), "the listener never looked")
        bob.inbox.close()
        hold.release()
        saved = wait_until(lambda: bob.record("wake.undelivered"))
        self.assertTrue(saved, bob.record("wake.exit"))
        self.assertIn("nowhere to go", saved)
        doctor = bob.cli("doctor")
        self.assertIn("UNDELIVERED WAKES", doctor.both)
        self.assertIn(os.path.join(bob.state_dir(), "wake.undelivered"),
                      doctor.both)


class TwoSessionsTest(HostCase):
    rows_judged = ("WAKE-005",)

    @proves("WAKE-005")
    def test_two_sessions_in_one_project_keep_their_own_listeners(self):
        room = self.opened()
        first = self.host("bob", room)
        second = self.host("bob", room, name="carol")
        a = first.armed()
        b = second.armed()
        self.assertTrue(a and b, (first.record("wake.exit"),
                                  second.record("wake.exit")))
        self.assertNotEqual(a, b)
        self.assertNotEqual(first.state_dir(), second.state_dir())
        self.assertTrue(first.running(a), "arming carol's ended bob's")
        # A new listener replaces only its own session's older one.
        again = first.armed()
        self.assertNotEqual(again, a)
        self.assertTrue(first.gone(a), "bob's old listener was not replaced")
        self.assertTrue(second.running(b), "re-arming bob ended carol's")
        # Each wake goes to its own session's inbox.
        self.say(room, "for carol", "--to", "carol")
        self.assertIn("[acme → you] for carol", self.wake_of(second))
        self.say(room, "for bob", "--to", "bob")
        text = self.wake_of(first)
        self.assertIn("[acme → you] for bob", text)
        self.assertNotIn("[acme → you] for carol", text)
        self.assertEqual(len(second.inbox.posts), 1)


class _Canary:
    """A TCP listener standing in for a server a stray env would name. It
    counts connections and answers none. Never port 7717."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.hits = 0
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.hits += 1
            conn.close()

    def close(self):
        self.sock.close()


class IsolationTest(HostCase):
    rows_judged = ("WAKE-001",)

    def hostile(self):
        """The environment of a real session, pointing everywhere wrong."""
        canary_dir = os.path.join(self.sandbox, "canary")
        os.makedirs(os.path.join(canary_dir, "tmp"))
        self.canary_inbox = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.canary_path = os.path.join(self.host_short_dir(), "c.sock")
        self.canary_inbox.bind(self.canary_path)
        self.canary_inbox.listen(8)
        self.canary_inbox.settimeout(0.01)
        self.addCleanup(self.canary_inbox.close)
        self.canary = _Canary()
        self.addCleanup(self.canary.close)
        self.canary_tmp = os.path.join(canary_dir, "tmp")
        return {
            "CLAUDE_CODE_MESSAGING_SOCKET": self.canary_path,
            "CLAUDE_CODE_MESSAGING_TOKEN": "canary-token",
            "CLAUDE_CODE_SESSION_ID": "canary-session",
            "CLAUDE_PROJECT_DIR": canary_dir,
            "CLAUDE_CODE_ENTRYPOINT": "cli",
            "LLM_CHAT_SERVER": "http://127.0.0.1:%d" % self.canary.port,
            "LLM_CHAT_STORE": os.path.join(canary_dir, "store"),
            "LLM_CHAT_WAKE_VIA": "rewake",
            "LLM_CHAT_HEARTBEAT_SEC": "1",
            "TMPDIR": self.canary_tmp,
            "HOME": canary_dir,
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "USER": "bob",
        }

    def host_short_dir(self):
        path = tempfile.mkdtemp(dir="/tmp", prefix="lcc")
        self.addCleanup(shutil.rmtree, path, True)
        return path

    def canary_inbox_was_reached(self):
        try:
            conn, _ = self.canary_inbox.accept()
        except OSError:
            return False
        conn.close()
        return True

    @proves("WAKE-001")
    def test_nothing_inherited_reaches_a_hook_or_rings_a_real_agent(self):
        hostile = self.hostile()
        room = self.opened()
        bob = self.host("bob", room, inherited=hostile)
        # What a hook sees, through the very runner the hooks use.
        seen = dict(line.split("=", 1) for line in bob.run_command(
            "/usr/bin/env").out.splitlines() if "=" in line)
        foreign = sorted(k for k, v in seen.items()
                         if (k.startswith(("CLAUDE", "LLM_CHAT", "TMPDIR")))
                         and v in hostile.values() and v != "bob")
        self.assertEqual(foreign, [], seen)
        self.assertEqual(seen.get("TMPDIR"), os.path.join(self.sandbox, "tmp"))
        self.assertEqual(seen.get("CLAUDE_CODE_SESSION_ID"), bob.session)
        self.assertEqual(seen.get("CLAUDE_CODE_MESSAGING_SOCKET"),
                         bob.inbox.path)
        # And a whole wake, end to end, touches none of the canaries.
        bob.armed()
        self.say(room, "only to the sandbox", "--to", "bob")
        self.assertIn("only to the sandbox", self.wake_of(bob))
        self.assertFalse(self.canary_inbox_was_reached())
        self.assertEqual(self.canary.hits, 0)
        self.assertEqual(os.listdir(self.canary_tmp), [])
