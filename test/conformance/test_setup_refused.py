"""`setup`'s refusals: inside the llm_chat checkout, and with no server it can
start. Split from test_setup.py to keep each file short.

Every run is in the sandbox, as in test_setup.py. `--in-checkout` writes into
a checkout, so those cases make their own copy of the program; the no-server
case names a closed port, so nothing is started and nothing answers.
"""
import os

from .harness import Case, checkout, closed_port, copy_program, proves
from .test_setup import settings, snapshot


class CheckoutTest(Case):
    def own_copy(self):
        """A copy of the program for this case alone: `--in-checkout` writes
        into the checkout, which no other case may see."""
        self.program = copy_program(os.path.join(self.sandbox, "own"))
        return checkout(self.program)

    @proves("SETUP-004")
    def test_setup_in_the_checkout_is_refused_without_the_flag(self):
        root = self.own_copy()
        before = snapshot(root)
        said = self.cli("setup", self.room(), env={"CLAUDE_PROJECT_DIR": root})
        self.assertEqual(said.code, 1, said)
        self.assertIn("--in-checkout", said.err)
        self.assertEqual(snapshot(root), before, "a refused setup wrote here")
        self.assertIsNone(self.joined_file())

    @proves("SETUP-004")
    def test_setup_in_the_checkout_with_the_flag_is_accepted(self):
        root = self.own_copy()
        said = self.cli("setup", self.room(), "--in-checkout",
                        env={"CLAUDE_PROJECT_DIR": root})
        self.assertEqual(said.code, 0, said)
        self.assertTrue(os.path.exists(
            os.path.join(root, ".claude", "settings.local.json")))



class NoServerTest(Case):
    @proves("SETUP-006b")
    def test_setup_that_cannot_start_a_server_refuses_and_writes_nothing(self):
        before = snapshot(self.sandbox)
        said = self.cli("setup", self.room(), timeout=60,
                        server="http://localhost:%d" % closed_port())
        self.assertNotEqual(said.code, 0, said)
        after = snapshot(self.sandbox)
        written = sorted(p for p in after if before.get(p) != after[p])
        self.assertEqual(written, [], "a refused setup wrote these")
        self.assertIsNone(settings(self))
        self.assertIsNone(self.joined_file())
