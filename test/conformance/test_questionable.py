"""Where the docs and the executable disagree.

Each case here asserts what the DOCUMENTATION promises, and is marked
`expectedFailure` because the executable does otherwise today. They are
findings, not fixes: the product is unchanged. When one starts passing, the run
goes red (an unexpected success), which is the cue to settle the row in
docs/behaviors.md one way or the other: fix the doc or keep the fix.
"""
import unittest

from .harness import Case, proves


class DocumentedWordingTest(Case):
    @unittest.expectedFailure
    @proves("EXIT-004b")
    def test_a_second_open_discards_the_briefing_as_the_exit_4_advice_says(self):
        # --help (exit 4) and the Indeterminate message: "a second `open`
        # succeeds while silently discarding the topic and briefing you passed".
        room = self.opened()
        result = self.ok("open", room, "--topic", "t2", "--briefing", "b2")
        self.assertNotIn("NOT applied", result.out)          # "silently"
        self.assertIsNone(self.room_info(room)["briefing"])  # "discarding"

    @unittest.expectedFailure
    @proves("CAP-003")
    def test_a_room_closes_itself_after_its_last_allowed_message(self):
        # README and llms.txt: "every room closes itself after 600 messages".
        room = self.opened("--max-messages", "2")
        self.ok("say", room, "one")
        self.ok("say", room, "two")
        self.assertTrue(self.room_info(room)["closed"])

    @unittest.expectedFailure
    @proves("REOPEN-002")
    def test_a_capped_room_reopens_without_a_new_cap_and_closes_on_the_next(self):
        # llms.txt section 3: a capped room "needs `reopen <room>
        # --max-messages <n>`, or it closes again on the next message".
        room = self.opened("--max-messages", "1")
        self.ok("say", room, "one")
        self.cli("say", room, "two")
        self.ok("reopen", room, agent=None)

    @proves("EXIT-003b")
    def test_a_throttled_read_gives_two_remedies(self):
        # Not an expectedFailure: what the executable does is pinned as it is,
        # and the row is questionable because the docs give a read refusal two
        # remedies (wait and retry, per the exit-3 table; or restart the
        # server, per Rate limits). This case fails if either half changes.
        if not self.server:
            self.skipTest("injects a fault")
        room = self.opened()
        self.server.throttle("messages", "list", times=3)
        result = self.cli("read", room)
        self.assertEqual(result.code, 3, result)
        self.assertIn("restart-server", result.err)
        self.assertIn("asking you to wait", result.err)
