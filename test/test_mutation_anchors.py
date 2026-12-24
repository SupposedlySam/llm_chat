"""Every mutation still has code to mutate.

A mutation re-introduces a shipped bug by replacing an exact snippet of the
source. When the code around that snippet is rewritten, the snippet is gone,
the mutation applies to nothing, and the nightly sweep reports it as a
survivor ("anchor no longer present — mutation stale") days after the commit
that caused it. Issue #42 was two of those, both from this repo's own
changes (the doorbell name in #53, the inbox wake in #51).

Checked here, at commit time, where the change that broke it is still on
screen. NOT DURING A SWEEP: the sweep works by replacing an anchor, so these
would fail for every mutation and call each one caught.
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mutate  # noqa: E402
import run  # noqa: E402


class MutationAnchorTest(unittest.TestCase):
    def setUp(self):
        if run.sweep_in_progress():
            self.skipTest("a sweep is running, and the anchor that is missing "
                          "is the mutation it is measuring")

    def test_every_mutation_anchor_is_in_its_file(self):
        missing = []
        for mutation in mutate.MUTATIONS:
            name, path, original = mutation[0], mutation[1], mutation[2]
            with open(os.path.join(mutate.ROOT, path)) as f:
                if original not in f.read():
                    missing.append("%s (%s)" % (name, path))
        self.assertEqual(missing, [],
                         "these mutations no longer match their code; update "
                         "the snippet so it re-introduces the same bug")

    def test_every_mutation_anchor_is_in_its_file_ONCE(self):
        """Present is not enough. #60 copied a line a mutation anchored on
        into a second function; the anchor still matched, so the test above
        passed, and the sweep refused it as AMBIGUOUS every night for two
        weeks (#44)."""
        ambiguous = []
        for mutation in mutate.MUTATIONS:
            name, path, original = mutation[0], mutation[1], mutation[2]
            with open(os.path.join(mutate.ROOT, path)) as f:
                count = f.read().count(original)
            if count > 1:
                ambiguous.append("%s (%s, %d matches)" % (name, path, count))
        self.assertEqual(ambiguous, [],
                         "these anchors match more than one place, so the "
                         "sweep refuses them; lengthen the snippet until it "
                         "names one")


class DuringASweepTest(unittest.TestCase):
    """The anchor tests, run against a table whose one anchor is gone."""

    def outcome(self):
        found = unittest.defaultTestLoader.loadTestsFromTestCase(
            MutationAnchorTest)
        with mock.patch.object(mutate, "MUTATIONS", [
                ("planted", "test/mutate.py", "not in" + " that file", "", "")]):
            result = unittest.TestResult()
            found.run(result)
        return len(result.failures), len(result.skipped)

    def test_they_stand_down_while_the_sweep_holds_its_lock(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(mutate, "LOCK", os.path.join(tmp, "lock")):
            self.assertEqual(self.outcome(), (1, 0))
            held = mutate.sole_sweep()
            try:
                self.assertEqual(self.outcome(), (0, 2))
            finally:
                held.close()
            self.assertEqual(self.outcome(), (1, 0))


if __name__ == "__main__":
    unittest.main()
