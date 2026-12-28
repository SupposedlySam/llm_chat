"""`mutate.py --slice K/N`, and the check that makes a sliced sweep safe (#51).

The nightly outgrew one runner: 374 mutations across the two workers a macOS
runner gets, cancelled at 300 minutes with 315 caught and nothing else wrong.
The fix is N runners each sweeping a slice — and the hazard of that fix is the
one the workflow header has warned about since before it existed: a run that
sweeps a fraction and reports clean. So the slices are only half of this;
`--verify-slices` refusing an incomplete set is the other half, and the half
these tests lean on hardest.
"""
import ast
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mutate  # noqa: E402
import sweep_folder  # noqa: E402


def quietly(fn, *args, **kw):
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        got = fn(*args, **kw)
    return got, buffer.getvalue()


class RequestedSliceTest(unittest.TestCase):
    def test_absent_means_the_WHOLE_table(self):
        self.assertEqual(mutate.requested_slice([]), (0, 1))
        self.assertEqual(mutate.requested_slice(["--other"]), (0, 1))

    def test_both_spellings_are_read(self):
        self.assertEqual(mutate.requested_slice(["--slice", "1/3"]), (1, 3))
        self.assertEqual(mutate.requested_slice(["--slice=2/3"]), (2, 3))
        self.assertEqual(mutate.requested_slice(["--slice", "0/1"]), (0, 1))

    def test_a_BAD_slice_exits_2_and_never_means_everything(self):
        """`my_share` falls back to the whole list on a value it cannot read.
        A slice that did that would turn a three-runner matrix into three full
        sweeps that each time out — the failure this flag exists to end."""
        for argv in (["--slice", "3/3"], ["--slice", "0/0"],
                     ["--slice", "1-3"], ["--slice", "-1/3"],
                     ["--slice", ""], ["--slice"], ["--slice=a/b"],
                     ["--slice", " 1/3"], ["--slice", "1/3", "--slice", "2/3"]):
            with self.subTest(argv=argv):
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    with self.assertRaises(SystemExit) as stop:
                        mutate.requested_slice(argv)
                self.assertEqual(stop.exception.code, 2)
                self.assertIn("--slice", err.getvalue())


class UnknownArgumentTest(unittest.TestCase):
    """With no arguments the file starts the whole sweep, so an argument it
    ignored started one too: `--list` and `--help` both did."""

    def test_main_refuses_it_and_sweeps_NOTHING(self):
        for argv in (["--list"], ["--help"], ["extra"],
                     ["--slice", "0/3", "--quick"], ["--slices=0/3"]):
            with self.subTest(argv=argv):
                with mock.patch.object(mutate, "sweep_in_a_copy") as sweep, \
                        mock.patch.object(sys, "argv", ["mutate.py"] + argv), \
                        mock.patch.dict(os.environ), \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    os.environ.pop(mutate.IN_COPY, None)
                    with self.assertRaises(SystemExit) as stop:
                        mutate.main()
                self.assertEqual(stop.exception.code, 2)
                self.assertIn(argv[-1], err.getvalue())
                sweep.assert_not_called()

    def test_a_sweep_and_a_slice_still_start(self):
        for argv in ([], ["--slice", "1/3"], ["--slice=1/3"]):
            with self.subTest(argv=argv):
                with mock.patch.object(mutate, "sweep_in_a_copy",
                                       return_value=0) as sweep, \
                        mock.patch.object(sys, "argv", ["mutate.py"] + argv), \
                        mock.patch.dict(os.environ):
                    os.environ.pop(mutate.IN_COPY, None)
                    self.assertEqual(mutate.main(), 0)
                sweep.assert_called_once_with()


class SlicesPartitionTheTableTest(unittest.TestCase):
    """Union is the table, and no mutation is in two slices — checked on the
    REAL table and through the real per-worker split beneath it, at worker
    counts both this laptop and the CI runner produce."""

    def test_slices_are_DISJOINT_and_their_UNION_is_the_table(self):
        table = [m[0] for m in mutate.MUTATIONS]
        for total in (1, 2, 3, 5, len(table) + 2):
            parts = [[m[0] for m in mutate.my_slice(mutate.MUTATIONS,
                                                     (k, total))]
                     for k in range(total)]
            swept = [name for part in parts for name in part]
            with self.subTest(total=total):
                self.assertEqual(sorted(swept), sorted(table))
                self.assertEqual(len(swept), len(set(swept)))

    def test_a_slice_is_a_STRICT_part_when_cut(self):
        """The union test alone is satisfied by every slice taking the whole
        table on a one-slice cut; this is the direction that says it cuts."""
        whole = len(mutate.MUTATIONS)
        sizes = [len(mutate.my_slice(mutate.MUTATIONS, (k, 3)))
                 for k in range(3)]
        self.assertTrue(all(size < whole for size in sizes), sizes)
        self.assertLessEqual(max(sizes) - min(sizes), 1, sizes)

    def test_slice_then_shard_still_covers_everything_once(self):
        saved = os.environ.get(mutate.SHARD)
        self.addCleanup(lambda: os.environ.__setitem__(mutate.SHARD, saved)
                        if saved is not None
                        else os.environ.pop(mutate.SHARD, None))
        for workers in (1, 2, 8):
            swept = []
            for k in range(3):
                part = mutate.my_slice(mutate.MUTATIONS, (k, 3))
                for w in range(workers):
                    os.environ[mutate.SHARD] = "%d/%d" % (w, workers)
                    swept.extend(m[0] for m in mutate.my_share(part))
            with self.subTest(workers=workers):
                self.assertEqual(sorted(swept),
                                 sorted(m[0] for m in mutate.MUTATIONS))


class VerifySlicesTest(unittest.TestCase):
    """The completeness check. Every failure here is a run that WOULD have
    read as clean while measuring only part of the table."""

    TABLE = [("m%02d" % i, "f", "a", "b", "why") for i in range(10)]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def log(self, slices, total=3, workers=2, prefix="", extra=()):
        """A log of the given slices, written the way the workers print."""
        path = os.path.join(self.tmp.name, "log%d" % len(os.listdir(
            self.tmp.name)))
        lines = ["Reverting ... (slice ...)", "  ok m00 caught"]
        saved = os.environ.get(mutate.SHARD)
        try:
            for k in slices:
                part = mutate.my_slice(self.TABLE, (k, total))
                for w in range(workers):
                    share = "%d/%d" % (w, workers)
                    os.environ[mutate.SHARD] = share
                    names = [m[0] for m in mutate.my_share(part)]
                    lines.append(prefix + mutate.swept_record(
                        (k, total), share, names))
        finally:
            if saved is None:
                os.environ.pop(mutate.SHARD, None)
            else:
                os.environ[mutate.SHARD] = saved
        lines.extend(extra)
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")
        return path

    def verify(self, *paths):
        return quietly(mutate.verify_slices, list(paths), self.TABLE)

    def test_EVERY_slice_present_is_complete(self):
        code, said = self.verify(self.log([0]), self.log([1]), self.log([2]))
        self.assertEqual(code, 0, said)
        self.assertIn("swept 10 of 10", said)

    def test_a_MISSING_slice_is_refused_and_its_mutations_named(self):
        """The cancelled runner, the lost artifact, the matrix listing two of
        three: the slices that did run are clean, and that is exactly why the
        run must not read as clean."""
        code, said = self.verify(self.log([0]), self.log([2]))
        self.assertEqual(code, 1)
        self.assertIn("SLICES INCOMPLETE", said)
        for name, *_ in mutate.my_slice(self.TABLE, (1, 3)):
            self.assertIn("  - %s" % name, said)

    def test_a_MISSING_shard_within_a_slice_is_refused(self):
        """A worker that was cancelled mid-share never prints its record."""
        path = self.log([0, 1, 2])
        with open(path) as f:
            kept = [line for line in f if '"shard": "1/2", "slice": "2/3"'
                    not in line]
        with open(path, "w") as f:
            f.writelines(kept)
        self.assertEqual(self.verify(path)[0], 1)

    def test_OVERLAPPING_slices_are_refused(self):
        """Slices cut for a different N, or one log passed twice, sweep some
        mutations twice — they were not cut from this table."""
        code, said = self.verify(self.log([0, 1, 2]), self.log([0]))
        self.assertEqual(code, 1)
        self.assertIn("SWEPT MORE THAN THE TABLE HOLDS", said)

    def test_a_name_the_table_does_not_have_is_refused(self):
        stray = mutate.swept_record((0, 1), "", ["not in the table"])
        code, _ = self.verify(self.log([0, 1, 2], extra=[stray]))
        self.assertEqual(code, 1)

    def test_an_UNREADABLE_log_is_reported_not_skipped(self):
        """"Could not look" is not "nothing there"."""
        gone = os.path.join(self.tmp.name, "never-uploaded.log")
        code, said = self.verify(self.log([0, 1, 2]), gone)
        self.assertEqual(code, 1)
        self.assertIn("could not read", said)

    def test_a_CORRUPT_record_is_refused(self):
        code, said = self.verify(self.log(
            [0, 1, 2], extra=[mutate.SWEPT_MARK + "{not json"]))
        self.assertEqual(code, 1)
        self.assertIn("unreadable record", said)

    def test_NO_records_at_all_is_refused(self):
        """A run that refused to sweep — a red suite — prints no record."""
        path = os.path.join(self.tmp.name, "refused.log")
        with open(path, "w") as f:
            f.write("REFUSING TO SWEEP: the suite is already red\n")
        code, said = self.verify(path)
        self.assertEqual(code, 1)
        self.assertIn("slices reporting: NONE", said)

    def test_a_TIMESTAMPED_ci_log_still_parses(self):
        """A job log prefixes every line; the artifact does not."""
        code, said = self.verify(self.log([0, 1, 2],
                                          prefix="2026-12-14T08:06:05Z "))
        self.assertEqual(code, 0, said)

    def test_the_REAL_table_by_default(self):
        names = [m[0] for m in mutate.MUTATIONS]
        path = os.path.join(self.tmp.name, "whole.log")
        with open(path, "w") as f:
            f.write(mutate.swept_record((0, 1), "0/1", names) + "\n")
        self.assertEqual(quietly(mutate.verify_slices, [path])[0], 0)


REAL_ROOT, REAL_TABLE = mutate.ROOT, mutate.MUTATIONS


class SliceReachesTheWorkerTest(unittest.TestCase):
    """The flag has to arrive where the sweeping happens, and the worker has
    to say what it swept — both through main(), the path the nightly runs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.makedirs(os.path.join(self.tmp.name, "test"))
        with open(os.path.join(self.tmp.name, "f.py"), "w") as f:
            f.write("".join("anchor%02d\n" % i for i in range(12)))
        self.table = [("m%02d" % i, "f.py", "anchor%02d\n" % i, "x\n", "why")
                      for i in range(12)]
        patched = {
            "MUTATIONS": self.table, "ROOT": self.tmp.name,
            "sole_sweep": lambda: None,
            # Not the machine's own: a sweep holds that for as long as its
            # outside tests take, and this file, run by the sweep's other
            # worker, waited for it until the run was cut off.
            "OUTSIDE_LOCK": os.path.join(self.tmp.name, "outside.lock"),
            "run_suite": lambda part=None: (True, 0, 0, [], ""),
            "sweep_verdict": lambda *a: ("caught", "measured"),
            "report_unaccounted": lambda: False,
        }
        for name, value in patched.items():
            self.addCleanup(setattr, mutate, name, getattr(mutate, name))
            setattr(mutate, name, value)
        env = {mutate.IN_COPY: "1", mutate.SHARD: "1/2",
               mutate.LIVE_ROOT: self.tmp.name}
        for key, value in env.items():
            saved = os.environ.get(key)
            self.addCleanup(lambda k=key, v=saved: os.environ.__setitem__(k, v)
                            if v is not None else os.environ.pop(k, None))
            os.environ[key] = value
        self.addCleanup(setattr, sys, "argv", sys.argv)

    def test_a_worker_sweeps_its_slice_of_its_share_and_SAYS_SO(self):
        sys.argv = ["mutate.py", "--slice", "2/3"]
        code, said = quietly(mutate.main)
        self.assertEqual(code, 0, said)
        expected = [m[0] for m in self.table[2::3][1::2]]
        self.assertIn("Reverting %d shipped fixes (slice 2/3, shard 1/2 of "
                      "12 total)" % len(expected), said)
        records = [json.loads(line[len(mutate.SWEPT_MARK):])
                   for line in said.splitlines()
                   if line.startswith(mutate.SWEPT_MARK)]
        self.assertEqual(records, [{"names": expected, "shard": "1/2",
                                    "slice": "2/3"}])

    def test_a_sweep_that_goes_red_for_ANYTHING_refuses(self):
        """An edit with no effect turned the suite red, so `caught` would mean
        nothing. It used to be printed beside every mutation."""
        def reds(part, path=os.path.join(self.tmp.name, "f.py")):
            with open(path) as f:
                same = f.read() == clean
            return (same, 0 if same else 1, 0,
                    [] if same else ["t.C.test_notices_any_edit"], None, [])
        with open(os.path.join(self.tmp.name, "f.py")) as f:
            clean = f.read()
        mutate.run_suite = reds
        sys.argv = ["mutate.py", "--slice", "0/3"]
        code, said = quietly(mutate.main)
        self.assertEqual(code, 1)
        self.assertIn("REFUSING TO SWEEP: a NEUTRAL CHANGE", said)
        self.assertIn("    t.C.test_notices_any_edit", said)
        self.assertNotIn("caught\n", said)
        self.assertNotIn(mutate.SWEPT_MARK, said)
        with open(os.path.join(self.tmp.name, "f.py")) as f:
            self.assertEqual(f.read(), clean, "the edit was left in the tree")

    def test_ONE_flaky_test_does_not_cost_the_night(self):
        runs = iter([(True, 0, 0, [], None, []),
                     (False, 0, 1, [], None, ["t.C.test_flaky"])])
        mutate.run_suite = lambda part: next(runs, (True, 0, 0, [], None, []))
        sys.argv = ["mutate.py", "--slice", "0/3"]
        code, said = quietly(mutate.main)
        self.assertEqual(code, 0, said)
        self.assertIn("    t.C.test_flaky", said)

    def test_the_neutral_change_is_REAL_on_the_real_table(self):
        with mock.patch.object(mutate, "ROOT", REAL_ROOT):
            relative, changed = mutate.neutral_change(REAL_TABLE)
        with open(os.path.join(REAL_ROOT, relative)) as f:
            original = f.read()
        self.assertNotEqual(changed, original)
        self.assertEqual(ast.dump(ast.parse(changed)),
                         ast.dump(ast.parse(original)))
        self.assertTrue(any(m[1] == relative and m[2] in original
                            and m[2] not in changed for m in REAL_TABLE),
                        "no anchor is broken, so the control proves nothing "
                        "about a check that reads anchors")

    def test_what_a_mutation_taught_is_saved_BEFORE_the_next_one(self):
        """A night cut off at its limit keeps what it had learned, and a
        worker writes back only its own mutations."""
        with open(os.path.join(self.tmp.name, "test", "killers.json"),
                  "w") as f:
            json.dump({"m00": ["someone else's"]}, f)
        seen = []

        def verdict(base, path, original, find, replace, name, ledger):
            try:
                with open(mutate.killers_path()) as f:
                    seen.append(sorted(json.load(f)))
            except OSError:
                seen.append(None)
            mutate.note_killers(name, ["t.C." + name], ledger)
            return "measured", "1 assertion(s) disagreed"
        mutate.sweep_verdict = verdict
        sys.argv = ["mutate.py", "--slice", "0/3"]
        code, said = quietly(mutate.main)
        self.assertEqual(code, 0, said)
        mine = [m[0] for m in self.table[0::3][1::2]]
        self.assertEqual(seen, [None, mine[:1]])

    def two_halves(self, outside, inside=("survived", "the suite stayed "
                                                      "green")):
        """Every mutation gets `inside` from the in-process tests; `outside`
        answers for the outside ones, told whether a mutation is applied."""
        path = os.path.join(self.tmp.name, "f.py")
        asked = []

        def run_suite(part):
            if part == mutate.INSIDE:
                return (True, 0, 0, [], None, [])
            with open(path) as f:
                applied = "x\n" in f.read()
            asked.append(applied)
            return outside(applied)
        mutate.run_suite = run_suite
        mutate.sweep_verdict = lambda *a: inside
        with open(path) as f:
            clean = f.read()
        sys.argv = ["mutate.py", "--slice", "0/3"]
        code, said = quietly(mutate.main)
        with open(path) as f:
            self.assertEqual(f.read(), clean, "an edit was left in the tree")
        return code, said, asked

    GREEN = (True, 0, 0, [], None, [])

    def test_what_only_the_OUTSIDE_tests_notice_is_caught(self):
        """And remembered, so the next night asks that test and no suite."""
        for inside in (("survived", "green"), ("crashed", "1 ERRORED")):
            with self.subTest(inside=inside[0]):
                code, said, asked = self.two_halves(
                    lambda applied: (False, 1, 0, ["conformance.t.C.test_o"],
                                     None, []) if applied else self.GREEN,
                    inside)
                self.assertEqual(code, 0, said)
                self.assertEqual(said.count("caught from outside"), 2, said)
                self.assertNotIn("SURVIVED", said)
                self.assertNotIn("CRASHED", said)
                # its own control once, then each mutation
                self.assertEqual(asked, [False, True, True])
                with open(mutate.killers_path()) as f:
                    self.assertEqual(json.load(f), {
                        "m03": ["conformance.t.C.test_o"],
                        "m09": ["conformance.t.C.test_o"]})

    def test_what_NEITHER_half_notices_survived(self):
        code, said, _ = self.two_halves(lambda applied: self.GREEN)
        self.assertEqual(code, 1)
        self.assertIn("2 mutation(s) SURVIVED", said)

    def test_the_outside_tests_are_NOT_run_when_nothing_needs_them(self):
        """They are most of the suite's time, and the reason a night did not
        fit."""
        code, said, asked = self.two_halves(
            lambda applied: self.GREEN, ("measured", "1 disagreed"))
        self.assertEqual(code, 0, said)
        self.assertEqual(asked, [])

    def test_outside_tests_ALREADY_RED_judge_nothing_and_are_named(self):
        """Their red says nothing about a mutation, so the first verdict
        stands, and the log says why nobody else was asked."""
        code, said, asked = self.two_halves(
            lambda applied: (False, 1, 0, ["conformance.t.C.test_red"], None,
                             [], ["      |   AssertionError: late"]))
        self.assertEqual(code, 1)
        self.assertIn("2 mutation(s) SURVIVED", said)
        self.assertIn("    conformance.t.C.test_red", said)
        self.assertIn("AssertionError: late", said, "it does not say why")
        self.assertNotIn("caught", said)
        self.assertEqual(asked, [False, False], "asked twice, then given up")

    def test_a_REFUSED_sweep_records_nothing(self):
        """A red baseline measures nothing, so it must not count as swept."""
        mutate.run_suite = lambda part: (False, 1, 0, ["t.C.test_x"], "")
        sys.argv = ["mutate.py", "--slice", "0/3"]
        code, said = quietly(mutate.main)
        self.assertEqual(code, 1)
        self.assertNotIn(mutate.SWEPT_MARK, said)

    def test_a_BAD_slice_is_refused_before_any_copy_is_made(self):
        os.environ.pop(mutate.IN_COPY)
        self.addCleanup(setattr, mutate, "sweep_in_a_copy",
                        mutate.sweep_in_a_copy)
        copied = []
        mutate.sweep_in_a_copy = lambda: copied.append(True) or 0
        sys.argv = ["mutate.py", "--slice", "3/3"]
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as stop:
                mutate.main()
        self.assertEqual(stop.exception.code, 2)
        self.assertEqual(copied, [])

    def test_the_parent_hands_the_slice_to_every_worker(self):
        """`sweep_in_a_copy` passes its own argv tail on. Pinned, because a
        worker that never saw --slice sweeps the whole table and the nightly
        is back to timing out — three times over."""
        os.environ.pop(mutate.IN_COPY)
        spawned = []

        class Fake:
            @staticmethod
            def run(argv, **kw):
                os.makedirs(argv[-1], exist_ok=True)
                return type("Done", (), {"returncode": 0, "stderr": ""})()

            @staticmethod
            def Popen(argv, **kw):
                spawned.append(argv)
                return type("Child", (), {"wait": lambda self: 0,
                                          "poll": lambda self: 0})()

        for name, value in (("subprocess", Fake), ("worker_count", lambda: 2)):
            self.addCleanup(setattr, mutate, name, getattr(mutate, name))
            setattr(mutate, name, value)
        sys.argv = ["mutate.py", "--slice", "1/3"]
        # The shards are started by the folder they run in.
        with mock.patch.object(sweep_folder, "subprocess", Fake):
            quietly(mutate.main)
        self.assertEqual(len(spawned), 2)
        for argv in spawned:
            self.assertEqual(argv[-2:], ["--slice", "1/3"])

    def test_only_slice_ZERO_owns_the_accounting(self):
        seen = []
        mutate.report_unaccounted = lambda: seen.append(True) or False
        os.environ[mutate.SHARD] = "0/2"
        for k in (1, 2, 0):
            sys.argv = ["mutate.py", "--slice", "%d/3" % k]
            quietly(mutate.main)
        self.assertEqual(len(seen), 1,
                         "the whole-table accounting ran in %d slices"
                         % len(seen))

    def test_each_slice_keeps_its_OWN_killer_ledger(self):
        os.environ[mutate.SHARD] = "0/2"
        paths = set()
        for k in range(3):
            sys.argv = ["mutate.py", "--slice", "%d/3" % k]
            paths.add(os.path.basename(mutate.killers_path()))
        self.assertEqual(paths, {"killers.slice0of3.0.json",
                                 "killers.slice1of3.0.json",
                                 "killers.slice2of3.0.json"})
        sys.argv = ["mutate.py"]
        self.assertEqual(os.path.basename(mutate.killers_path()),
                         "killers.0.json")


if __name__ == "__main__":
    unittest.main()
