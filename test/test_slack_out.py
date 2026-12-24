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
        self.peeks = 0
        self.sinces = 0
        self.born = 1000       # the room's created_at: a reopened room differs

    def peek(self, room, identity):
        self.peeks += 1
        if self.peek_fails:
            return None
        return [dict(r) for r in self.records if r["seq"] > self.cursor]

    def since(self, room, identity, seq):
        """`read --since SEQ`: whatever the cursor says, and moving nothing."""
        self.sinces += 1
        if self.peek_fails:
            return None
        return [dict(r) for r in self.records if r["seq"] > seq]

    def room_born(self, room):
        return self.born

    def other_reader(self, seq):
        """Someone else ran a consuming `read` as the bridge's identity."""
        self.cursor = max(self.cursor, seq)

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
        self.clock = [self.NOW]
        self.patch_module()
        self.config = {"room": "human", "identity": "me",
                       "slack": {"bot_token": "x", "channel": "C1"}}
        self.log = []

    def patch_module(self):
        for name in ("CURSOR", "THREADS", "REPLIES", "ASKED", "ALIVE",
                     "CLAIMED"):
            setattr(self.mod, name, os.path.join(
                self.tmp.name, "slack-%s.json" % name.lower()))
        self.mod.now = lambda: self.clock[0]

    def restart(self):
        """A fresh bridge process: nothing in memory, the same files."""
        self.mod = load("llm-chat-slack")
        self.mod.STATE = self.tmp.name
        self.patch_module()
        self.wire_room()

    def room(self, *records):
        self.fake_room = FakeRoom(self.log, list(records))
        self.wire_room()
        return self.fake_room

    def wire_room(self):
        self.mod.peek_records = self.fake_room.peek
        self.mod.since_records = self.fake_room.since
        self.mod.room_born = self.fake_room.room_born
        self.mod.commit = self.fake_room.commit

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

    def test_the_STAMP_says_when_the_message_was_said(self):
        self.room(record(7, created_at=self.NOW * 1000))
        self.slack()
        self.poll()
        self.assertEqual(
            self.fake_slack.posts[0][2]["event_payload"],
            {"room": "human", "seq": 7, "created_at": self.NOW * 1000})

    def stamped_post(self, text, **payload):
        """A post already in Slack, stamped #1 of this room."""
        return {"ts": "%f" % self.NOW, "text": text, "bot_id": "B1",
                "metadata": {"event_type": self.mod.META_TYPE,
                             "event_payload": dict({"room": "human", "seq": 1},
                                                   **payload)}}

    def test_the_same_number_in_a_room_OPENED_AGAIN_is_another_message(self):
        """SLACK-005b. Even with the same words, said at another time."""
        self.room(record(1, text="ok", created_at=self.NOW * 1000))
        self.slack(stored=[self.stamped_post(
            "*bob*: ok", created_at=self.NOW * 1000 - 5000)])
        self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: ok"])

    def test_a_stamp_that_does_not_say_WHEN_is_settled_by_its_words(self):
        """Posts made before the stamp carried the time."""
        for words, posted in (("*bob*: old words", 1), ("*bob*: message 1", 0)):
            with self.subTest(words=words):
                self.setUp()
                self.room(record(1, created_at=self.NOW * 1000))
                self.slack(stored=[self.stamped_post(words)])
                self.poll()
                self.assertEqual(len(self.fake_slack.posts), posted)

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


class SecondReaderTest(OutFixture):
    """SLACK-006. Something else reading as the bridge's identity moves the
    cursor the bridge used to read from, and those messages never reached
    Slack. The bridge now reads from its OWN position, posts them anyway,
    and says so."""

    def setUp(self):
        super().setUp()
        self.addCleanup(os.environ.pop, "LLM_CHAT_SERVER", None)
        os.environ.pop("LLM_CHAT_SERVER", None)

    def settled_one(self):
        """A bridge that has relayed #1, so it has a position."""
        room = self.room(record(1))
        self.slack()
        self.poll()
        return room

    def position(self):
        with open(self.mod.CLAIMED) as f:
            return json.load(f)

    def write_position(self, **fields):
        found = {"server": "http://localhost:7717", "room": "human",
                 "identity": "me", "born": 1000, "seq": 5, "at": None}
        found.update(fields)
        with open(self.mod.CLAIMED, "w") as f:
            json.dump(found, f)

    def test_a_message_ANOTHER_READER_took_is_posted_anyway(self):
        room = self.settled_one()
        room.records += [record(2), record(3)]
        room.other_reader(2)
        _, text = self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: message 1",
                                               "*bob*: message 2",
                                               "*bob*: message 3"])
        self.assertIn("SOMETHING ELSE READ #2 AS 'me'", text)
        shared = self.alive().get("shared") or {}
        self.assertEqual((shared.get("seqs"), shared.get("count")), ([2, 2], 1))

    def test_EVERYTHING_taken_is_posted_when_the_peek_is_empty(self):
        room = self.settled_one()
        room.records += [record(2), record(3)]
        room.other_reader(3)
        _, text = self.poll()
        self.assertEqual(self.posted_texts()[1:], ["*bob*: message 2",
                                                   "*bob*: message 3"])
        self.assertIn("SOMETHING ELSE READ #2..#3 AS 'me'", text)

    def test_the_position_is_saved_for_server_room_and_identity(self):
        self.settled_one()
        found = self.position()
        self.assertEqual((found["server"], found["room"], found["identity"],
                          found["seq"], found["born"]),
                         ("http://localhost:7717", "human", "me", 1, 1000))

    def test_NOBODY_ELSE_reading_costs_no_extra_peek_and_says_nothing(self):
        room = self.settled_one()
        peeks = room.peeks
        _, text = self.poll()
        self.assertEqual(room.peeks, peeks, "an idle poll peeked twice")
        room.records.append(record(2))
        _, text = self.poll()
        self.assertEqual(self.posted_texts()[1:], ["*bob*: message 2"])
        self.assertNotIn("SOMETHING ELSE", text)
        self.mod.beat("human")
        self.assertNotIn("shared", self.alive())

    def test_a_taken_message_is_said_ONCE_even_while_it_is_kept(self):
        room = self.settled_one()
        room.records.append(record(2))
        room.other_reader(2)
        self.fake_slack.answers = [DOWN]
        first = self.poll()[1]
        again = self.poll()[1]
        self.assertIn("SOMETHING ELSE READ #2", first)
        self.assertNotIn("SOMETHING ELSE", again)
        self.assertEqual(self.posted_texts()[1:], ["*bob*: message 2"] * 2)
        self.assertEqual((self.alive().get("shared") or {}).get("count"), 1)

    def test_a_taken_message_Slack_did_not_take_is_KEPT(self):
        """SLACK-003 holds on this path too."""
        room = self.settled_one()
        room.records.append(record(2))
        room.other_reader(2)
        self.fake_slack.answers = [DOWN]
        self.poll()
        self.assertEqual(self.position()["seq"], 1)
        self.poll()
        self.assertEqual(self.position()["seq"], 2)

    # ── a restart ───────────────────────────────────────────────────────────

    def test_a_RESTART_posts_what_another_reader_took_and_only_once(self):
        room = self.settled_one()
        self.restart()
        room.records += [record(2)]
        room.other_reader(2)
        _, text = self.poll()
        self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: message 1",
                                               "*bob*: message 2"])
        self.assertIn("SOMETHING ELSE READ #2", text)

    def test_a_post_whose_CLAIM_failed_is_not_posted_again_after_a_RESTART(self):
        """Condition 1. The position moves when Slack accepts, before the
        claim, so a restart cannot lose the fact that it went. The Slack look
        finds nothing here, as it would once the post is out of its window."""
        room = self.room(record(1))
        room.commit_fails = 1
        self.slack()
        self.poll()
        self.restart()
        self.fake_slack.look_answer = {"ok": True, "messages": []}
        self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: message 1"])
        self.assertEqual(room.cursor, 1, "the claim never caught up")

    # ── a position that cannot be saved or read ─────────────────────────────

    def test_a_state_file_that_SAVES_AGAIN_is_the_answer_again(self):
        """What was kept in memory is only for as long as it cannot be saved:
        a person deletes this file to skip a backlog."""
        blocked = os.path.join(self.tmp.name, "blocked")
        with open(blocked, "w"):
            pass
        path = os.path.join(blocked, "state.json")
        with redirect_stderr(io.StringIO()):
            self.mod.save_state(path, {"n": 1})
        self.assertEqual(self.mod.load_state(path), {"n": 1})
        os.unlink(blocked)
        self.mod.save_state(path, {"n": 2})
        self.assertEqual(self.mod.load_state(path), {"n": 2})
        os.unlink(path)
        self.assertIsNone(self.mod.load_state(path))

    def test_a_position_that_CANNOT_BE_SAVED_is_kept_in_memory(self):
        """Condition 2. Said once, and nothing posted twice."""
        blocker = os.path.join(self.tmp.name, "a-file")
        open(blocker, "w").close()
        self.mod.CLAIMED = os.path.join(blocker, "slack-claimed.json")
        room = self.room(record(1), record(2))
        self.slack()
        _, first = self.poll()
        room.records.append(record(3))
        room.other_reader(3)
        _, again = self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: message 1",
                                               "*bob*: message 2",
                                               "*bob*: message 3"])
        self.assertEqual(first.count("could not save"), 1)
        self.assertNotIn("could not save", again)
        self.assertIn("SOMETHING ELSE READ #3", again)

    def test_an_UNREADABLE_position_is_no_position(self):
        with open(self.mod.CLAIMED, "w") as f:
            f.write('{"seq": 4, "ro')
        self.room(record(1))
        self.slack()
        _, text = self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: message 1"])
        self.assertNotIn("SOMETHING ELSE", text)

    def test_a_position_for_ANOTHER_identity_room_or_server_is_not_used(self):
        """Condition 3. slack.json changed to another identity must not
        reuse the old one's position."""
        for change in ({"identity": "bob"}, {"room": "elsewhere"},
                       {"server": "http://elsewhere:7717"}):
            with self.subTest(change=change):
                self.write_position(**change)
                room = self.room(record(1), record(2))
                self.restart()       # nothing in memory from the last one
                self.slack()
                self.poll()
                self.assertEqual(room.sinces, 0)
                self.assertEqual(len(self.posted_texts()), 2)

    # ── condition 4: a missing record at the position ───────────────────────

    def test_a_RECREATED_room_reads_from_the_cursor(self):
        self.write_position(seq=5, at=111)
        room = self.room(record(1), record(2))
        room.born = 2000
        self.slack()
        _, text = self.poll()
        self.assertEqual(len(self.posted_texts()), 2)
        self.assertNotIn("SOMETHING ELSE", text)
        self.assertEqual(self.position()["born"], 2000)

    def test_a_room_RECREATED_WHILE_THE_BRIDGE_RUNS_reads_from_the_cursor(self):
        """The birth this process remembers is the old room's: when the
        record at the position is missing it is looked up again."""
        room = self.settled_one()
        room.records = [record(1, "new 1", created_at=self.NOW * 1000),
                        record(2, "new 2", created_at=self.NOW * 1000)]
        room.cursor = 0
        room.born = 2000
        self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: message 1",
                                               "*bob*: new 1",
                                               "*bob*: new 2"])

    def test_a_second_reader_in_the_RECREATED_room_is_reported_too(self):
        """What was already reported counts in the old room's numbers."""
        room = self.settled_one()
        room.records += [record(2), record(3)]
        room.other_reader(3)
        self.assertIn("SOMETHING ELSE READ #2..#3", self.poll()[1])
        room.records = [record(1, "new 1", created_at=self.NOW * 1000)]
        room.cursor = 0
        room.born = 2000
        self.poll()
        room.records.append(record(2, "new 2"))
        room.other_reader(2)
        self.assertIn("SOMETHING ELSE READ #2 AS 'me'", self.poll()[1])

    def test_a_recreated_room_that_GREW_PAST_the_old_seq_loses_nothing(self):
        self.write_position(seq=5, at=111)
        room = self.room(*[record(n) for n in range(1, 8)])
        room.born = 2000
        self.slack()
        self.poll()
        self.assertEqual(len(self.posted_texts()), 7)

    def test_ONE_DELETED_message_is_not_a_recreated_room(self):
        self.write_position(seq=5, at=111)
        room = self.room(*[record(n) for n in (1, 2, 3, 4, 6, 7)])
        room.cursor = 5
        self.slack()
        _, text = self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: message 6",
                                               "*bob*: message 7"])
        self.assertNotIn("SOMETHING ELSE", text)

    def test_a_deleted_message_ANOTHER_READER_passed_still_posts_the_rest(self):
        self.write_position(seq=5, at=111)
        room = self.room(*[record(n) for n in (1, 2, 3, 4, 6, 7)])
        room.cursor = 7
        self.slack()
        _, text = self.poll()
        self.assertEqual(self.posted_texts(), ["*bob*: message 6",
                                               "*bob*: message 7"])
        self.assertIn("SOMETHING ELSE READ #6..#7", text)

    def test_a_room_whose_birth_CANNOT_BE_TOLD_reads_from_the_cursor(self):
        self.write_position(seq=5, at=111)
        room = self.room(record(1), record(2))
        room.born = None
        self.slack()
        self.poll()
        self.assertEqual(len(self.posted_texts()), 2)

    def test_a_stopped_bridge_clears_its_position_with_the_room(self):
        self.assertIn(self.mod.CLAIMED, self.mod.room_state_files())


class StartSeamTest(OutFixture):
    """The real seams OneBridgeTest swaps out, run once each."""

    def test_pid_alive_tells_a_live_pid_a_gone_one_and_nonsense(self):
        child = __import__("subprocess").Popen([sys.executable, "-c", ""])
        child.wait()           # reaped: the pid names nothing now
        self.assertIs(self.mod.pid_alive(os.getpid()), True)
        self.assertIs(self.mod.pid_alive(child.pid), False)
        for nonsense in (0, -1, True, "12", None):
            self.assertIsNone(self.mod.pid_alive(nonsense))

    def test_nap_sleeps_and_mono_reads_the_monotonic_clock(self):
        slept = []
        fake = type("T", (), {"sleep": staticmethod(slept.append),
                              "monotonic": staticmethod(lambda: 42.0)})
        real = self.mod.time
        self.mod.time = fake
        self.addCleanup(setattr, self.mod, "time", real)
        self.mod.nap(5)
        self.assertEqual((slept, self.mod.mono()), ([5], 42.0))


class OneBridgeTest(OutFixture):
    """SLACK-007. Two bridges in one checkout would post everything twice,
    so the second refuses. The decision is a lock its holder keeps for life;
    the heartbeat's pid only goes into the words."""

    def setUp(self):
        super().setUp()
        self.mono = [100.0]
        self.mod.mono = lambda: self.mono[0]
        self.naps = []

        def nap(seconds):
            self.naps.append(seconds)
            self.mono[0] += seconds
        self.mod.nap = nap
        self.served = []
        self.mod.serve = lambda config, slack, poll: self.served.append(
            config) or 0
        self.mod.load_config = lambda: self.config
        argv = sys.argv
        sys.argv = ["llm-chat-slack"]
        self.addCleanup(setattr, sys, "argv", argv)
        self.held = __import__("contextlib").ExitStack()
        self.addCleanup(self.held.close)

    def hold_lock(self):
        state = self.held.enter_context(self.mod.claim.handover(
            self.tmp.name, 0, name=self.mod.LOCK_NAME))
        self.assertEqual(state, self.mod.claim.HELD)

    def beat_from(self, pid, ago=0):
        with open(self.mod.ALIVE, "w") as f:
            json.dump({"room": "human", "pid": pid,
                       "at": int((self.NOW - ago) * 1000)}, f)

    def run_main(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = self.mod.main()
        return code, out.getvalue()

    def test_a_SECOND_bridge_refuses_and_names_the_first(self):
        self.hold_lock()
        self.beat_from(4242, ago=7)
        self.mod.pid_alive = lambda pid: True
        code, text = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual(self.served, [])
        self.assertIn("ANOTHER BRIDGE IS ALREADY RUNNING", text)
        self.assertIn("pid 4242", text)
        self.assertIn("7s ago", text)

    def test_it_WAITS_a_few_seconds_before_refusing(self):
        """Condition 8. Measured on the injected clock, not slept."""
        self.hold_lock()
        self.run_main()
        self.assertGreaterEqual(sum(self.naps), self.mod.START_WAIT_SEC)
        self.assertLess(sum(self.naps), self.mod.START_WAIT_SEC + 1)

    def test_a_RESTART_whose_old_bridge_exits_during_the_wait_starts(self):
        """An upgrade restarts the bridge under launchd: the old one is
        still exiting when the new one starts."""
        self.hold_lock()
        nap = self.mod.nap

        def old_one_exits(seconds):
            self.held.close()
            nap(seconds)
        self.mod.nap = old_one_exits
        code, text = self.run_main()
        self.assertEqual((code, len(self.served)), (0, 1))
        self.assertNotIn("ANOTHER BRIDGE", text)

    def test_a_DEAD_predecessor_is_named_and_taken_over_from(self):
        self.beat_from(4242)
        self.mod.pid_alive = lambda pid: False
        code, text = self.run_main()
        self.assertEqual((code, len(self.served)), (0, 1))
        self.assertIn("the last bridge (pid 4242) is gone", text)

    def test_its_OWN_beat_is_not_a_predecessor(self):
        self.beat_from(os.getpid())
        code, text = self.run_main()
        self.assertEqual(code, 0)
        self.assertNotIn("is gone", text)

    def test_a_lock_that_CANNOT_BE_TAKEN_is_not_a_second_bridge(self):
        """Condition 7: an error taking the lock starts the bridge and says
        so, rather than refusing as if another one were running."""
        blocker = os.path.join(self.tmp.name, "a-file")
        open(blocker, "w").close()
        self.mod.STATE = blocker
        code, text = self.run_main()
        self.assertEqual((code, len(self.served)), (0, 1))
        self.assertNotIn("ANOTHER BRIDGE", text)
        self.assertIn("could not take", text)

    def test_CHECK_runs_beside_a_running_bridge(self):
        self.hold_lock()
        sys.argv = ["llm-chat-slack", "--check"]
        self.mod.check = lambda config: 0
        code, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(self.naps, [])

    def test_a_CHILD_process_does_not_keep_the_lock(self):
        """Condition 7. The bridge runs the CLI as a child on every poll; a
        child that inherited the descriptor would hold the lock after the
        bridge died, and every restart would refuse."""
        import subprocess
        child = None
        with self.mod.claim.handover(self.tmp.name, 0,
                                     name=self.mod.LOCK_NAME) as state:
            self.assertEqual(state, self.mod.claim.HELD)
            child = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"],
                stdin=subprocess.PIPE, close_fds=False)
        try:
            with self.mod.claim.handover(self.tmp.name, 0,
                                         name=self.mod.LOCK_NAME) as again:
                self.assertEqual(again, self.mod.claim.HELD)
        finally:
            child.stdin.close()
            child.wait()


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
        self.start_bridge()

    def start_bridge(self):
        """A fresh bridge process: nothing in memory, the same files."""
        self.bridge = load("llm-chat-slack")
        self.bridge.STATE = self.tmp.name
        for name in ("CURSOR", "THREADS", "REPLIES", "ASKED", "ALIVE",
                     "CLAIMED"):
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

    CONFIG = {"room": "human", "identity": "me",
              "slack": {"bot_token": "x", "channel": "C1"}}

    def pump(self, slack):
        quiet = io.StringIO()
        with redirect_stdout(quiet), redirect_stderr(quiet):
            self.bridge.pump_out(self.CONFIG, slack)
        return quiet.getvalue()

    def test_a_message_ANOTHER_READER_consumed_still_reaches_Slack(self):
        """SLACK-006 end to end: a consuming `read --as me` beside the bridge
        used to take messages Slack then never saw."""
        os.environ.pop("LLM_CHAT_SERVER", None)
        slack = ScriptedSlack([])
        self.pump(slack)
        self.server.message("human", 4, "bob", "message 4")
        self.server.message("human", 5, "bob", "message 5")
        code, _, _ = self.run_cli(["read", "human", "--as", "me"])
        self.assertEqual(code, 0)
        self.assertEqual(self.pending(), 0, "the other reader took nothing")
        said = self.pump(slack)
        self.assertEqual([m["text"] for m in slack.stored][3:],
                         ["*bob*: message 4", "*bob*: message 5"])
        self.assertIn("SOMETHING ELSE READ #4..#5 AS 'me'", said)

    def test_a_backlog_is_SKIPPED_ON_PURPOSE_as_the_README_says(self):
        """Condition 6: reading as the identity no longer clears a backlog,
        so the README gives a way that does: stop the bridge, delete its
        position, read as the identity, start it again."""
        os.environ.pop("LLM_CHAT_SERVER", None)
        slack = ScriptedSlack([])
        self.pump(slack)
        self.assertTrue(os.path.exists(self.bridge.CLAIMED))
        self.server.message("human", 4, "bob", "message 4")
        self.server.message("human", 5, "bob", "message 5")
        os.remove(self.bridge.CLAIMED)
        code, _, _ = self.run_cli(["read", "human", "--as", "me"])
        self.assertEqual(code, 0)
        self.start_bridge()
        said = self.pump(slack)
        self.assertEqual(len(slack.stored), 3, "the skipped backlog was posted")
        self.assertNotIn("SOMETHING ELSE", said)
        self.server.message("human", 6, "bob", "message 6")
        self.pump(slack)
        self.assertEqual(slack.stored[-1]["text"], "*bob*: message 6")

    def test_a_LONG_backlog_comes_back_whole(self):
        """Condition 5: no page cap cuts what waited through an outage."""
        for seq in range(4, 301):
            self.server.message("human", seq, "bob", "message %d" % seq)
        self.assertEqual(len(self.bridge.since_records("human", "me", 0)), 300)
        self.assertEqual(len(self.bridge.peek_records("human", "me")), 300)

    def test_a_claim_BELOW_the_cursor_claims_nothing_and_succeeds(self):
        """The first poll after a restart claims up to its saved position,
        which another reader may already have passed."""
        code, _, _ = self.run_cli(["read", "human", "--as", "me"])
        self.assertEqual(code, 0)
        self.assertTrue(self.bridge.commit("human", "me", 1))
        self.assertEqual(self.pending(), 0)

    def test_the_room_list_says_when_the_room_was_made(self):
        self.server.get_channel("human")["created_at"] = 1234
        self.assertEqual(self.bridge.room_born("human"), 1234)


if __name__ == "__main__":
    unittest.main()
