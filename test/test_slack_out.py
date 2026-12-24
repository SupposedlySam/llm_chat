"""What an agent says must survive a Slack that is down or refusing (SLACK-003..005).

The bridge used to `read` (which claims the messages) and then post. Any failure
after the read lost the message: it printed "LOST" or "REFUSED ... NOT
delivered" and moved on. Now it peeks, posts ONE message, and claims only that
one with `read --through SEQ`. The position moves only past a message that was
delivered or can never be delivered: the rule SLACK-002 already applies inbound.

Nothing here touches Slack, the network, a real store or a real room. Slack is
scripted, and the room is a fake that records what was claimed; the last test
runs the real CLI in-process against the repo's FakeServer.
"""
import io
import json
import os
import socket
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout, redirect_stderr

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import FakeServer, load  # noqa: E402

DOWN = urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
# The answer was lost, but the post itself may have reached Slack.
TIMEOUT = socket.timeout("The read operation timed out")


class LandedButLost:
    """A post Slack STORED, whose answer never came back."""


LANDED_BUT_LOST = LandedButLost()


class ScriptedSlack:
    """A Slack whose answers to chat.postMessage are scripted in order.

    A successful post is stored in the channel the way Slack stores it: with a
    `bot_id`, and with the metadata it was sent with. History hides metadata
    unless asked for it, as the real API does.
    """

    def __init__(self, log, answers=(), stored=(), metadata_visible=True):
        self.log = log
        self.answers = list(answers)
        self.stored = list(stored)
        self.posts = []
        self.looks = 0
        self.look_fails = False
        self.look_answer = None
        self.metadata_visible = metadata_visible

    def _store(self, text, thread_ts, metadata):
        ts = "%d.000100" % (2000000000 + len(self.stored))
        message = {"ts": ts, "text": text, "bot_id": "B1"}
        if thread_ts:
            message["thread_ts"] = thread_ts
        if metadata:
            message["metadata"] = metadata
        self.stored.append(message)
        return ts

    def post(self, text, thread_ts=None, metadata=None):
        self.posts.append((text, thread_ts, metadata))
        self.log.append(("post", text))
        answer = self.answers.pop(0) if self.answers else {"ok": True}
        if answer is LANDED_BUT_LOST:
            self._store(text, thread_ts, metadata)
            raise TIMEOUT
        if isinstance(answer, BaseException):
            raise answer
        if answer.get("ok"):
            return dict(answer, ts=self._store(text, thread_ts, metadata))
        return answer

    def _shown(self, message, include_metadata):
        if include_metadata and self.metadata_visible:
            return dict(message)
        return {k: v for k, v in message.items() if k != "metadata"}

    def history(self, oldest=None, include_metadata=False):
        self.looks += 1
        if self.look_fails:
            raise DOWN
        if self.look_answer:
            return self.look_answer
        return {"ok": True, "messages": [
            self._shown(m, include_metadata) for m in self.stored
            if not m.get("thread_ts")
            and (oldest is None or float(m["ts"]) > float(oldest))]}

    def replies(self, ts, include_metadata=False):
        if self.look_fails:
            raise DOWN
        return {"ok": True, "messages": [
            self._shown(m, include_metadata) for m in self.stored
            if m.get("thread_ts") == ts]}


class FakeRoom:
    """The bridge identity's view of the room: what is waiting, and what was
    claimed. `peek` never moves the cursor; `commit` moves it to SEQ."""

    def __init__(self, log, records):
        self.log = log
        self.records = records
        self.cursor = 0
        self.commits = []
        self.commit_fails = 0
        self.peek_fails = False

    def peek(self, room, identity):
        if self.peek_fails:
            return None
        return [dict(r) for r in self.records if r["seq"] > self.cursor]

    def commit(self, room, identity, seq):
        self.commits.append(seq)
        self.log.append(("commit", seq))
        if self.commit_fails:
            self.commit_fails -= 1
            return False
        self.cursor = max(self.cursor, seq)
        return True


def record(seq, text=None, sender="bob", thread=None, created_at=None):
    return {"seq": seq, "from": sender, "text": text or "message %d" % seq,
            "thread": thread, "created_at": created_at, "audience": None}


class OutFixture(unittest.TestCase):
    NOW = 1900000000.0

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.mod = load("llm-chat-slack")
        self.mod.STATE = self.tmp.name
        for name in ("CURSOR", "THREADS", "REPLIES", "ASKED", "ALIVE"):
            setattr(self.mod, name, os.path.join(
                self.tmp.name, "slack-%s.json" % name.lower()))
        self.clock = [self.NOW]
        self.mod.now = lambda: self.clock[0]
        self.config = {"room": "human", "identity": "me",
                       "slack": {"bot_token": "x", "channel": "C1"}}
        self.log = []

    def room(self, *records):
        self.fake_room = FakeRoom(self.log, list(records))
        self.mod.peek_records = self.fake_room.peek
        self.mod.commit = self.fake_room.commit
        return self.fake_room

    def slack(self, *answers, **kw):
        self.fake_slack = ScriptedSlack(self.log, answers, **kw)
        return self.fake_slack

    def poll(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            count = self.mod.pump_out(self.config, self.fake_slack)
        return count, out.getvalue() + err.getvalue()

    def posted_texts(self):
        return [text for text, _thread, _meta in self.fake_slack.posts]

    def alive(self):
        with open(self.mod.ALIVE) as f:
            return json.load(f)


class DeliveryTest(OutFixture):
    # ── SLACK-003: the position moves only past what was delivered ──────────

    def test_a_delivered_message_is_claimed_AFTER_it_is_posted(self):
        self.room(record(1))
        self.slack()
        count, _ = self.poll()
        self.assertEqual(count, 1)
        self.assertEqual(self.log, [("post", "*bob*: message 1"),
                                    ("commit", 1)])

    def test_EACH_message_is_claimed_on_its_own(self):
        """One read for the whole backlog lost the rest when the third post
        failed. Claim per message, so a failure costs nothing behind it."""
        self.room(record(1), record(2), record(3))
        self.slack()
        self.poll()
        self.assertEqual(self.fake_room.commits, [1, 2, 3])

    def test_SLACK_DOWN_KEEPS_THE_MESSAGE(self):
        self.room(record(1))
        self.slack(DOWN)
        _, text = self.poll()
        self.assertEqual(self.fake_room.commits, [])
        self.assertIn("KEPT", text)
        self.assertNotIn("LOST", text)

    def test_and_the_next_poll_SENDS_IT(self):
        self.room(record(1))
        self.slack(DOWN)
        self.poll()
        self.poll()
        self.assertEqual(self.posted_texts(),
                         ["*bob*: message 1", "*bob*: message 1"])
        self.assertEqual(self.fake_room.commits, [1])

    def test_a_message_that_may_still_go_HOLDS_THE_ONES_BEHIND_IT(self):
        """Order is part of the meaning. #3 must not overtake #2."""
        self.room(record(1), record(2), record(3))
        self.slack({"ok": True}, {"ok": False, "error": "ratelimited"})
        self.poll()
        self.assertEqual(self.posted_texts(),
                         ["*bob*: message 1", "*bob*: message 2"])
        self.assertEqual(self.fake_room.commits, [1])

    def test_an_UNKNOWN_error_is_later_not_never(self):
        """Slack says other errors can come back while the service is down.
        An error nobody listed must not drop the message."""
        self.room(record(1))
        self.slack({"ok": False, "error": "something_new"})
        self.poll()
        self.assertEqual(self.fake_room.commits, [])

    def test_RETRY_AFTER_is_honoured(self):
        self.room(record(1))
        self.slack({"ok": False, "error": "ratelimited", "retry_after": "30"})
        self.poll()
        self.clock[0] += 10
        self.poll()
        self.assertEqual(len(self.fake_slack.posts), 1,
                         "posted again inside the Retry-After window")
        self.clock[0] += 21
        self.poll()
        self.assertEqual(len(self.fake_slack.posts), 2)
        self.assertEqual(self.fake_room.commits, [1])

    def test_a_message_Slack_can_NEVER_take_is_passed_loudly(self):
        """An error about that one message's content repeats forever. Holding
        it would wedge everything behind it."""
        self.room(record(1), record(2))
        self.slack({"ok": False, "error": "no_text"})
        _, text = self.poll()
        self.assertEqual(self.fake_room.commits, [1, 2])
        self.assertIn("no_text", text)
        self.assertIn("message 1", text)

    def test_an_EMPTY_message_is_claimed_without_posting(self):
        self.room(record(1, text=" "), record(2))
        self.slack()
        self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: message 2"])
        self.assertEqual(self.fake_room.commits, [1, 2])

    def test_a_FAILED_READ_posts_nothing_and_claims_nothing(self):
        self.room(record(1)).peek_fails = True
        self.slack()
        count, text = self.poll()
        self.assertEqual((count, self.fake_slack.posts), (0, []))
        self.assertIn("CANNOT READ", text)

    # ── a failed claim ──────────────────────────────────────────────────────

    def test_a_FAILED_CLAIM_is_retried_and_the_post_NEVER_repeated(self):
        """The post landed; only the claim failed. Posting again would put it
        in Slack twice. The next poll retries the claim before anything else."""
        room = self.room(record(1), record(2))
        room.commit_fails = 1
        self.slack()
        self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: message 1"])
        self.poll()
        self.assertEqual(self.posted_texts(),
                         ["*bob*: message 1", "*bob*: message 2"])
        self.assertEqual(room.commits, [1, 1, 2])


class ThreadTest(OutFixture):
    def test_a_GONE_thread_falls_back_to_top_level_and_says_so(self):
        self.room(record(1, thread="1700000000.000100"))
        self.slack({"ok": False, "error": "thread_not_found"})
        self.poll()
        (_, first, _), (text, second, _) = self.fake_slack.posts
        self.assertEqual((first, second), ("1700000000.000100", None))
        self.assertIn("its thread could not take it", text)
        self.assertEqual(self.fake_room.commits, [1])

    def test_the_fallback_post_is_a_ROOT_replies_can_route_to(self):
        self.room(record(1, thread="1700000000.000100"))
        self.slack({"ok": False, "error": "thread_not_found"})
        self.poll()
        self.assertIn("bob", self.mod.read_threads().values())

    def test_a_THREADED_payload_error_tries_top_level_first(self):
        """invalid_arguments can be the thread_ts itself. Top level settles
        whether the message or the thread was the problem."""
        self.room(record(1, thread="999.0"))
        self.slack({"ok": False, "error": "invalid_arguments"})
        self.poll()
        self.assertEqual([t for _, t, _ in self.fake_slack.posts],
                         ["999.0", None])
        self.assertEqual(self.fake_room.commits, [1])

    def test_a_STOPPED_message_keeps_its_thread_debt(self):
        """The asked-in thread is cleared only when the answer is settled.
        Clearing it on a failed post sent the retry to top level."""
        self.room(record(1))
        self.mod.write_asked({"bob": ["1700000000.000100"]})
        self.slack(DOWN)
        self.poll()
        self.poll()
        self.assertEqual([t for _, t, _ in self.fake_slack.posts],
                         ["1700000000.000100", "1700000000.000100"])


class HeldTest(OutFixture):
    # ── SLACK-004: nothing is leaving, and the room is told why ────────────

    def test_an_OPERATOR_error_holds_at_once_and_names_the_fix(self):
        self.room(record(1), record(2))
        self.slack({"ok": False, "error": "not_in_channel"})
        _, text = self.poll()
        self.assertEqual(self.fake_room.commits, [])
        self.assertIn("HELD", text)
        self.assertIn("invite the bot", text)
        held = self.alive()["held"]
        self.assertEqual(held["reason"], "not_in_channel")
        self.assertIn("invite the bot", held["fix"])

    def test_invalid_arguments_at_top_level_HOLDS_rather_than_skips(self):
        self.room(record(1))
        self.slack(*[{"ok": False, "error": "invalid_arguments"}] * 2)
        self.poll()
        self.assertEqual(self.fake_room.commits, [])
        self.assertIsNotNone(self.mod._OUT["held"])

    def test_invalid_charset_HOLDS_too(self):
        self.room(record(1))
        self.slack(*[{"ok": False, "error": "invalid_charset"}] * 2)
        self.poll()
        self.assertEqual(self.fake_room.commits, [])

    def test_a_hold_is_said_ONCE_not_every_poll(self):
        self.room(record(1))
        self.slack(*[{"ok": False, "error": "not_in_channel"}] * 3)
        first = self.poll()[1]
        again = self.poll()[1]
        self.assertIn("HELD", first)
        self.assertNotIn("HELD", again)

    def test_a_REPEATED_later_becomes_held(self):
        """A Slack that has been down for minutes is a reason nothing is
        leaving, as much as a revoked token is."""
        self.room(record(1))
        self.slack(*[DOWN] * self.mod.HOLD_AFTER_POLLS)
        for _ in range(self.mod.HOLD_AFTER_POLLS - 1):
            self.poll()
            self.assertIsNone(self.mod._OUT["held"])
        self.poll()
        self.assertIsNotNone(self.mod._OUT["held"])
        self.assertIn("held", self.alive())

    def test_held_CLEARS_when_posts_get_through(self):
        self.room(record(1))
        self.slack({"ok": False, "error": "not_in_channel"})
        self.poll()
        _, text = self.poll()
        self.assertIsNone(self.mod._OUT["held"])
        self.assertNotIn("held", self.alive())
        self.assertIn("getting through", text)

    def test_the_heartbeat_names_its_process(self):
        self.mod.beat("human")
        self.assertEqual(self.alive()["pid"], os.getpid())


class LookTest(OutFixture):
    # ── SLACK-005: look before posting again ────────────────────────────────

    def test_the_STAMP_names_room_and_seq(self):
        self.room(record(7))
        self.slack()
        self.poll()
        self.assertEqual(self.fake_slack.posts[0][2],
                         {"event_type": self.mod.META_TYPE,
                          "event_payload": {"room": "human", "seq": 7}})

    def test_a_post_that_LANDED_with_its_answer_lost_is_not_sent_twice(self):
        self.room(record(1))
        self.slack(LANDED_BUT_LOST)
        self.poll()
        _, text = self.poll()
        self.assertEqual(len(self.fake_slack.posts), 1)
        self.assertEqual(self.fake_room.commits, [1])
        self.assertIn("ALREADY IN SLACK", text)

    def test_a_post_that_did_NOT_land_is_sent_again_and_says_so(self):
        self.room(record(1))
        self.slack(TIMEOUT)
        self.poll()
        _, text = self.poll()
        self.assertEqual(len(self.fake_slack.posts), 2)
        self.assertEqual(self.fake_room.commits, [1])
        self.assertIn("RESENT", text)

    def test_a_look_that_FAILS_posts_nothing(self):
        self.room(record(1))
        self.slack(TIMEOUT)
        self.poll()
        self.fake_slack.look_fails = True
        self.poll()
        self.assertEqual(len(self.fake_slack.posts), 1)
        self.assertEqual(self.fake_room.commits, [])

    def test_the_STAMP_decides_even_when_the_TEXT_matches(self):
        """An earlier post with the same words, stamped for a different seq,
        is not this one. Text alone would have matched it and the message
        would never have been sent."""
        stamp = {"event_type": self.mod.META_TYPE,
                 "event_payload": {"room": "human", "seq": 99}}
        self.room(record(100, text="ok", created_at=self.NOW * 1000))
        self.slack(stored=[{"ts": "%f" % (self.NOW - 30), "text": "*bob*: ok",
                            "bot_id": "B1", "metadata": stamp}])
        self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: ok"])
        self.assertEqual(self.fake_room.commits, [100])

    def test_a_stamp_for_ANOTHER_ROOM_is_not_this_message(self):
        stamp = {"event_type": self.mod.META_TYPE,
                 "event_payload": {"room": "elsewhere", "seq": 1}}
        self.room(record(1, created_at=self.NOW * 1000))
        self.slack(stored=[{"ts": "%f" % self.NOW, "text": "*bob*: message 1",
                            "bot_id": "B1", "metadata": stamp}])
        self.poll()
        self.assertEqual(len(self.fake_slack.posts), 1)

    # Without visible metadata, the look falls back to the text.

    def test_TEXT_fallback_finds_a_landed_post(self):
        self.room(record(1))
        self.slack(LANDED_BUT_LOST, metadata_visible=False)
        self.poll()
        _, text = self.poll()
        self.assertEqual(len(self.fake_slack.posts), 1)
        self.assertIn("ALREADY IN SLACK", text)

    def test_text_fallback_SKIPS_posts_this_process_made(self):
        """Two messages that say the same thing. The first one's post must
        not be mistaken for the second's."""
        self.room(record(1, text="ok"), record(2, text="ok"))
        self.slack({"ok": True}, TIMEOUT, metadata_visible=False)
        self.poll()
        self.poll()
        self.assertEqual(len(self.fake_slack.posts), 3)
        self.assertEqual(self.fake_room.commits, [1, 2])

    def test_text_fallback_reads_Slacks_ESCAPING(self):
        """Slack stores < > & as entities. Matching the raw text would never
        find a post with a comparison in it, and would post it twice."""
        self.room(record(1, text="a < b & c"))
        self.slack(LANDED_BUT_LOST, metadata_visible=False)
        self.poll()
        for message in self.fake_slack.stored:
            message["text"] = (message["text"].replace("&", "&amp;")
                               .replace("<", "&lt;"))
        self.poll()
        self.assertEqual(len(self.fake_slack.posts), 1)

    def test_a_refused_STAMP_is_dropped_and_the_post_retried(self):
        self.room(record(1), record(2))
        self.slack({"ok": False, "error": "metadata_must_be_sent_from_app"})
        _, text = self.poll()
        metas = [m for _, _, m in self.fake_slack.posts]
        self.assertIsNotNone(metas[0])
        self.assertEqual(metas[1:], [None, None])
        self.assertEqual(self.fake_room.commits, [1, 2])
        self.assertIn("metadata", text)

    def test_a_payload_error_the_STAMP_caused_does_not_hold_the_room(self):
        """invalid_arguments may be about the stamp. It is an extra; the
        message is not, so the message is tried without it first."""
        self.room(record(1), record(2))
        self.slack({"ok": False, "error": "invalid_arguments"})
        _, text = self.poll()
        self.assertEqual([m for _, _, m in self.fake_slack.posts][1:],
                         [None, None])
        self.assertEqual(self.fake_room.commits, [1, 2])
        self.assertIn("refused the relay stamp (invalid_arguments)", text)

    def test_a_payload_error_the_stamp_did_NOT_cause_keeps_the_stamp(self):
        bad = {"ok": False, "error": "invalid_arguments"}
        self.room(record(1))
        self.slack(bad, bad)
        self.poll()
        self.assertEqual(self.fake_room.commits, [])
        self.assertTrue(self.mod._OUT["metadata"])

    def test_text_fallback_needs_the_WHOLE_line_to_match(self):
        """After a restart nothing in memory says which posts are ours. "ok"
        is how "not ok" ends; taking one for the other claims a message that
        was never sent."""
        self.room(record(5, text="ok", created_at=self.NOW * 1000))
        self.slack(stored=[{"ts": "%f" % (self.NOW - 30), "bot_id": "B1",
                            "text": "*bob*: not ok"}])
        self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: ok"])

    def test_text_fallback_sees_past_the_LATE_mark(self):
        self.room(record(5, text="ok", created_at=self.NOW * 1000))
        self.slack(stored=[{"ts": "%f" % self.NOW, "bot_id": "B1",
                            "text": "*bob* (said 12 min ago): ok"}])
        self.poll()
        self.assertEqual(self.posted_texts(), [])
        self.assertEqual(self.fake_room.commits, [5])

    # ── the first post after a start ────────────────────────────────────────

    def test_the_STARTUP_look_finds_a_post_from_before_a_restart(self):
        stamp = {"event_type": self.mod.META_TYPE,
                 "event_payload": {"room": "human", "seq": 1}}
        self.room(record(1, created_at=self.NOW * 1000), record(2))
        self.slack(stored=[{"ts": "%f" % self.NOW, "text": "*bob*: message 1",
                            "bot_id": "B1", "metadata": stamp}])
        self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: message 2"])
        self.assertEqual(self.fake_room.commits, [1, 2])

    def test_the_startup_look_happens_ONCE(self):
        self.room(record(1), record(2))
        self.slack()
        self.poll()
        self.assertEqual(self.fake_slack.looks, 1)

    def test_a_FAILED_startup_look_counts_as_later(self):
        self.room(record(1))
        self.slack()
        self.fake_slack.look_fails = True
        self.poll()
        self.assertEqual((self.fake_slack.posts, self.fake_room.commits),
                         ([], []))

    def test_a_look_refused_for_a_REVOKED_TOKEN_holds_and_names_the_fix(self):
        """After a restart the look is the first call made, so a dead token
        shows up here and not on a post."""
        self.room(record(1))
        self.slack()
        self.fake_slack.look_answer = {"ok": False, "error": "invalid_auth"}
        _, text = self.poll()
        self.assertIn("HELD", text)
        self.assertIn("invalid_auth", self.alive()["held"]["reason"])
        self.assertIn("bot token", self.alive()["held"]["fix"])
        self.assertEqual(self.fake_room.commits, [])

    def test_a_look_missing_its_scope_names_the_HISTORY_scope(self):
        self.room(record(1))
        self.slack()
        self.fake_slack.look_answer = {"ok": False, "error": "missing_scope"}
        self.poll()
        self.assertIn("channels:history", self.alive()["held"]["fix"])

    def test_a_RATE_LIMITED_look_waits_as_long_as_Slack_asked(self):
        self.room(record(1))
        self.slack()
        self.fake_slack.look_answer = {"ok": False, "error": "ratelimited",
                                       "retry_after": "60"}
        self.poll()
        self.poll()
        self.assertEqual(self.fake_slack.looks, 1)

    def test_the_look_reaches_back_BEFORE_the_message_was_said(self):
        """Clocks differ. A window starting at the record's own time would
        miss a post Slack timed a little earlier."""
        self.room(record(1, created_at=self.NOW * 1000))
        self.slack()
        seen = []
        real = self.fake_slack.history
        self.fake_slack.history = lambda oldest=None, **kw: (
            seen.append(oldest) or real(oldest, **kw))
        self.poll()
        self.assertLessEqual(float(seen[0]),
                             self.NOW - self.mod.LOOK_SKEW_SEC)


class LateLabelTest(OutFixture):
    def test_a_message_said_LONG_ago_is_marked(self):
        self.room(record(1, text="hi", created_at=(self.NOW - 3 * 3600) * 1000))
        self.slack()
        self.poll()
        self.assertEqual(self.posted_texts(), ["*bob* (said 3 h ago): hi"])

    def test_a_FRESH_message_is_not(self):
        self.room(record(1, text="hi", created_at=(self.NOW - 60) * 1000))
        self.slack()
        self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: hi"])

    def test_the_mark_starts_at_ten_minutes(self):
        self.assertIsNone(self.mod.said_ago((self.NOW - 599) * 1000))
        self.assertEqual(self.mod.said_ago((self.NOW - 600) * 1000),
                         "said 10 min ago")


class CliSeamTest(OutFixture):
    """The bridge's two calls to the CLI, by their argv."""

    def setUp(self):
        super().setUp()
        self.argv = []
        self.answer = (0, "[]")

        class Done:
            def __init__(done, code, out):
                done.returncode, done.stdout, done.stderr = code, out, ""

        def run(command, **kw):
            self.argv.append(command)
            return Done(*self.answer)
        self.mod.subprocess = type("S", (), {"run": staticmethod(run)})

    def test_looking_at_what_waits_PEEKS(self):
        self.mod.peek_records("human", "me")
        self.assertIn("--peek", self.argv[0])

    def test_waiting_for_human_peeks_so_CHECK_consumes_nothing(self):
        self.mod.waiting_for_human("human", "me")
        self.assertIn("--peek", self.argv[0])

    def test_a_claim_is_bounded_by_the_seq(self):
        self.assertTrue(self.mod.commit("human", "me", 7))
        command = self.argv[0]
        self.assertEqual(command[command.index("--through") + 1], "7")
        self.assertNotIn("--peek", command)

    def test_a_claim_that_FAILED_says_so(self):
        self.answer = (5, "")
        self.assertFalse(self.mod.commit("human", "me", 7))


class SlackHttpTest(OutFixture):
    def test_HTTP_429_is_a_rate_limit_with_its_retry_after(self):
        def refuse(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 429, "Too Many",
                                         {"Retry-After": "12"}, None)
        # The real one, taken BEFORE the patch. This cleanup used to look it
        # up when it was registered, after the patch, so it "restored" the
        # stub: every later test in the process that reached urlopen got a
        # 429. The one-process run hid it, because test_bridge, the file that
        # notices, sorts first; a worker process ran test_bridge after it.
        real = self.mod.urllib.request.urlopen
        self.mod.urllib.request.urlopen = refuse
        self.addCleanup(setattr, self.mod.urllib.request, "urlopen", real)
        posted = self.mod.Slack("x", "C1").post("hi")
        self.assertEqual((posted["ok"], posted["error"], posted["retry_after"]),
                         (False, "ratelimited", "12"))


class ChainTest(unittest.TestCase):
    """Condition 6: the whole chain, with the real CLI against FakeServer.

    Slack is down for two polls, then up. Every message is posted once, in
    order, and `pending` for the bridge identity falls by one only as each
    message lands.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["CLAUDE_PROJECT_DIR"] = self.tmp.name
        self.addCleanup(os.environ.pop, "CLAUDE_PROJECT_DIR", None)
        self.cli = load("llm_chat")
        self.server = FakeServer()
        self.cli.call = self.server.call
        self.server.channel("human")
        self.server.membership("human", "me", seen_seq=0)
        self.server.membership("human", "bob", seen_seq=0)
        for seq in (1, 2, 3):
            self.server.message("human", seq, "bob", "message %d" % seq)
        self.bridge = load("llm-chat-slack")
        self.bridge.STATE = self.tmp.name
        for name in ("CURSOR", "THREADS", "REPLIES", "ASKED", "ALIVE"):
            setattr(self.bridge, name, os.path.join(
                self.tmp.name, "slack-%s.json" % name.lower()))
        self.bridge.run_cli = self.run_cli

    def run_cli(self, args, timeout=15):
        argv = sys.argv
        sys.argv = ["llm_chat", "--server", "http://127.0.0.1:1"] + list(args)
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    code = self.cli.main() or 0
                except SystemExit as stop:
                    code = (stop.code if isinstance(stop.code, int)
                            else 0 if stop.code is None else 1)
        finally:
            sys.argv = argv
        return code, out.getvalue(), err.getvalue()

    def pending(self):
        code, out, _ = self.run_cli(["pending", "human", "--as", "me"])
        self.assertEqual(code, 0, out)
        return json.loads(out)["pending"]

    def test_SLACK_DOWN_THEN_UP_loses_nothing_and_repeats_nothing(self):
        chain = self

        class Slack(ScriptedSlack):
            down = True

            def post(self, text, thread_ts=None, metadata=None):
                chain.seen_pending.append(chain.pending())
                if self.down:
                    self.posts.append((text, thread_ts, metadata))
                    raise DOWN
                return super().post(text, thread_ts, metadata)

            def history(self, oldest=None, include_metadata=False):
                if self.down:
                    raise DOWN
                return super().history(oldest, include_metadata)

        self.seen_pending = []
        slack = Slack([])
        config = {"room": "human", "identity": "me",
                  "slack": {"bot_token": "x", "channel": "C1"}}
        quiet = io.StringIO()
        with redirect_stdout(quiet), redirect_stderr(quiet):
            for _ in range(2):
                self.bridge.pump_out(config, slack)
                self.assertEqual(self.pending(), 3)
            slack.down = False
            self.bridge.pump_out(config, slack)
        self.assertEqual(self.pending(), 0)
        self.assertEqual([m["text"] for m in slack.stored],
                         ["*bob*: message 1", "*bob*: message 2",
                          "*bob*: message 3"])
        # Counted at the moment of each post, once Slack was up.
        self.assertEqual(self.seen_pending, [3, 2, 1])


if __name__ == "__main__":
    unittest.main()
