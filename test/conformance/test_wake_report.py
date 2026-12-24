"""A wake that never produced a turn is reported, once, and not before its
grace is up (WAKE-004b).

The host holds every post for an approval nobody gives, so no turn follows
the wake. LLM_CHAT_REWAKE_GRACE_SEC cuts the 90 s grace to two seconds and
LLM_CHAT_WAKE_RETRY_GAPS turns the retries off, so the miss is judged a few
seconds after the post: grace plus a margin that is documented as at most
20 s. `doctor` says NEVER LANDED once the miss is judged; the next tool call
says it to the session, and the one after it does not say it again.
"""
import time

from .harness import proves
from .host import HostCase, wait_until

GRACE = 2.0
MARGIN_MAX = 20.0
NOTE = "A WAKE WAS REQUESTED FOR THIS SESSION AND NEVER LANDED"


class MissReportTest(HostCase):
    rows_judged = ("WAKE-004b",)

    @proves("WAKE-004b")
    def test_a_wake_with_no_turn_is_reported_once_after_its_grace(self):
        room = self.opened()
        bob = self.host("bob", room, inbox_mode="hold",
                        env={"LLM_CHAT_REWAKE_GRACE_SEC": "%d" % GRACE,
                             "LLM_CHAT_WAKE_RETRY_GAPS": ""})
        bob.armed()
        self.say(room, "anyone there", "--to", "bob")
        self.wake_of(bob)
        posted = bob.inbox.posts[0]["at"]

        # Inside the grace, nothing is reported yet.
        early = bob.cli("doctor").both
        if time.monotonic() < posted + GRACE:
            self.assertNotIn("NEVER LANDED", early)

        reported = wait_until(lambda: "NEVER LANDED" in bob.cli("doctor").both,
                              GRACE + MARGIN_MAX + 5)
        seen = time.monotonic()
        self.assertTrue(reported, bob.record("wake.exit"))
        self.assertGreaterEqual(seen - posted, GRACE,
                                "reported before the grace was up")

        # The session is told at its next tool call, and only once.
        told = " ".join(bob.tool_call().split())
        self.assertIn(NOTE, told)
        self.assertNotIn("NEVER LANDED", bob.tool_call())
        self.assertNotIn("NEVER LANDED", bob.tool_call())
