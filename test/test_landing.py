"""The ledger's own rules, on paths no command reaches from outside yet.

Every incidental write today either runs in a verb without @writes (read,
identify, sync) or comes after its verb's primary write (say's count), and
every step after say's store is already wrapped in something that cannot
fail. So the conformance suite cannot see these two rules being broken. They
are guards for the next verb, and they are asserted here, on the real
functions.
"""
import io
import os
import sys
import unittest
from contextlib import redirect_stderr

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import load  # noqa: E402

cli = load("llm_chat")


class LedgerTest(unittest.TestCase):
    def test_an_incidental_write_does_not_make_a_failure_partial(self):
        @cli.writes
        def verb():
            with cli.incidental("the cursor"):
                cli.LEDGER.record("update", "memberships")
            raise SystemExit("REFUSED: closed")

        with self.assertRaises(SystemExit) as caught:
            verb()
        self.assertNotIsInstance(caught.exception, cli.Indeterminate)
        self.assertEqual(str(caught.exception), "REFUSED: closed")

    def test_a_primary_write_then_a_failure_is_partial(self):
        @cli.writes
        def verb():
            cli.LEDGER.record("create", "channels", says="the room was made")
            raise SystemExit("REFUSED: throttled")

        with self.assertRaises(cli.Indeterminate) as caught:
            verb()
        self.assertIn("PARTIAL", str(caught.exception))
        self.assertIn("the room was made", str(caught.exception))


class AfterLandingTest(unittest.TestCase):
    def landed(self, failure):
        err = io.StringIO()
        with redirect_stderr(err):
            with cli.after_landing("message #3 is stored in #acme"):
                raise failure
        return err.getvalue()

    def test_a_refusal_after_the_write_is_a_note_not_an_exit(self):
        err = self.landed(cli.Throttled("429 Too Many Requests"))
        self.assertIn("message #3 is stored in #acme", err)
        self.assertIn("do NOT send it again", err)
        self.assertIn("429 Too Many Requests", err)

    def test_a_crash_after_the_write_is_a_note_not_a_traceback(self):
        err = self.landed(KeyError("identity"))
        self.assertIn("do NOT send it again", err)

    def test_an_interrupt_is_still_an_interrupt(self):
        with self.assertRaises(KeyboardInterrupt):
            self.landed(KeyboardInterrupt())


if __name__ == "__main__":
    unittest.main()
