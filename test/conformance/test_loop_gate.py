"""Messages `say` holds back as loop-shaped, and the ones it never holds."""
import re

from .harness import Case, proves
from .test_meta import BEHAVIORS

SESSION = "b7e0c2d4-1234-4abc-8def-0123456789ab"
HELD = 6


def ack_words():
    """The words of LOOP-001b, read from the promise itself."""
    with open(BEHAVIORS) as f:
        listed = f.read().split("The words of LOOP-001b:", 1)[1]
    return re.search(r"```\n(.*?)```", listed, re.S).group(1).split()


class LoopShapedTest(Case):
    def setUp(self):
        super().setUp()
        self.session = SESSION
        self.room_ = self.opened()
        self.joined(self.room_, "bob")

    def assert_held(self, text, why):
        before = len(self.transcript(self.room_))
        held = self.cli("say", self.room_, text)
        self.assertEqual(held.code, HELD, held)
        self.assertIn("NOT SENT", held.both)
        self.assertIn(why, held.both)
        self.assertEqual(len(self.transcript(self.room_)), before)

    @proves("LOOP-001b")
    def test_every_listed_word_counts_as_an_acknowledgement(self):
        # Four in five is just enough, so one word missing from a group sends it.
        words = ack_words()
        self.assertGreater(len(words), 50)
        for start in range(0, len(words), 8):
            group = (words[start:start + 8] + words)[:8]
            self.assert_held(" ".join(group + ["zebra", "quartz"]),
                             "only acknowledges")

    @proves("LOOP-001b")
    def test_what_says_more_than_received_is_sent(self):
        for text in ("thanks thanks thanks zebra",       # three in four
                     " ".join(["thanks"] * 13),           # over twelve words
                     "is that ok?",                      # a question
                     "." * 11,                           # no words, too long
                     "\u00e9t\u00e9"):                       # a word, not a mark
            self.ok("say", self.room_, text)

    @proves("LOOP-001b")
    def test_twelve_words_or_a_short_mark_alone_are_held(self):
        self.assert_held(" ".join(["thanks"] * 12), "only acknowledges")
        self.assert_held("." * 10, "only acknowledges")

    @proves("LOOP-001b")
    def test_an_emoji_is_no_word_alone_or_beside_one(self):
        for text in ("\U0001F44D", "thanks \U0001F44D",
                     "ok \U0001F44D \U0001F389"):
            self.assert_held(text, "only acknowledges")

    @proves("LOOP-002")
    def test_a_reply_to_a_message_that_closed_its_topic_is_held(self):
        self.ok("say", self.room_, "done: the migration is finished",
                agent="bob")
        self.assert_held("great, that unblocks me", "closed its topic")

    @proves("LOOP-002")
    def test_a_reply_to_an_fyi_is_held(self):
        self.ok("say", self.room_, "FYI: the deploy moved to noon",
                agent="bob")
        self.assert_held("noted, I will plan for it", "closed its topic")

    @proves("LOOP-002")
    def test_a_reply_to_a_note_that_woke_nobody_is_held(self):
        self.ok("say", self.room_, "logging the numbers here", "--to-none",
                agent="bob")
        self.assert_held("good to have them", "closed its topic")

    @proves("LOOP-002")
    def test_a_question_is_never_held_as_a_reply(self):
        self.ok("say", self.room_, "done: the migration is finished",
                agent="bob")
        self.ok("say", self.room_, "did the index rebuild too?")

    @proves("LOOP-002")
    def test_six_alternating_messages_with_no_question_hold_the_next(self):
        speakers = ["acme", "bob"] * 3
        for n, who in enumerate(speakers):
            self.ok("say", self.room_, "step %d is in place" % n, agent=who)
        self.assert_held("step 6 is in place", "back and forth")


class NeverHeldTest(Case):
    """`thanks!` to a room of three is held in a session (LOOP-001); these
    send it at once."""

    def setUp(self):
        super().setUp()
        self.room_ = self.opened()
        self.joined(self.room_, "bob")
        self.joined(self.room_, "carol")

    @proves("LOOP-003")
    def test_a_message_that_wakes_nobody_is_never_held(self):
        self.session = SESSION
        self.ok("say", self.room_, "thanks!", "--to-none")

    @proves("LOOP-003")
    def test_a_terminal_with_no_session_is_never_held(self):
        self.session = None
        self.ok("say", self.room_, "thanks!",
                env={"CLAUDE_CODE_SESSION_ID": ""})

    @proves("LOOP-003")
    def test_a_message_relayed_from_slack_is_never_held(self):
        self.session = SESSION
        self.ok("say", self.room_, "thanks!",
                env={"LLM_CHAT_SENDER": "human"})
