"""A wake no turn followed is posted again, and the listener keeps listening.

2026-12-23: a listener posted a wake, the inbox took it, no turn followed. The
miss was recorded 110 s later and then nothing happened for 57 minutes,
because the listener had exited after posting and only a turn end arms a new
one. The host was HOLDING the post for an approval nobody gave.

These tests drive `Wakes` and the real `listen` loop on a fake clock, so
gaps of ten minutes and backoffs of five are asserted in microseconds. The
socket is replaced at `post_to_inbox`; test_wake_inbox covers the wire, and
test/conformance covers a real listener process.
"""
import contextlib
import json
import os
import sys
import tempfile
import time as real_time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import load  # noqa: E402


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeTime:
    """The `time` module, with time() read from the fake clock."""

    def __init__(self, clock):
        self._clock = clock

    def time(self):
        return self._clock.t

    def sleep(self, seconds):
        self._clock.t += seconds

    def __getattr__(self, name):
        return getattr(real_time, name)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.mod = load("llm-chat-wake")
        d = self.tmp.name
        for name in ("REWAKE_PATH", "POSTED_PATH", "UNDELIVERED_PATH",
                     "MISSED_PATH", "LANDED_PATH", "EXIT_PATH", "ALIVE_PATH"):
            setattr(self.mod, name, os.path.join(d, name.lower()))
        self.mod.AUTO_RELOAD_PATH = os.path.join(d, "wake-by-reload")
        self.mark = os.path.join(d, "tool.ran")
        self.mod.tool_mark = lambda: self.mark
        self.clock = Clock()
        self.mod.time = FakeTime(self.clock)
        self.posts = []
        self.accept = True
        self.mod.post_to_inbox = self.fake_post
        self.logged = []
        self.mod.log_inbox = self.logged.append
        self.saved_env = os.environ.get(self.mod.TRANSCRIPT_ENV)
        os.environ.pop(self.mod.TRANSCRIPT_ENV, None)
        self.addCleanup(self.restore_env)
        saved_argv = sys.argv
        sys.argv = ["llm-chat-wake", "--inbox"]
        self.addCleanup(lambda: setattr(sys, "argv", saved_argv))

    def restore_env(self):
        if self.saved_env is None:
            os.environ.pop(self.mod.TRANSCRIPT_ENV, None)
        else:
            os.environ[self.mod.TRANSCRIPT_ENV] = self.saved_env

    def fake_post(self, path, token, text):
        self.posts.append((self.clock.t, text))
        return self.accept

    def wakes(self, gaps=(0, 600)):
        return self.mod.Wakes(("/nowhere", "t"), gaps=gaps, clock=self.clock)

    def read(self, path):
        with open(path) as f:
            return f.read()

    def missed(self):
        return json.loads(self.read(self.mod.MISSED_PATH))

    def posted(self):
        return json.loads(self.read(self.mod.POSTED_PATH))

    def tool_runs(self):
        with open(self.mark, "w"):
            pass
        os.utime(self.mark, (self.clock.t + 0.1, self.clock.t + 0.1))

    def transcript(self):
        """Give the session a transcript, as every real host does. It shows
        what `arrives` puts there and nothing else."""
        path = os.path.join(self.tmp.name, "t.jsonl")
        with open(path, "w") as f:
            f.write('{"type":"user"}\n')
        os.environ[self.mod.TRANSCRIPT_ENV] = path
        return path

    def arrives(self, text=None):
        """The host lets a post in: its text appears in the transcript."""
        with open(os.environ[self.mod.TRANSCRIPT_ENV], "a") as f:
            f.write(json.dumps({"content": text or self.posts[-1][1]}) + "\n")

    def nothing_can_be_saved(self):
        class Unsaved(self.mod.kept.PostedWake):
            def save(self, text):
                return False
        self.mod.posted = lambda: Unsaved(self.mod.POSTED_PATH,
                                          self.mod.UNDELIVERED_PATH)

    def until_judged(self, w):
        self.clock.t = w.deadline
        return w.check()


class RetryGapsTest(Base):
    def test_the_default_is_two_retries_at_the_miss_and_ten_minutes_on(self):
        self.assertEqual(self.mod.retry_gaps(None), (0, 600))
        self.assertEqual(self.mod.RETRY_GAPS_DEFAULT, (0, 600))

    def test_the_setting_is_read_bounded_and_empty_means_none(self):
        self.assertEqual(self.mod.retry_gaps(""), ())
        self.assertEqual(self.mod.retry_gaps(" 5, 10 "), (5, 10))
        self.assertEqual(self.mod.retry_gaps("-3"), (0,))
        self.assertEqual(self.mod.retry_gaps("nonsense"), (0, 600))
        self.assertEqual(len(self.mod.retry_gaps("1,1,1,1,1,1,1,1,1")),
                         self.mod.MAX_RETRIES)


class LogInboxTest(unittest.TestCase):
    def test_a_log_line_is_STAMPED_and_goes_to_the_listeners_own_output(self):
        """The detached listener's stdout is wake-inbox.log; a failed post's
        back-off is said there."""
        mod = load("llm-chat-wake")
        out = __import__("io").StringIO()
        with contextlib.redirect_stdout(out):
            mod.log_inbox("could not post")
        line = out.getvalue()
        self.assertRegex(line, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d could not "
                               r"post\n$")


class JudgingTest(Base):
    def test_a_post_is_JUDGED_and_rings_wait_until_its_time(self):
        w = self.wakes()
        claimed = []
        self.assertIsNone(w.post(["#r\n  [bob] hi"], lambda: claimed.append(1)))
        self.assertEqual(claimed, [1])
        self.assertEqual(len(self.posts), 1)
        self.assertTrue(w.judging())
        self.assertTrue(w.holding())
        self.assertEqual(w.deadline, 1000.0 + self.mod.JUDGE_AFTER)
        self.assertLessEqual(w.timeout(300), self.mod.JUDGE_AFTER)
        self.clock.t += self.mod.JUDGE_AFTER - 1
        self.assertIsNone(w.check())
        self.assertTrue(w.holding(), "still judging: a turn may be running")

    def test_a_tool_call_while_judging_is_a_landing_seen_at_once(self):
        self.transcript()
        w = self.wakes()
        w.post(["#r\n  x"], lambda: None)
        self.arrives()
        self.clock.t += 3
        self.assertIsNone(w.check())
        self.assertTrue(w.judging(), "it arrived; its turn has run nothing")
        self.tool_runs()
        self.assertEqual(w.check(), self.mod.STOP_REASONS[self.mod.LANDED])
        self.assertFalse(os.path.exists(self.mod.POSTED_PATH))
        self.assertFalse(os.path.exists(self.mod.UNDELIVERED_PATH))

    def test_a_TOOL_CALL_IN_A_BUSY_SESSION_is_not_a_landing(self):
        """The bug this rule exists for: the listener posts into a session
        that is already working, the host holds the post, and the work's next
        tool call was read as the wake's own turn. The text was deleted."""
        self.transcript()
        w = self.wakes()
        w.post(["#r\n  [bob] held"], lambda: None)
        self.clock.t += 3
        self.tool_runs()
        self.assertIsNone(w.check())
        self.assertTrue(w.judging())
        self.assertIn("[bob] held", self.posted()["text"])
        self.assertIsNone(self.until_judged(w))
        self.assertEqual(self.missed()["tries"], 1, "judged a miss")
        self.assertFalse(os.path.exists(self.mod.LANDED_PATH))
        self.assertIn("[bob] held", self.posted()["text"])

    def test_with_NO_TRANSCRIPT_a_tool_call_lands_it_and_the_text_is_KEPT(self):
        w = self.wakes()
        w.post(["#r\n  [bob] unsure"], lambda: None)
        self.clock.t += 3
        self.tool_runs()
        self.assertEqual(w.check(), self.mod.STOP_REASONS[self.mod.LANDED])
        self.assertTrue(os.path.exists(self.mod.LANDED_PATH))
        self.assertFalse(os.path.exists(self.mod.POSTED_PATH))
        self.assertIn("[bob] unsure", self.read(self.mod.UNDELIVERED_PATH))

    def test_a_tool_call_that_HANDED_the_text_over_ends_the_chain_only(self):
        self.transcript()
        w = self.wakes()
        w.post(["#r\n  x"], lambda: None)
        # what llm-chat-deliver does after it printed the text
        self.mod.posted().drop(w.at)
        self.mod.rewake().hand(w.at)
        self.assertIsNone(self.until_judged(w), "it goes on listening")
        self.assertFalse(w.holding())
        self.assertFalse(w.due())
        for path in (self.mod.REWAKE_PATH, self.mod.MISSED_PATH,
                     self.mod.LANDED_PATH, self.mod.UNDELIVERED_PATH):
            self.assertFalse(os.path.exists(path), path)

    def test_a_turn_end_that_took_the_note_ends_the_listener(self):
        w = self.wakes()
        w.post(["#r\n  x"], lambda: None)
        os.remove(self.mod.REWAKE_PATH)   # what wake_landing does at a Stop
        self.assertEqual(self.until_judged(w),
                         self.mod.STOP_REASONS[self.mod.TAKEN])


class RetryTest(Base):
    def test_a_MISS_keeps_listening_and_says_a_try_is_coming(self):
        w = self.wakes()
        w.post(["#r\n  [bob] hi"], lambda: None)
        self.assertIsNone(self.until_judged(w), "a miss does not stop it")
        m = self.missed()
        self.assertEqual((m["tries"], m["max_tries"], m["gave_up"]),
                         (1, 3, False))
        self.assertEqual(m["listening"], os.getpid())
        self.assertFalse(m["parked"])
        self.assertTrue(os.path.exists(self.mod.POSTED_PATH),
                        "the text stays where the next try reads it")
        self.assertFalse(w.holding())
        self.assertTrue(w.due(), "the first retry is at the miss")

    def test_the_retry_REPEATS_the_text_and_says_it_may_be_a_repeat(self):
        w = self.wakes()
        w.post(["#r\n  [bob] hi"], lambda: None)
        self.until_judged(w)
        self.clock.t += 1
        self.assertIsNone(w.post([], lambda: None))
        self.assertEqual(len(self.posts), 2)
        text = self.posts[1][1]
        self.assertIn("[bob] hi", text)
        self.assertIn("try 2 of 3", text)
        self.assertIn("may repeat an earlier wake", text)
        self.assertEqual(self.posted()["text"], text)
        self.assertFalse(os.path.exists(self.mod.UNDELIVERED_PATH),
                         "the copy a try replaces is not parked")

    def test_the_gaps_GROW_and_the_tries_are_BOUNDED(self):
        """A HOLD: every post waits in the same approval queue. Three posts at
        most, then the text is parked and the listener goes on."""
        w = self.wakes(gaps=(0, 600))
        w.post(["#r\n  [bob] hi"], lambda: None)
        self.until_judged(w)
        w.post([], lambda: None)                    # try 2, at the miss
        self.until_judged(w)
        self.assertEqual(self.missed()["tries"], 2)
        self.clock.t += 599
        self.assertFalse(w.due(), "the second retry waits ten minutes")
        self.clock.t += 1
        self.assertTrue(w.due())
        w.post([], lambda: None)                    # try 3
        self.assertIn("try 3 of 3", self.posts[-1][1])
        self.assertIsNone(self.until_judged(w))
        self.assertEqual(len(self.posts), 3)
        m = self.missed()
        self.assertEqual((m["tries"], m["max_tries"], m["gave_up"]),
                         (3, 3, True))
        self.assertTrue(m["parked"])
        self.assertEqual(m["listening"], os.getpid())
        self.assertIn("[bob] hi", self.read(self.mod.UNDELIVERED_PATH))
        self.assertFalse(os.path.exists(self.mod.POSTED_PATH))
        self.assertFalse(w.due())
        self.assertFalse(w.holding())
        self.clock.t += 10000
        self.assertFalse(w.due(), "nothing more is posted after giving up")

    def test_after_giving_up_a_later_wake_is_posted_ONCE(self):
        w = self.wakes(gaps=(0,))
        w.post(["#r\n  one"], lambda: None)
        self.until_judged(w)
        w.post([], lambda: None)
        self.until_judged(w)
        self.assertTrue(self.missed()["gave_up"])
        w.post(["#r\n  two"], lambda: None)
        self.until_judged(w)
        self.assertEqual(len(self.posts), 3)
        m = self.missed()
        self.assertTrue(m["gave_up"])
        self.assertEqual(m["tries"], 1)
        self.assertIn("two", self.read(self.mod.UNDELIVERED_PATH))

    def test_NO_retries_configured_parks_at_the_first_miss(self):
        w = self.wakes(gaps=())
        w.post(["#r\n  x"], lambda: None)
        self.until_judged(w)
        m = self.missed()
        self.assertEqual((m["tries"], m["max_tries"], m["gave_up"]),
                         (1, 1, True))
        self.assertTrue(m["parked"])

    def test_a_RING_in_a_gap_posts_at_once_carrying_the_pending_text(self):
        w = self.wakes(gaps=(0, 600))
        w.post(["#r\n  [bob] first"], lambda: None)
        self.until_judged(w)
        w.post([], lambda: None)
        self.until_judged(w)                         # now in the 600 s gap
        self.clock.t += 30
        claimed = []
        w.post(["#r\n  [bob] second"], lambda: claimed.append(1))
        self.assertEqual(claimed, [1])
        text = self.posts[-1][1]
        self.assertIn("[bob] second", text)
        self.assertIn("[bob] first", text)
        self.assertIn("This also carries", text)
        self.assertIn("try 3 of 3", text)
        self.assertTrue(w.judging())

    def test_a_LANDING_in_a_gap_is_seen_and_nothing_is_reposted(self):
        self.transcript()
        w = self.wakes()
        w.post(["#r\n  x"], lambda: None)
        self.until_judged(w)
        self.clock.t += 5
        self.arrives()               # approved late, and its turn is working
        self.tool_runs()
        self.clock.t += 1
        self.assertEqual(w.post([], lambda: None),
                         self.mod.STOP_REASONS[self.mod.LANDED])
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(os.path.exists(self.mod.POSTED_PATH))
        self.assertFalse(os.path.exists(self.mod.UNDELIVERED_PATH))

    def test_a_text_HANDED_OVER_in_a_gap_is_not_carried_by_the_next_wake(self):
        self.transcript()
        w = self.wakes(gaps=(600,))
        w.post(["#r\n  [bob] first"], lambda: None)
        self.until_judged(w)
        self.mod.posted().drop(w.at)
        self.mod.rewake().hand(w.at)
        self.clock.t += 5
        w.post(["#r\n  [bob] second"], lambda: None)
        self.assertNotIn("[bob] first", self.posts[-1][1])
        self.assertIn("[bob] second", self.posts[-1][1])
        self.assertEqual(self.posted()["tries"], 1, "a chain of its own")

    def test_a_wake_that_ARRIVED_with_no_tool_run_is_not_posted_again(self):
        """A long turn that took the wake and has run no tool looked like a
        miss. The transcript shows the wake, so there is nothing to repeat."""
        self.transcript()
        w = self.wakes()
        w.post(["#r\n  x"], lambda: None)
        self.arrives()
        self.assertIsNone(self.until_judged(w))
        self.assertFalse(w.holding())
        self.assertFalse(w.due())
        self.assertFalse(os.path.exists(self.mod.MISSED_PATH))
        self.assertTrue(os.path.exists(self.mod.LANDED_PATH))
        self.assertFalse(os.path.exists(self.mod.POSTED_PATH))
        self.assertFalse(os.path.exists(self.mod.UNDELIVERED_PATH))

    def test_a_transcript_that_only_GREW_is_no_evidence(self):
        self.transcript()
        w = self.wakes()
        w.post(["#r\n  x"], lambda: None)
        self.arrives("somebody typed")
        self.until_judged(w)
        self.assertFalse(self.missed()["gave_up"])
        self.assertTrue(w.due())

    def test_a_transcript_OLDER_than_the_post_or_missing_is_no_evidence(self):
        transcript = os.path.join(self.tmp.name, "t.jsonl")
        with open(transcript, "w") as f:
            f.write("{}\n")
        os.utime(transcript, (self.clock.t - 50, self.clock.t - 50))
        for path in (transcript, os.path.join(self.tmp.name, "gone.jsonl")):
            with self.subTest(path=path):
                os.environ[self.mod.TRANSCRIPT_ENV] = path
                w = self.wakes()
                w.post(["#r\n  x"], lambda: None)
                self.until_judged(w)
                self.assertFalse(self.missed()["gave_up"])
                w.give_up()

    def test_stopping_in_a_gap_PARKS_the_text(self):
        w = self.wakes()
        w.post(["#r\n  [bob] keep"], lambda: None)
        self.until_judged(w)
        w.close()
        self.assertIn("[bob] keep", self.read(self.mod.UNDELIVERED_PATH))
        self.assertTrue(self.missed()["gave_up"])

    def test_stopping_WHILE_JUDGING_leaves_it_to_the_Stop_unless_gone(self):
        w = self.wakes()
        w.post(["#r\n  [bob] keep"], lambda: None)
        w.close()
        self.assertTrue(os.path.exists(self.mod.POSTED_PATH),
                        "a turn may be running: its Stop settles the text")
        w.close(session_gone=True)
        self.assertFalse(os.path.exists(self.mod.POSTED_PATH))
        self.assertIn("[bob] keep", self.read(self.mod.UNDELIVERED_PATH))


class ResumeTest(Base):
    """A turn that ends while a wake is still held starts a new listener. The
    chain goes on there: still owed, still bounded."""

    def held(self, gaps=(0, 600)):
        self.transcript()
        old = self.wakes(gaps)
        old.post(["#r\n  [bob] held"], lambda: None)
        return old

    def test_a_new_listener_goes_on_JUDGING_and_retries_with_the_text(self):
        old = self.held()
        self.clock.t += 4
        new = self.wakes()
        new.resume()
        self.assertTrue(new.judging())
        self.assertEqual(new.deadline, old.deadline, "the same wait")
        self.assertIsNone(self.until_judged(new))
        new.post([], lambda: None)
        self.assertIn("[bob] held", self.posts[-1][1])
        self.assertIn("try 2 of 3", self.posts[-1][1])

    def test_the_tries_already_made_COUNT(self):
        old = self.held(gaps=(0,))
        self.until_judged(old)
        old.post([], lambda: None)           # try 2 of 2
        new = self.wakes(gaps=(0,))
        new.resume()
        self.assertEqual((new.tries, new.retries), (2, 0))
        self.until_judged(new)
        self.assertEqual(len(self.posts), 2)
        self.assertTrue(self.missed()["gave_up"])
        (_, record), = self.mod.posted().owed(self.clock.t + 60)
        self.assertIn("[bob] held", record["text"])
        self.assertFalse(os.path.exists(self.mod.UNDELIVERED_PATH))

    def test_a_new_listener_does_not_push_the_next_try_AWAY(self):
        old = self.held(gaps=(600,))
        self.until_judged(old)
        due = old.next_at
        self.clock.t += 400
        new = self.wakes(gaps=(600,))
        new.resume()
        new.check()
        self.assertEqual(new.next_at, due)

    def test_the_note_names_the_new_listener(self):
        self.held()
        note = self.mod.rewake()
        note.write(note.read()["at"], pid=1)
        self.wakes().resume()
        self.assertEqual(note.read()["pid"], os.getpid())

    def test_with_no_request_waiting_the_text_is_SETTLED(self):
        for blocks, claimed, clear in ((["#r"], True, True),
                                       (["#r"], False, False),
                                       ([], True, False)):
            with self.subTest(blocks=blocks, claimed=claimed):
                self.mod.posted().keep(self.clock.t, "left over", None, blocks)
                if claimed:
                    self.mod.posted().claimed(self.clock.t)
                self.mod.rewake().write(self.clock.t)
                if clear:
                    self.mod.rewake().clear()
                w = self.wakes()
                w.resume()
                self.assertFalse(w.holding())
                self.assertFalse(os.path.exists(self.mod.POSTED_PATH))
                self.assertIn("left over", self.read(self.mod.UNDELIVERED_PATH))
                os.remove(self.mod.UNDELIVERED_PATH)

    def test_with_nothing_left_there_is_nothing_to_resume(self):
        w = self.wakes()
        w.resume()
        self.assertFalse(w.holding())


class FailedPostTest(Base):
    def test_a_failed_RETRY_post_is_handled_like_any_failed_post(self):
        """Its text, repeat included, goes to wake.undelivered and the chain
        ends; listening goes on."""
        w = self.wakes()
        w.post(["#r\n  [bob] hi"], lambda: None)
        self.until_judged(w)
        self.accept = False
        self.assertIsNone(w.post([], lambda: None))
        self.assertIn("[bob] hi", self.read(self.mod.UNDELIVERED_PATH))
        self.assertFalse(os.path.exists(self.mod.POSTED_PATH))
        self.assertFalse(os.path.exists(self.mod.REWAKE_PATH))
        self.assertFalse(w.judging())
        self.assertFalse(w.due())
        self.assertEqual(w.retries, 0)
        self.assertTrue(any("could not post" in line for line in self.logged))

    def test_failed_posts_WAIT_longer_each_time(self):
        w = self.wakes()
        self.accept = False
        self.nothing_can_be_saved()            # nothing claimed: it stays due
        waits = []
        for _ in range(7):
            claimed = []
            w.post(["#r\n  x"], lambda: claimed.append(1))
            self.assertEqual(claimed, [], "not saved is not handed over")
            self.assertTrue(w.holding())
            waits.append(w.not_before - self.clock.t)
            self.clock.t = w.not_before
        self.assertEqual(waits, [5, 15, 45, 135, 300, 300, 300])
        w.post(["#r\n  x"], lambda: None)
        self.accept = True
        self.clock.t = w.not_before
        w.post(["#r\n  x"], lambda: None)
        self.assertTrue(w.judging())
        self.assertEqual(w.failures, 0, "a post that works resets the wait")


class ListenLoopTest(Base):
    """The real `listen` loop, with the server, doorbells and inbox faked."""

    def setUp(self):
        super().setUp()
        m = self.mod
        self.exits = []
        self.messages = []
        self.rings = []          # clock times at which a ring arrives
        self.end_at = 1800.0 + self.clock.t
        self.claimed = []
        m.claim_pidfile = lambda: True
        m.signal = type("Sig", (), {"signal": staticmethod(lambda *a: None),
                                    "SIGTERM": 15})
        m.record_alive = lambda *a, **k: None
        m._polling_server = lambda: None
        m.open_doorbells = lambda rooms: object()
        m.superseded = lambda: False
        m.inbox_orphaned = lambda box: False
        m.sync_broadcasts = lambda: None
        m.run_maintenance = lambda: None
        m.reconcile_doorbells = lambda rooms, bells: False
        m.record_exit = self.exits.append
        m.joined_rooms = lambda: {"room": {"identity": "me"}}
        m.addressed = lambda channel, entry: {"wakes_me": True}
        # `kept` is one module for the whole process, unlike `m`
        stub = mock.patch.object(m.kept, "block",
                                 lambda text, channel, me, waiting: text)
        stub.start()
        self.addCleanup(stub.stop)
        m.poll = lambda channel, entry: list(self.messages)
        m.wake_header = lambda channel, me, info: "#" + channel
        m.render_waiting = lambda channel, me, info, waiting: "\n".join(
            "[bob] %s" % msg for msg in waiting)
        m.settle = lambda handed: self.claimed.append(
            [w for _, _, w, _ in handed])
        m.still_worth_listening = lambda rooms: self.clock.t < self.end_at

        class Claim:
            @staticmethod
            @contextlib.contextmanager
            def handover(d, wait):
                yield

            @staticmethod
            def unhanded(d, channel, msgs):
                return msgs, []
        m.claim = Claim
        m.wait_for_ring = self.fake_wait

    def fake_wait(self, bells, seconds):
        self.waits.append(seconds)
        if len(self.waits) > 10000:
            raise AssertionError("the loop never stops: a hot loop")
        until = self.clock.t + seconds
        due = [r for r in self.rings if self.clock.t < r <= until]
        if due:
            self.clock.t = due[0]
            self.rings.remove(due[0])
            return None
        self.clock.t = until
        return None

    def run_listen(self):
        self.waits = []
        return self.mod.listen({"room": {}}, ("/nowhere", "t"))

    def test_an_inbox_that_REFUSES_every_post_is_not_hot_looped(self):
        """No post works and nothing can be saved, so the messages stay
        unclaimed and due on every pass. Each attempt waits longer."""
        self.messages = ["stuck"]
        self.accept = False
        self.nothing_can_be_saved()
        self.assertEqual(self.run_listen(), 0)
        times = [t for t, _ in self.posts]
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertLessEqual(len(self.posts), 12,
                             "%d posts in 30 minutes" % len(self.posts))
        self.assertGreaterEqual(min(gaps), 5)
        self.assertEqual(gaps[:5], [5, 15, 45, 135, 300])
        self.assertEqual(self.claimed, [], "nothing saved, nothing claimed")
        self.assertEqual(self.exits,
                         ["every joined room is closed — nothing can arrive"])

    def test_a_message_rung_while_judging_is_posted_at_the_deadline(self):
        """The ring waits: a turn may be running. The pass at the deadline
        polls and posts it, with no second ring."""
        self.messages = ["one"]
        start = self.clock.t
        judge_after = self.mod.JUDGE_AFTER
        self.rings = [start + 3]
        self.end_at = start + judge_after + 5
        real_poll = self.mod.poll

        def poll(channel, entry):
            got = real_poll(channel, entry)
            self.messages = ["two"] if got == ["one"] else self.messages
            return got
        self.mod.poll = poll
        self.run_listen()
        self.assertEqual(len(self.posts), 2)
        first, second = self.posts
        self.assertEqual(first[0], start)
        self.assertGreaterEqual(second[0], start + judge_after,
                                "nothing is posted while judging")
        self.assertIn("[bob] two", second[1])
        self.assertIn("[bob] one", second[1], "and the miss is retried with it")

    def test_the_loop_TAKES_OVER_a_wake_left_by_the_last_listener(self):
        self.transcript()
        old = self.wakes()
        old.post(["#r\n  [bob] left"], lambda: None)
        self.posts.clear()
        self.end_at = self.clock.t + self.mod.JUDGE_AFTER + 5
        self.run_listen()
        self.assertEqual(len(self.posts), 1)
        self.assertIn("[bob] left", self.posts[0][1])
        self.assertIn("try 2 of 3", self.posts[0][1])

    def test_a_landing_ENDS_the_listener_with_a_true_reason(self):
        self.messages = ["one"]
        self.rings = []
        real_post = self.fake_post

        def post_then_turn(path, token, text):
            ok = real_post(path, token, text)
            self.messages = []
            self.tool_runs()
            return ok
        self.mod.post_to_inbox = post_then_turn
        self.run_listen()
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.exits, [self.mod.STOP_REASONS[self.mod.LANDED]])


if __name__ == "__main__":
    unittest.main()
