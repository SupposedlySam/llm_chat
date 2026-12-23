"""Where the docs and the executable disagree.

Each case here asserts what the DOCUMENTATION promises, and is marked
`expectedFailure` because the executable does otherwise today. They are
findings, not fixes: the product is unchanged. When one starts passing, the run
goes red (an unexpected success), which is the cue to settle the row in
docs/behaviors.md one way or the other: fix the doc or keep the fix.
"""
import threading
import unittest

from .harness import Case, proves


def concurrently(case, calls):
    """Run (args, agent) pairs at once; their results, in order."""
    out = [None] * len(calls)
    start = threading.Barrier(len(calls))

    def go(i, args, agent):
        start.wait()
        out[i] = case.cli(*args, agent=agent)
    threads = [threading.Thread(target=go, args=(i, a, g))
               for i, (a, g) in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


class RaceTest(Case):
    # Delays are injected on the wire to open the window deterministically, so
    # these need the fake. Against a real server the window is narrower but the
    # cause (read, then write, with no unique index) is the same.
    needs_faults = True
    HOLD = 2.0

    @unittest.expectedFailure
    @proves("SAY-009")
    def test_seq_is_gap_free_and_unique_when_two_members_speak_at_once(self):
        room = self.opened()
        self.joined(room, "bob")
        self.server.delay("messages", "create", self.HOLD, times=2)
        a, b = concurrently(self, [(("say", room, "from acme"), "acme"),
                                   (("say", room, "from bob"), "bob")])
        self.assertEqual((a.code, b.code), (0, 0), (a, b))
        seqs = sorted(m["seq"] for m in self.transcript(room))
        self.assertEqual(seqs, [1, 2])

    @unittest.expectedFailure
    @proves("NAME-002")
    def test_two_opens_of_one_name_at_once_make_one_room(self):
        room = self.room()
        self.server.delay("channels", "create", self.HOLD, times=2)
        a, b = concurrently(self, [(("open", room), "acme"),
                                   (("open", room), "bob")])
        self.assertEqual((a.code, b.code), (0, 0), (a, b))
        listed = self.ok("channels", "--json", agent=None).json
        self.assertEqual([r["name"] for r in listed].count(room), 1)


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
