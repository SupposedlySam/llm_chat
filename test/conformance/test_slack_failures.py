"""What the Slack bridge does when a message cannot get through, either way.

Into the room (SLACK-002): the fake server refuses one `say` for good (HTTP 400:
exit 1) or throttles it until it gives up (exit 3). Toward Slack (SLACK-003): the
fake Slack refuses a post, throttles it or refuses its thread. Judged on the
room's transcript, the fake server's wire, the fake Slack's call log and the
bridge's log: the order of recorded events, not the clock, except where a wait
is itself the promise (`Retry-After`), which is judged as a lower bound.
"""
import json

from .bridges import BridgeCase
from .fakeslack import CHANNEL
from .harness import proves


def texts_of(transcript):
    return [m.get("text") for m in transcript]


class IntoTheRoomTest(BridgeCase):
    def attempts(self, text):
        """How many times a `say` carrying `text` reached the server."""
        return len([w for w in self.server.wrote("messages", "create")
                    if text in json.dumps(w[3])])

    def has(self, room, *texts):
        return lambda: (lambda t: all(x in texts_of(t) for x in texts) and t)(
            self.a.transcript(room))

    @proves("SLACK-002")
    def test_a_message_the_room_refuses_is_skipped_and_never_offered_again(self):
        fake = self.slack()
        room = self.human_room(fake)
        leash = self.start_slack()
        leash.wait_log("bridging")
        self.server.fail("messages", "create", status=400, times=1)
        fake.person_says("refused one")
        fake.person_says("next one")
        self.wait(self.has(room, "next one"), "the message after the refused one")
        leash.wait_log("SKIPPED")
        fake.person_says("a later one")
        transcript = self.wait(self.has(room, "a later one"), "a later message")
        self.assertNotIn("refused one", texts_of(transcript))
        self.assertEqual(self.attempts("refused one"), 1,
                         "the refused message was offered again")
        self.assertEqual(texts_of(transcript).count("next one"), 1)

    @proves("SLACK-002")
    def test_a_message_that_may_have_landed_stops_the_relay_and_lands_once(self):
        fake = self.slack()
        room = self.human_room(fake)
        leash = self.start_slack()
        leash.wait_log("bridging")
        # Throttled until the relay gives up with exit 3 (nothing applied,
        # may work later), then let through.
        self.server.throttle("messages", "create", times=99)
        first = fake.person_says("maybe landed")
        fake.person_says("behind it")
        leash.wait_log("(exit 3)")
        self.server.faults.clear()
        transcript = self.wait(self.has(room, "maybe landed", "behind it"),
                               "both messages in the room")
        said = texts_of(transcript)
        self.assertEqual(said.count("maybe landed"), 1, said)
        self.assertEqual(said.count("behind it"), 1, said)
        self.assertLess(said.index("maybe landed"), said.index("behind it"),
                        "the relay went past a message that may still arrive")
        self.assertGreaterEqual(self.attempts("maybe landed"), 2)
        # The key it was offered under is slack:<channel>:<ts>: the same
        # send under that key is the message already stored.
        again = self.a.ok("say", room, "maybe landed", "--once",
                          "slack:%s:%s" % (CHANNEL, first), agent="bob")
        self.assertIn("already stored", again.out)

    @proves("SLACK-002")
    def test_a_thread_reply_that_may_have_landed_lands_once_and_in_order(self):
        fake = self.slack()
        room = self.human_room(fake)
        self.ok("say", room, "a question")
        leash = self.start_slack()
        parent = self.wait_posts(fake, 1)[0]["ts"]
        leash.wait_log("bridging")
        self.server.throttle("messages", "create", times=99)
        first = fake.person_says("reply one", thread_ts=parent)
        fake.person_says("reply two", thread_ts=parent)
        leash.wait_log("(exit 3)")
        self.server.faults.clear()
        said = texts_of(self.wait(self.has(room, "reply one", "reply two"),
                                  "both replies in the room"))
        self.assertEqual(said.count("reply one"), 1, said)
        self.assertEqual(said.count("reply two"), 1, said)
        self.assertLess(said.index("reply one"), said.index("reply two"))
        # A reply is keyed like any message: slack:<channel>:<its own ts>.
        again = self.a.ok("say", room, "reply one", "--once",
                          "slack:%s:%s" % (CHANNEL, first), agent="bob")
        self.assertIn("already stored", again.out)

    @proves("SLACK-002")
    def test_an_edited_message_is_keyed_by_its_edit(self):
        fake = self.slack()
        room = self.human_room(fake)
        ts = fake.person_says("first wording")
        fake.edit(ts, "second wording")
        edited = fake.edit_ts(ts)
        self.start_slack()
        self.wait(self.has(room, "second wording"), "the edited message")
        again = self.a.ok("say", room, "second wording", "--once",
                          "slack:%s:%s:%s" % (CHANNEL, ts, edited), agent="bob")
        self.assertIn("already stored", again.out)


class TowardSlackTest(BridgeCase):
    def attempted(self, fake):
        """The text of every chat.postMessage call, in order, with its
        answer's error or None."""
        return [((c.body or {}).get("text") or "",
                 c.answer.get("error") if isinstance(c.answer, dict) else
                 c.answer) for c in fake.posts()]

    @proves("SLACK-003")
    def test_a_post_slack_can_never_take_is_skipped_and_claimed(self):
        fake = self.slack()
        room = self.human_room(fake)
        fake.refuse("chat.postMessage", "msg_too_long", times=1)
        self.ok("say", room, "too long for slack")
        self.ok("say", room, "fits")
        leash = self.start_slack()
        posts = self.wait_posts(fake, 1)
        self.assertIn("fits", posts[0]["text"])
        leash.wait_log("SKIPPED")
        # Both are claimed: nothing waits for the identity any more.
        self.wait(lambda: not self.a.cli("read", room, "--peek", "--json",
                                         agent="bob").json,
                  "both messages claimed for the identity")

    @proves("SLACK-003")
    def test_a_refused_post_is_kept_and_the_ones_behind_it_wait_in_order(self):
        fake = self.slack()
        room = self.human_room(fake)
        fake.refuse("chat.postMessage", "something_new", times=1)
        for text in ("one", "two", "three"):
            self.ok("say", room, text)
        self.start_slack()
        self.wait_posts(fake, 3)
        attempts = self.attempted(fake)
        said = [next(w for w in ("one", "two", "three") if w in text)
                for text, _ in attempts]
        self.assertEqual(said, ["one", "one", "two", "three"], attempts)
        self.assertEqual(attempts[0][1], "something_new")
        self.assertEqual([m for m in fake.texts()
                          if not any(w in m for w in ("one", "two", "three"))],
                         [])

    @proves("SLACK-003")
    def test_a_rate_limit_is_waited_out_and_the_message_kept(self):
        fake = self.slack()
        room = self.human_room(fake)
        fake.throttle("chat.postMessage", retry_after=2)
        self.ok("say", room, "after the limit")
        self.start_slack()
        posts = self.wait_posts(fake, 1)
        self.assertIn("after the limit", posts[0]["text"])
        calls = fake.posts()
        self.assertEqual(calls[0].answer, "429")
        self.assertGreaterEqual(calls[1].at - calls[0].at, 2.0,
                                "Retry-After: 2 was not honoured")

    @proves("SLACK-003")
    def test_a_reply_whose_thread_is_refused_goes_to_top_level_with_a_note(self):
        fake = self.slack()
        room = self.human_room(fake)
        self.ok("say", room, "into a missing thread", "--thread", "1.000999")
        self.start_slack()
        post = self.wait_posts(fake, 1)[0]
        self.assertNotIn("thread_ts", post)
        self.assertIn("into a missing thread", post["text"])
        self.assertIn("thread", post["text"].replace(
            "into a missing thread", "").lower())
        self.assertEqual(self.attempted(fake)[0][1], "thread_not_found")

    @proves("SLACK-003")
    def test_a_message_posted_ten_minutes_late_is_marked_and_a_fresh_one_not(self):
        fake = self.slack()
        room = self.human_room(fake)
        self.ok("say", room, "said long ago")
        self.age_last_message(room, minutes=11)
        self.ok("say", room, "said just now")
        self.start_slack()
        old, new = self.wait_posts(fake, 2)[:2]
        self.assertIn("said long ago", old["text"])
        self.assertIn("ago", old["text"].replace("said long ago", ""))
        self.assertNotIn("ago)", new["text"])

    def age_last_message(self, room, minutes):
        """Make the server's stamp on the room's newest message older: the
        server's state, not anybody's clock."""
        with self.server._lock:
            rows = [r for r in self.server.tables["messages"]
                    if r.get("channel") == room]
            rows[-1]["created_at"] -= minutes * 60 * 1000
