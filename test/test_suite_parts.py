"""The suite in two halves: tests that run in this process, and the ones that
judge the executable from outside. The mutation sweep asks them separately, so
between them they must be the whole suite."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mutate  # noqa: E402
import run  # noqa: E402
import workers  # noqa: E402


def ids(suite):
    return sorted(t.id() for t in run.flatten(suite))


class PartsTest(unittest.TestCase):
    def test_the_two_halves_are_the_whole_suite_and_do_not_overlap(self):
        inside, outside = ids(run.suite(mutate.INSIDE)), \
            ids(run.suite(mutate.OUTSIDE))
        self.assertTrue(outside)
        self.assertTrue(all(i.startswith("conformance.") for i in outside))
        self.assertFalse([i for i in inside if i.startswith("conformance.")])
        self.assertEqual(sorted(inside + outside), ids(run.suite()))

    def test_workers_are_handed_the_same_halves(self):
        units = workers.discover()
        for part in (None, mutate.INSIDE, mutate.OUTSIDE):
            with self.subTest(part=part):
                handed = sorted(i for _, _, unit, _ in run.units_in(units, part)
                                for i in unit)
                self.assertEqual(handed, ids(run.suite(part)))

    def test_a_sweep_asks_run_py_for_one_half(self):
        seen = []

        class Fake:
            TimeoutExpired = mutate.subprocess.TimeoutExpired

            @staticmethod
            def run(argv, **kw):
                seen.append(argv[2:])
                return type("R", (), {"stdout": "Ran 1 test in 0s\n\nOK\n",
                                      "stderr": "", "returncode": 0})()
        real, mutate.subprocess = mutate.subprocess, Fake
        try:
            mutate.run_suite()
            mutate.run_suite(mutate.OUTSIDE)
        finally:
            mutate.subprocess = real
        self.assertEqual(seen, [
            ["--tests-only", "--name-failures"],
            ["--tests-only", "--name-failures", "--part", "outside"]])


if __name__ == "__main__":
    unittest.main()
