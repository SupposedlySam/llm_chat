"""A running listener follows the session's rooms as they change (#58).

The waker picked its membership file once, at import. A listener that started
before the session's first join, in a project whose shared joined.json lists
rooms, read the shared file for the rest of its life. The rooms the session
then joined never got a doorbell, and the rooms it left kept theirs. Every turn
end starts a fresh listener, which hid this, but a long tool call or a long
`claude -p` turn after the join stayed deaf to the new room throughout.

These tests use real Unix sockets and the CLI's own `remember`, `forget` and
`ring`, so what is asserted is a bell answering or not, not a description of
one. Only the network half (`poll`) and the rendering are stubbed.
"""
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import load  # noqa: E402

SESSION = "sess-rejoin-58"


def answers(path):
    """Does something accept on `path`? A probe: connects and sends nothing,
    which the waker does not count as a ring."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(1)
    try:
        probe.connect(path)
        return True
    except OSError:
        return False
    finally:
        probe.close()


def until(predicate, seconds=5.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class RejoinBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        saved = {k: os.environ.get(k) for k in ("CLAUDE_PROJECT_DIR",
                                                "CLAUDE_CODE_SESSION_ID")}

        def restore():
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)
        os.environ["CLAUDE_PROJECT_DIR"] = self.tmp.name
        os.environ["CLAUDE_CODE_SESSION_ID"] = SESSION
        self.mod = load("llm-chat-wake")
        self.cli = load("llm_chat")
        # A server nobody else uses: its bells live in a doorbell directory of
        # their own, removed afterwards, and it is never contacted.
        self.server = "http://wake-rejoin-test-%d" % os.getpid()
        self.addCleanup(shutil.rmtree, self.mod.doorbell_dir(self.server), True)
        self.state = os.path.join(self.tmp.name, ".llm_chat")
        os.makedirs(self.state, exist_ok=True)

    def room(self, identity="me"):
        return {"identity": identity, "server": self.server}

    def write(self, path, rooms):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(rooms, f)

    def project_file(self):
        return os.path.join(self.state, "joined.json")

    def session_file(self):
        return os.path.join(self.state, "sessions", SESSION, "joined.json")

    def bell(self, channel, identity="me"):
        return os.path.join(self.mod.doorbell_dir(self.server),
                            self.mod.doorbell_name(channel, identity,
                                                   self.server))


class ListenerFollowsMembershipTest(RejoinBase):
    """The listener loop itself, in a thread, against real bells."""

    def setUp(self):
        super().setUp()
        self.waiting = {}
        self.announced = []
        self.stop = False
        m = self.mod
        m.claim_pidfile = lambda: True
        m.superseded = lambda: self.stop
        m.orphaned = lambda: False
        # signal.signal is main-thread only, and this loop runs in a thread.
        m.signal = types.SimpleNamespace(signal=lambda *a: None, SIGTERM=15)
        m.sync_broadcasts = lambda: None
        m.run_maintenance = lambda: None
        m.still_worth_listening = lambda rooms: True
        m.addressed = lambda channel, entry: {}
        m.poll = lambda channel, entry: self.waiting.pop(channel, None)
        m.wake_header = lambda channel, identity, info: "#" + channel
        m.render_waiting = lambda channel, identity, info, waiting: "x"
        m.announce = (lambda blocks, box=None, settle=None:
                      self.announced.extend(blocks) or 0)
        # A generous heartbeat, so the test proves the REFRESH did it: on the
        # old code nothing happens until the heartbeat, long after the waits
        # below have given up.
        m.HEARTBEAT_SEC = 60

    def start(self):
        rooms = self.mod.joined_rooms()
        self.thread = threading.Thread(target=self.mod.listen,
                                       args=(rooms, None), daemon=True)
        self.thread.start()
        self.addCleanup(self.halt)

    def halt(self):
        self.stop = True
        # A real ring breaks the wait; the loop then sees it is superseded.
        for channel in ("a", "b"):
            self.cli.ring(channel, "me", self.server)
        self.thread.join(5)
        # Process exit closes these in real use; a test thread has none.
        for bell in list(self.mod.BOUND):
            self.mod.close_doorbell(bell)

    def test_A_ROOM_JOINED_AFTER_THE_LISTENER_STARTED_WAKES_IT(self):
        """The issue's own test. The project's shared file lists `a`, the
        session has no file yet, and the listener starts. The session joins
        `b`, a message addressed to it is sent, and the listener wakes the
        session, with no restart. Fails on the import-time pick: `b` never gets
        a bell, and the send rings nobody."""
        self.write(self.project_file(), {"a": self.room()})
        self.start()
        self.assertTrue(until(lambda: answers(self.bell("a"))),
                        "the listener never bound the shared room's bell")
        self.assertFalse(os.path.exists(self.session_file()))

        self.cli.remember("b", "me", self.server)
        self.assertTrue(os.path.isfile(self.session_file()))
        self.assertTrue(until(lambda: answers(self.bell("b"))),
                        "a room joined after the listener started got no "
                        "bell: the listener is still reading the shared file")

        self.waiting["b"] = [{"seq": 1, "from": "you", "text": "hello"}]
        self.cli.ring("b", "me", self.server)
        self.assertTrue(until(lambda: self.announced),
                        "the message in the joined room woke nobody")
        self.assertIn("#b", self.announced[0]["text"])

    def test_A_MESSAGE_SENT_BEFORE_THE_NEW_BELL_WAS_BOUND_IS_NOT_MISSED(self):
        """The race the refresh's extra pass closes. The message reached the
        room between the join and the bind, so its ring found no bell. A
        refresh that binds a new bell therefore polls at once. Nothing rings
        `b` here, so only that pass can find the message before the 60-second
        heartbeat."""
        self.write(self.project_file(), {"a": self.room()})
        # Join only once the listener is IN the wait, so the refresh is what
        # binds `b`. No probe here: a probe ends the wait and starts a pass,
        # and a join during that pass is the next test's case, not this one.
        waiting_now = threading.Event()
        wait = self.mod.wait_for_ring

        def wait_for_ring(bells, timeout):
            waiting_now.set()
            return wait(bells, timeout)

        self.mod.wait_for_ring = wait_for_ring
        self.start()
        self.assertTrue(waiting_now.wait(5), "the listener never waited")
        self.waiting["b"] = [{"seq": 1, "from": "you", "text": "sent before the bell existed"}]
        self.cli.remember("b", "me", self.server)
        self.assertTrue(until(lambda: self.announced),
                        "a message already waiting in the newly joined room "
                        "waited for the heartbeat")
        self.assertIn("#b", self.announced[0]["text"])

    def test_A_JOIN_MADE_WHILE_THE_LISTENER_POLLED_IS_NOT_MISSED(self):
        """The join lands mid-pass, after this pass read its rooms. The
        reconcile before the wait binds `b`, so the refresh the join sent finds
        nothing left to bind. The message already in `b` must still be polled
        now and not at the heartbeat. The first pass always runs a second one
        straight after, so the join is made on the second poll of `a`."""
        self.write(self.project_file(), {"a": self.room()})
        polls = []

        def poll(channel, entry):
            polls.append(channel)
            if polls.count("a") == 2 and "b" not in polls:
                self.waiting["b"] = [{"seq": 1, "from": "you", "text": "sent while the listener was polling"}]
                self.cli.remember("b", "me", self.server)
            return self.waiting.pop(channel, None)

        self.mod.poll = poll
        self.start()
        self.assertTrue(until(lambda: self.announced),
                        "a join made during a poll waited for the heartbeat")
        self.assertIn("#b", self.announced[0]["text"])

    def test_A_ROOM_LEFT_HAS_ITS_BELL_CLOSED(self):
        """Leaving closes the bell, and removes its file, now rather than at the
        next heartbeat. The room that stays keeps its bell."""
        self.write(self.session_file(), {"a": self.room(), "b": self.room()})
        self.start()
        self.assertTrue(until(lambda: answers(self.bell("a"))
                              and answers(self.bell("b"))))

        self.assertTrue(self.cli.forget("b"))
        self.assertTrue(until(lambda: not answers(self.bell("b"))),
                        "the left room's bell still answers")
        self.assertTrue(until(lambda: not os.path.exists(self.bell("b"))),
                        "the left room's socket file was not removed")
        self.assertTrue(answers(self.bell("a")),
                        "the room that stayed lost its bell")


class JoinedPathTest(RejoinBase):
    def test_THE_FILE_IS_RESOLVED_ON_EVERY_READ(self):
        """Same process, before and after the session's first join."""
        self.write(self.project_file(), {"a": self.room()})
        self.assertEqual(self.mod.joined_path(), self.project_file())
        self.assertEqual(sorted(self.mod.joined_rooms()), ["a"])
        self.write(self.session_file(), {"a": self.room(), "b": self.room()})
        self.assertEqual(self.mod.joined_path(), self.session_file())
        self.assertEqual(sorted(self.mod.joined_rooms()), ["a", "b"])

    def test_AN_EMPTY_SESSION_FILE_DOES_NOT_FALL_BACK(self):
        """A session that left every room is in none, as the CLI says. It does not
        re-inherit the project's rooms."""
        self.write(self.project_file(), {"a": self.room()})
        self.write(self.session_file(), {})
        self.assertEqual(self.mod.joined_rooms(), {})
        self.assertEqual(self.cli.read_joined(), {})

    def test_it_agrees_with_the_CLI(self):
        self.write(self.project_file(), {"a": self.room()})
        self.assertEqual(sorted(self.mod.joined_rooms()),
                         sorted(self.cli.read_joined()))
        self.cli.remember("b", "me", self.server)
        self.assertEqual(sorted(self.mod.joined_rooms()),
                         sorted(self.cli.read_joined()))


class ReconcileTest(RejoinBase):
    def test_a_left_room_is_closed_and_a_new_one_opened(self):
        bells = self.mod.open_doorbells({"a": self.room(), "b": self.room()})
        self.addCleanup(lambda: [self.mod.close_doorbell(b) for b in list(bells)])
        opened = self.mod.reconcile_doorbells({"a": self.room(),
                                               "c": self.room()}, bells)
        self.assertEqual(opened, ["c"])
        self.assertEqual(sorted(bells.values()), ["a", "c"])
        self.assertFalse(answers(self.bell("b")))
        self.assertFalse(os.path.exists(self.bell("b")))
        self.assertTrue(answers(self.bell("a")))

    def test_a_room_rejoined_under_ANOTHER_NAME_swaps_its_bell(self):
        bells = self.mod.open_doorbells({"a": self.room("me")})
        self.addCleanup(lambda: [self.mod.close_doorbell(b) for b in list(bells)])
        self.assertEqual(self.mod.reconcile_doorbells(
            {"a": self.room("other")}, bells), ["a"])
        self.assertFalse(answers(self.bell("a", "me")))
        self.assertTrue(answers(self.bell("a", "other")))

    def test_nothing_changed_closes_nothing(self):
        bells = self.mod.open_doorbells({"a": self.room()})
        self.addCleanup(lambda: [self.mod.close_doorbell(b) for b in list(bells)])
        held = set(bells)
        self.assertEqual(self.mod.reconcile_doorbells({"a": self.room()},
                                                      bells), [])
        self.assertEqual(set(bells), held)


    def test_A_BELL_WHOSE_SOCKET_FILE_IS_GONE_is_bound_again(self):
        """macOS clears old files out of the temp dir. The listener kept the
        socket, so it looked held while no sender could reach it."""
        bells = self.mod.open_doorbells({"a": self.room()})
        self.addCleanup(lambda: [self.mod.close_doorbell(b) for b in list(bells)])
        os.unlink(self.bell("a"))
        self.assertEqual(self.mod.reconcile_doorbells({"a": self.room()},
                                                      bells), ["a"])
        self.assertEqual(list(bells.values()), ["a"])
        self.assertTrue(answers(self.bell("a")))


class CloseOnlyOurOwnFileTest(RejoinBase):
    """Asked for by the lead. A newer listener may have rebound the same path,
    and removing its file would leave it holding a socket nobody can reach."""

    def test_closing_removes_our_own_file(self):
        bell = self.mod.open_doorbell("a", "me", self.server)
        self.mod.close_doorbell(bell)
        self.assertFalse(os.path.exists(self.bell("a")))

    def test_A_PATH_REBOUND_BY_ANOTHER_LISTENER_IS_LEFT_ALONE(self):
        bell = self.mod.open_doorbell("a", "me", self.server)
        path = self.bell("a")
        # The newer listener: it found the path, replaced it, and bound its own.
        os.unlink(path)
        newer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(newer.close)
        newer.bind(path)
        newer.listen(4)
        self.mod.close_doorbell(bell)
        self.assertTrue(os.path.exists(path),
                        "closing our bell removed the newer listener's file")
        self.assertTrue(answers(path))


class RefreshRingTest(RejoinBase):
    def send(self, path, data):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(path)
        if data:
            s.sendall(data)
        s.close()

    def heard(self, *payloads):
        bell = self.mod.open_doorbell("a", "me", self.server)
        self.addCleanup(self.mod.close_doorbell, bell)
        for data in payloads:
            self.send(self.bell("a"), data)
        result = []
        # One select may see only some of the connections; drain them all.
        while True:
            got = self.mod.wait_for_ring({bell: "a"}, 0.3)
            if got is False:
                break
            result.append(got)
        return result

    def test_a_refresh_is_not_a_ring(self):
        self.assertEqual(self.heard(b"r"), [self.mod.REFRESH])

    def test_a_ring_is_still_a_ring(self):
        self.assertEqual(self.heard(b"1"), [True])

    def test_a_probe_is_neither(self):
        self.assertEqual(self.heard(b""), [])

    def test_a_ring_alongside_a_refresh_is_never_lost(self):
        self.assertIn(True, self.heard(b"r", b"1"))

    def test_both_copies_of_the_byte_agree(self):
        self.assertEqual(self.cli.REFRESH_RING, self.mod.REFRESH_RING)


class CliNudgesTheListenerTest(RejoinBase):
    """`remember` and `forget` send the refresh to the bells held BEFORE."""

    def listening_on(self, channel):
        bell = self.mod.open_doorbell(channel, "me", self.server)
        self.addCleanup(self.mod.close_doorbell, bell)
        return bell

    def received(self, bell):
        bell.settimeout(2)
        try:
            conn, _ = bell.accept()
        except socket.timeout:
            self.fail("nobody rang the bell")
        try:
            conn.settimeout(2)
            return conn.recv(64)
        finally:
            conn.close()

    def test_a_JOIN_refreshes_the_listener_of_the_rooms_held_before(self):
        self.write(self.project_file(), {"a": self.room()})
        bell = self.listening_on("a")
        self.cli.remember("b", "me", self.server)
        self.assertEqual(self.received(bell), b"r")

    def test_a_LEAVE_refreshes_the_bell_of_the_room_being_left(self):
        self.write(self.session_file(), {"a": self.room()})
        bell = self.listening_on("a")
        self.assertTrue(self.cli.forget("a"))
        self.assertEqual(self.received(bell), b"r")

    def test_a_first_join_with_nothing_before_rings_nobody(self):
        sent = []
        self.cli.ring_bell = lambda *a: sent.append(a)
        self.cli.remember("b", "me", self.server)
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
