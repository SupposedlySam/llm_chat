"""The suite's worker processes: what they must never turn into a smaller pass.

Each case writes a small suite of its own into a temp directory and runs it
through test/workers.py with real `run.py --worker` processes, so what is
tested is the real fan-out: real pipes, real process groups, real flocks.
"""
import fcntl
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import mutate  # noqa: E402
import run  # noqa: E402
import workers  # noqa: E402


def gone(pid):
    """Has this process ended? A zombie still answers kill(0), so ask ps."""
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                         capture_output=True, text=True).stdout.strip()
    return out == "" or out.startswith("Z")


def wait_for(predicate, seconds=15.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


class FakeSuite(unittest.TestCase):
    """A temp suite, a temp slot pool, and a runner pointed at both."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, "suite")
        os.mkdir(self.dir)
        self.out = os.path.join(self.tmp.name, "out")
        os.mkdir(self.out)
        self.real_pool = workers.POOL
        workers.POOL = os.path.join(self.tmp.name, "pool")

    def tearDown(self):
        workers.POOL = self.real_pool
        # discovery imports the fake modules here too, and puts their
        # directory on sys.path; neither may outlive the case
        for name, mod in list(sys.modules.items()):
            if (getattr(mod, "__file__", None) or "").startswith(
                    os.path.realpath(self.dir)) or (
                    getattr(mod, "__file__", None) or "").startswith(self.dir):
                del sys.modules[name]
        sys.path[:] = [p for p in sys.path if p != self.dir]
        self.tmp.cleanup()

    def module(self, name, body):
        with open(os.path.join(self.dir, name + ".py"), "w") as f:
            f.write("import os, subprocess, sys, time, unittest\n"
                    "OUT = %r\n" % self.out + textwrap.dedent(body))

    def run_fake(self, jobs=2, coverage=False, verbosity=2, only=None):
        stream = io.StringIO()
        units = workers.discover(self.dir)
        chosen = [u for u in units if only is None or u[1] in only]
        result, fanout = workers.run_suite(chosen, jobs, coverage, verbosity,
                                           start=self.dir, stream=stream,
                                           whole=units)
        return result, fanout, stream.getvalue()


class GreenAndRedTest(FakeSuite):
    def test_a_green_run_reports_every_test_and_unittests_own_summary(self):
        self.module("test_one", """
            class A(unittest.TestCase):
                def test_x(self): pass
                def test_y(self): pass
                @unittest.skip("not here")
                def test_z(self): pass
        """)
        self.module("test_two", """
            class B(unittest.TestCase):
                def test_w(self): pass
        """)
        result, fanout, text = self.run_fake(jobs=2)
        self.assertTrue(result.wasSuccessful(), text)
        self.assertEqual(result.testsRun, 4)
        self.assertTrue(fanout.complete)
        self.assertRegex(text, r"(?m)^Ran 4 tests in ")
        self.assertRegex(text, r"(?m)^OK \(skipped=1\)$")
        self.assertIn("test_x (test_one.A.test_x) ... ok", text)
        # a progress line per file as it finishes, so nothing looks hung
        self.assertRegex(text, r"\] test_one +3 tests .* ok\n")
        self.assertRegex(text, r"\] test_two +1 tests .* ok\n")

    def test_a_part_of_the_suite_runs_on_workers(self):
        """`run.py --part inside`: a worker discovers all of it, and is
        handed only the files asked for."""
        for name in ("test_one", "test_two", "test_three"):
            self.module(name, """
                class A(unittest.TestCase):
                    def test_x(self): pass
            """)
        result, fanout, text = self.run_fake(only=("test_one", "test_two"))
        self.assertTrue(result.wasSuccessful(), text)
        self.assertEqual(result.testsRun, 2)
        self.assertTrue(fanout.complete)
        self.assertNotIn("test_three", text)

    def test_the_slowest_table_holds_tests_from_every_worker(self):
        self.module("test_one", """
            class A(unittest.TestCase):
                def test_slow_a(self): time.sleep(0.3)
        """)
        self.module("test_two", """
            class B(unittest.TestCase):
                def test_slow_b(self): time.sleep(0.3)
                def test_quick(self): pass
        """)
        os.environ[workers.SLOWEST_SETTING] = "2"
        self.addCleanup(os.environ.pop, workers.SLOWEST_SETTING, None)
        result, _, text = self.run_fake(jobs=2)
        self.assertTrue(result.wasSuccessful(), text)
        self.assertEqual(len(result.collectedDurations), 3)
        table = text.split("Slowest test durations", 1)[1].split("Ran ", 1)[0]
        self.assertIn("test_slow_a", table)
        self.assertIn("test_slow_b", table)
        self.assertNotIn("test_quick", table)

    def test_failures_and_errors_keep_their_real_ids_for_the_sweep(self):
        """What mutate.run_suite reads, read from a red fan-out."""
        self.module("test_red", """
            class R(unittest.TestCase):
                def test_fails(self): self.assertEqual(1, 2)
                def test_raises(self): raise RuntimeError("boom")
                def test_fine(self): pass
        """)
        result, _, text = self.run_fake(jobs=2)
        text += "\n".join(run.named_results(result)) + "\n"
        self.assertFalse(result.wasSuccessful())
        self.assertEqual(dict(mutate.VERDICT.findall(text)),
                         {"failures": "1", "errors": "1"})
        self.assertEqual(mutate.failing_ids(text), ["test_red.R.test_fails"])
        self.assertEqual(mutate.failing_ids(text, mutate.ERRORED_IDS),
                         ["test_red.R.test_raises"])
        self.assertIn("AssertionError: 1 != 2", text)
        self.assertIn("RuntimeError: boom", text)

    DIRTY = """
        class %s(unittest.TestCase):
            def test_starts_clean(self):
                # never assertNotIn on os.environ: it prints every token
                for left in ("LEFT_BY_A_FILE", "LEFT_BY_A_CLASS"):
                    self.assertFalse(left in os.environ,
                                     left + ": an earlier file's is still set")
                self.assertEqual(os.environ.get("HOME"), HOME)
                self.assertEqual(os.getcwd(), CWD)
                os.environ["LEFT_BY_A_FILE"] = "yes"
                os.environ.pop("HOME", None)
                os.chdir(OUT)

            @classmethod
            def tearDownClass(cls):
                os.environ["LEFT_BY_A_CLASS"] = "yes"
        HOME, CWD = os.environ.get("HOME"), os.getcwd()
    """

    def test_a_file_never_sees_what_an_earlier_file_left_in_its_worker(self):
        """One worker, two files, each leaving the env and cwd changed.

        Whichever runs second must still start where the first one did, so a
        file's result never depends on which files shared its worker."""
        self.module("test_first", self.DIRTY % "First")
        self.module("test_second", self.DIRTY % "Second")
        result, _, text = self.run_fake(jobs=1)
        self.assertTrue(result.wasSuccessful(), text)
        self.assertEqual(result.testsRun, 2)

    def test_the_one_job_path_starts_each_file_the_same_way(self):
        """LLM_CHAT_SUITE_JOBS=1 runs in this process: the same rule holds,
        tearDownClass included, so the two paths cannot disagree."""
        self.module("test_first", self.DIRTY % "First")
        self.module("test_second", self.DIRTY % "Second")
        environ, cwd = dict(os.environ), os.getcwd()
        self.addCleanup(os.chdir, cwd)
        self.addCleanup(lambda: (os.environ.clear(),
                                 os.environ.update(environ)))
        found = unittest.TestLoader().discover(self.dir, top_level_dir=self.dir)
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream, verbosity=2).run(
            workers.from_the_start(found))
        self.assertTrue(result.wasSuccessful(), stream.getvalue())
        self.assertEqual(result.testsRun, 2)

    def test_coverage_is_the_union_of_every_workers_lines(self):
        self.module("test_a", """
            def only_a(): return 1
            class A(unittest.TestCase):
                def test_a(self): only_a()
        """)
        self.module("test_b", """
            def only_b(): return 2
            class B(unittest.TestCase):
                def test_b(self): only_b()
        """)
        result, fanout, text = self.run_fake(jobs=2, coverage=True)
        self.assertTrue(result.wasSuccessful(), text)
        lines = {(os.path.basename(f), n) for f, n in fanout.counts}
        # line 4 of each file is the body of only_a / only_b (3 header lines)
        self.assertIn(("test_a.py", 4), lines)
        self.assertIn(("test_b.py", 4), lines)


class AWorkersTroubleIsAFailureTest(FakeSuite):
    def test_a_worker_that_dies_fails_its_file_by_name(self):
        self.module("test_dies", """
            class D(unittest.TestCase):
                def test_exit(self): os._exit(3)
        """)
        self.module("test_lives", """
            class L(unittest.TestCase):
                def test_ok(self): pass
        """)
        result, fanout, text = self.run_fake(jobs=2)
        self.assertFalse(result.wasSuccessful())
        self.assertFalse(fanout.complete)
        ids = [t.id() for t, _ in result.errors]
        self.assertEqual(ids, ["test_dies"])
        self.assertIn("worker exited (status 3)", text)
        self.assertRegex(text, r"(?m)^FAILED \(errors=1\)$")

    def test_a_file_past_the_deadline_is_killed_and_failed(self):
        self.module("test_hangs", """
            class H(unittest.TestCase):
                def test_forever(self):
                    child = subprocess.Popen(["sleep", "120"])
                    with open(os.path.join(OUT, "child"), "w") as f:
                        f.write(str(child.pid))
                    time.sleep(120)
        """)
        os.environ[workers.DEADLINE_SETTING] = "2"
        try:
            started = time.monotonic()
            result, fanout, text = self.run_fake(jobs=1)
        finally:
            del os.environ[workers.DEADLINE_SETTING]
        self.assertLess(time.monotonic() - started, 30)
        self.assertFalse(result.wasSuccessful())
        self.assertEqual([t.id() for t, _ in result.errors], ["test_hangs"])
        self.assertIn("ran past the 2 s unit deadline", text)
        with open(os.path.join(self.out, "child")) as f:
            child = int(f.read())
        self.assertTrue(wait_for(lambda: gone(child)),
                        "the hung test's own child outlived the kill")

    def test_a_unit_of_many_tests_is_given_longer_to_run(self):
        """The conformance package is one unit of over 400 tests. It took 266
        of its 300 s on a slow CI machine, then was killed as hung while it
        was still working."""
        self.assertEqual(workers.deadline(12), 300)
        self.assertGreaterEqual(workers.deadline(417), 417)
        os.environ[workers.DEADLINE_SETTING] = "2"
        try:
            self.assertEqual(workers.deadline(417), 2)
        finally:
            del os.environ[workers.DEADLINE_SETTING]

    def test_a_worker_that_loads_nothing_fails_the_run(self):
        """Its discovery differs from the parent's: not a smaller pass."""
        self.module("test_only_here", """
            if os.environ.get("ONLY_IN") == str(os.getpid()):
                class O(unittest.TestCase):
                    def test_o(self): pass
        """)
        os.environ["ONLY_IN"] = str(os.getpid())
        try:
            result, fanout, text = self.run_fake(jobs=1)
        finally:
            del os.environ["ONLY_IN"]
        self.assertFalse(result.wasSuccessful())
        self.assertFalse(fanout.complete)
        self.assertIn("loaded no tests at all", text)
        self.assertIn("never run: no worker was left", text)
        self.assertEqual(result.testsRun, 0)


DRIVER = """
import io, os, sys, unittest
sys.path.insert(0, %(here)r)
import workers
workers.POOL = %(pool)r
units = workers.discover(%(dir)r)
workers.run_suite(units, 2, False, 0, start=%(dir)r, stream=io.StringIO())
"""


class NoOrphansTest(FakeSuite):
    """Lead's condition 1: SIGKILL the parent; nothing of the run survives."""

    def test_a_killed_parent_takes_its_workers_and_their_children_down(self):
        for name in ("test_p", "test_q"):
            self.module(name, """
                class S(unittest.TestCase):
                    def test_sleep(self):
                        child = subprocess.Popen(["sleep", "120"])
                        with open(os.path.join(OUT, "%s"), "w") as f:
                            f.write("%%d %%d" %% (os.getpid(), child.pid))
                        time.sleep(120)
            """ % name)
        driver = subprocess.Popen(
            [sys.executable, "-c", DRIVER % {"here": HERE, "dir": self.dir,
                                             "pool": workers.POOL}],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(wait_for(lambda: len(os.listdir(self.out)) == 2,
                                     30), "the two files never started")
            pids = []
            for name in os.listdir(self.out):
                with open(os.path.join(self.out, name)) as f:
                    pids += [int(p) for p in f.read().split()]
            # the second worker holds a slot right now
            self.assertFalse(self.slot_free())
            driver.send_signal(signal.SIGKILL)
            driver.wait()
            self.assertTrue(wait_for(lambda: all(gone(p) for p in pids)),
                            "survived their parent: %s"
                            % [p for p in pids if not gone(p)])
            self.assertTrue(wait_for(self.slot_free), "the slot stayed held")
        finally:
            if driver.poll() is None:
                driver.kill()
                driver.wait()

    def slot_free(self):
        for name in os.listdir(workers.POOL):
            if not name.startswith("slot-"):
                continue
            fd = os.open(os.path.join(workers.POOL, name), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return False
            finally:
                os.close(fd)
        return True

    def test_a_tests_child_inherits_no_pipe_and_no_slot(self):
        """Even asked to keep every inheritable descriptor (close_fds=False),
        a program a test starts sees none of the worker's."""
        for name in ("test_fd1", "test_fd2"):
            self.module(name, """
                import json
                class F(unittest.TestCase):
                    def test_fds(self):
                        # wait for the other file to start, so the two run on
                        # two workers: one of them is the one with a slot
                        open(os.path.join(OUT, "started-%%s" %% os.getpid()),
                             "w").close()
                        end = time.monotonic() + 20
                        while (time.monotonic() < end and len([
                                n for n in os.listdir(OUT)
                                if n.startswith("started-")]) < 2):
                            time.sleep(0.02)
                        spec = sys.argv[sys.argv.index("--worker") + 1]
                        # fstat each number: it opens nothing, where listing
                        # /dev/fd opens a descriptor that can wear one of them
                        probe = ("import os, sys, json\\n"
                                 "def is_open(fd):\\n"
                                 "    try: os.fstat(fd)\\n"
                                 "    except OSError: return False\\n"
                                 "    return True\\n"
                                 "print(json.dumps([fd for fd in map(int, "
                                 "sys.argv[1].split(',')) if is_open(fd)]))")
                        seen = subprocess.run(
                            [sys.executable, "-c", probe, spec],
                            close_fds=False, capture_output=True, text=True,
                            stdin=subprocess.DEVNULL).stdout
                        import fcntl
                        unmarked = [fd for fd in map(int, spec.split(","))
                                    if not fcntl.fcntl(fd, fcntl.F_GETFD)
                                    & fcntl.FD_CLOEXEC]
                        with open(os.path.join(OUT, "%s"), "w") as f:
                            f.write(spec + "\\n" + json.dumps(unmarked)
                                    + "\\n" + seen)
            """ % name)
        result, _, text = self.run_fake(jobs=2)
        self.assertTrue(result.wasSuccessful(), text)
        slotted = 0
        for name in os.listdir(self.out):
            if name.startswith("started-"):
                continue
            with open(os.path.join(self.out, name)) as f:
                spec, unmarked, seen = f.read().split("\n", 2)
            self.assertEqual(json.loads(unmarked), [],
                             "not close-on-exec in the worker")
            mine = [int(x) for x in spec.split(",")]
            slotted += len(mine) == 4
            leaked = set(mine) & set(json.loads(seen))
            self.assertEqual(leaked, set(), "%s reached a test's child" % spec)
        self.assertEqual(slotted, 1, "one of the two workers holds a slot")


class SlotPoolTest(FakeSuite):
    def test_a_full_pool_means_one_worker_and_says_so(self):
        os.mkdir(workers.POOL, 0o700)
        held = workers.take_slots(workers.pool_size())
        try:
            self.assertEqual(len(held), workers.pool_size())
            self.module("test_one", """
                class A(unittest.TestCase):
                    def test_x(self): pass
            """)
            self.module("test_two", """
                class B(unittest.TestCase):
                    def test_y(self): pass
            """)
            result, _, text = self.run_fake(jobs=4)
        finally:
            for fd in held:
                os.close(fd)
        self.assertTrue(result.wasSuccessful(), text)
        self.assertIn("suite: 1 worker process(es) for 2 files (0 extra", text)

    def test_a_pool_owned_by_nobody_trusted_is_not_used(self):
        """A symlink where the pool should be: no slot is taken through it."""
        target = os.path.join(self.tmp.name, "elsewhere")
        os.mkdir(target)
        os.symlink(target, workers.POOL)
        self.assertIsNone(workers.open_pool())
        self.assertEqual(workers.take_slots(2), [])
        self.assertEqual(os.listdir(target), [])

    def test_the_pool_path_does_not_follow_the_temp_dir(self):
        """Lead's condition 2: every suite on the machine shares one pool,
        whatever TMPDIR a sandbox or a test gives it."""
        code = ("import sys; sys.path.insert(0, %r); import workers; "
                "print(workers.POOL)" % HERE)
        env = {k: v for k, v in os.environ.items()
               if k != workers.POOL_SETTING}
        seen = set()
        for tmpdir in (self.tmp.name, "/var/empty"):
            env["TMPDIR"] = tmpdir
            seen.add(subprocess.run([sys.executable, "-c", code], env=env,
                                    capture_output=True, text=True,
                                    stdin=subprocess.DEVNULL).stdout.strip())
        self.assertEqual(seen, {"/tmp/llm_chat-suite-slots-%d" % os.getuid()})

    def test_a_sweep_shard_runs_one_process_unless_told(self):
        saved = {k: os.environ.pop(k, None)
                 for k in ("LLM_CHAT_SWEEP_SHARD", workers.JOBS_SETTING)}
        try:
            os.environ["LLM_CHAT_SWEEP_SHARD"] = "3"
            self.assertEqual(workers.jobs_wanted(), 1)
            os.environ[workers.JOBS_SETTING] = "4"
            self.assertEqual(workers.jobs_wanted(), 4)
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
