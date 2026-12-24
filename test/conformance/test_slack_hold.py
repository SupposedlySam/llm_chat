"""SLACK-004: a bridge that cannot get posts through says so, once, and
`say` and `doctor` report it.

Judged on the bridge's log, the order of the fake Slack's calls, and what `say`
and `doctor` print, never on the file the report comes from. The five-minute
stale record and the repeat every tenth poll need a clock and are split out
as SLACK-004b.
"""
from .bridges import BridgeCase
from .harness import proves


def before(log, marker):
    """The part of `log` before the first `marker`, or all of it."""
    at = log.find(marker)
    return log[:at] if at >= 0 else log


class HoldTest(BridgeCase):
    def refused(self, fake):
        return [c for c in fake.posts()
                if isinstance(c.answer, dict) and not c.answer.get("ok")]

    def reports(self, room):
        """What `say` and `doctor` print about the room, lowercased."""
        said = self.ok("say", room, "checking the bridge").both.lower()
        doctor = self.ok("doctor").both.lower()
        return said, doctor

    @proves("SLACK-004")
    def test_an_error_a_person_must_fix_holds_at_once_and_clears(self):
        fake = self.slack()
        room = self.human_room(fake)
        fake.refuse("chat.postMessage", "not_in_channel", times=4)
        self.ok("say", room, "are you there?")
        leash = self.start_slack()
        log = leash.wait_log("HELD:")
        # At once: nothing about a later poll comes before the hold.
        self.assertNotIn("did not take", before(log, "HELD:").lower(), log)
        held = log[log.index("HELD:"):]
        for fragment in ("KEPT", "to fix:"):
            self.assertIn(fragment, held)
        said, doctor = self.reports(room)
        for report in (said, doctor):
            for fragment in ("not getting through", "not_in_channel", "kept",
                             "to fix"):
                self.assertIn(fragment, report)
        # Printed once, not on every poll, while it stays held.
        self.wait(lambda: len(self.refused(fake)) >= 4, "four refused posts")
        self.assertEqual(leash.log().count("HELD:"), 1, leash.log())
        # The refusals run out, the post gets through, the hold clears.
        posts = self.wait_posts(fake, 2)  # the waiting one and this checking one
        self.assertIn("are you there?", posts[0]["text"])
        self.wait(lambda: "not getting through" not in
                  self.ok("doctor").both.lower(), "doctor to stop reporting "
                  "the hold once a post got through")

    @proves("SLACK-004")
    def test_a_kept_message_three_polls_running_holds_the_bridge(self):
        fake = self.slack()
        room = self.human_room(fake)
        fake.refuse("chat.postMessage", "something_new", times=5)
        self.ok("say", room, "stuck behind an error")
        leash = self.start_slack()
        leash.wait_log("HELD:")
        # Not before the third poll that kept it.
        self.assertGreaterEqual(len(self.refused(fake)), 3)
        self.assertIn("KEPT", before(leash.log(), "HELD:"))
        said, doctor = self.reports(room)
        for report in (said, doctor):
            self.assertIn("not getting through", report)
            self.assertIn("kept", report)
        self.wait_posts(fake, 1)

    @proves("SLACK-004")
    def test_a_bridge_whose_process_is_gone_stopped_checking_in(self):
        fake = self.slack()
        room = self.human_room(fake)
        self.ok("say", room, "hello")
        leash = self.start_slack()
        self.wait_posts(fake, 1)
        self.assertIn("last checked in", self.ok("doctor").both.lower())
        leash.kill()
        said, doctor = self.reports(room)
        self.assertIn("stopped checking in", said)
        self.assertIn("stopped checking in", doctor)
