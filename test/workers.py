"""Run the suite across worker processes, and give back one verdict.

    python3 test/run.py                    # workers, as many as the pool allows
    LLM_CHAT_SUITE_JOBS=1 python3 test/run.py   # the old way: one process

WHY. The suite is about 3,000 tests and takes over three minutes on one
process, almost all of it waiting on child processes and sockets. The files
share nothing that a fresh process does not give them, so they are split
across processes, each a `run.py --worker` that goes through the same
`hermetic()` sandbox as a run of the whole suite.

WHAT STAYS THE SAME. Every test runs, under the same tracer, against the same
discovery. Each worker sends back what happened to each test, and the parent
puts it into an ordinary unittest result inside an ordinary TextTestRunner, so
the summary ("Ran N tests", "OK (...)", "FAILED (...)") and the FAILED-IDS /
ERRORED-IDS lines are printed by the same code as before. The coverage map is
the union of every worker's map.

WHAT IS A FAILURE, never a smaller pass:
  - a worker that dies while it runs a file: that file is an ERROR, named;
  - a file that runs past LLM_CHAT_SUITE_UNIT_DEADLINE (300 s, or a
    second per test if that is more): the worker is killed, and the file is
    an ERROR;
  - a worker whose discovery differs from the parent's in any id, including
    one that loads nothing: the worker is killed and the run is an ERROR;
  - a worker that does not send its coverage at the end: an ERROR, because
    the coverage number would be about fewer tests than ran.

NO ORPHANS. Each worker leads its own process group and holds the read end of
a "lifeline" pipe whose only write end is the parent's. When the parent dies,
SIGKILL included, the kernel closes that end, the worker reads EOF and kills
its own group: itself and every child a test started (unless the child made
its own session). Its slot lock goes with it. A worker's pipes and slot are
marked close-on-exec before any test runs, so a program a test starts cannot
hold them open.

ONE POOL PER MACHINE. A run's first worker is free. Each extra worker must
hold a slot: an flock on one of cpu/2 files in POOL, which is
/tmp/llm_chat-suite-slots-<uid>. The path does not read TMPDIR (hermetic
code and tests change it), so every suite run by this user shares the
pool, whatever temp dir its sandbox gives it. If the pool cannot be opened,
for example a sandbox that refuses /tmp, the run takes no extra workers and
says so: slower, the same result. A mutation sweep's shard (LLM_CHAT_SWEEP_SHARD)
runs one process by default, because the sweep is already parallel.

LLM_CHAT_SUITE_SLOWEST=N adds unittest's own "Slowest test durations" table,
the N slowest tests of the whole run, from every worker.
"""
import fcntl
import io
import json
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
import trace
import unittest
import warnings
from collections import deque
from multiprocessing.connection import Connection

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RUN = os.path.join(HERE, "run.py")

JOBS_SETTING = "LLM_CHAT_SUITE_JOBS"
POOL_SETTING = "LLM_CHAT_SUITE_SLOTS"
DEADLINE_SETTING = "LLM_CHAT_SUITE_UNIT_DEADLINE"
DEFAULT_DEADLINE = 300.0
SLOWEST_SETTING = "LLM_CHAT_SUITE_SLOWEST"   # N: list the N slowest tests

# Resolved HERE, at import, before hermetic() or any test can touch the
# environment. It reads no temp-dir variable on purpose: see the module doc.
POOL = os.environ.get(POOL_SETTING) or "/tmp/llm_chat-suite-slots-%d" % os.getuid()
DURATIONS = "durations.json"


# ---------------------------------------------------------------- planning

def discover(start=HERE):
    """The suite as run.py discovers it, one unit per top-level child: a
    test module, or the conformance package. [(index, name, ids, suite)].

    `start` is test/ for every real run; the tests of this module point it at
    a small suite of their own, and the workers are told the same directory."""
    loader = unittest.TestLoader()
    found = loader.discover(start_dir=start, pattern="test_*.py",
                            top_level_dir=start)
    units = []
    for index, child in enumerate(found):
        ids = [t.id() for t in _flatten(child)]
        if ids:
            units.append((index, unit_name(ids), ids, child))
    return units


def unit_name(ids):
    head = ids[0]
    if head.startswith("unittest.loader."):       # a module that did not import
        return head.rsplit(".", 1)[1]
    return head.split(".")[0]


def _flatten(tests):
    for test in tests:
        if isinstance(test, unittest.TestSuite):
            yield from _flatten(test)
        else:
            yield test


def jobs_wanted():
    raw = os.environ.get(JOBS_SETTING, "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    if os.environ.get("LLM_CHAT_SWEEP_SHARD"):
        return 1
    return max(1, min(6, (os.cpu_count() or 2) // 2))


def slowest_wanted():
    """N for unittest's own "Slowest test durations" table, or None (off)."""
    raw = os.environ.get(SLOWEST_SETTING, "").strip()
    try:
        return max(1, int(raw)) if raw else None
    except ValueError:
        return None


def pool_size():
    return max(1, (os.cpu_count() or 2) // 2)


def open_pool():
    """The pool directory, made if absent: None if it cannot be used.

    Refused if it is not a real directory owned by this user, because a lock
    in a directory someone else controls is a lock they can hold forever."""
    try:
        os.mkdir(POOL, 0o700)
    except FileExistsError:
        pass
    except OSError:
        return None
    try:
        info = os.lstat(POOL)
    except OSError:
        return None
    import stat
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        return None
    return POOL


def take_slots(wanted):
    """Up to `wanted` held slot fds, never waiting. Each is an open file with
    an exclusive flock; whoever holds the fd holds the slot."""
    held = []
    if wanted <= 0 or open_pool() is None:
        return held
    for n in range(pool_size()):
        if len(held) == wanted:
            break
        path = os.path.join(POOL, "slot-%d" % n)
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC
                         | os.O_NOFOLLOW, 0o600)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            continue
        held.append(fd)
    return held


def load_durations():
    try:
        with open(os.path.join(POOL, DURATIONS)) as f:
            data = json.load(f)
        return {k: float(v) for k, v in data.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def save_durations(seconds):
    """Ordering hints for the next run. Only the ORDER depends on them."""
    if open_pool() is None:
        return
    merged = load_durations()
    merged.update(seconds)
    path = os.path.join(POOL, DURATIONS)
    temp = "%s.%d" % (path, os.getpid())
    try:
        with open(temp, "w") as f:
            json.dump(merged, f, indent=0, sort_keys=True)
        os.replace(temp, path)
    except OSError:
        try:
            os.unlink(temp)
        except OSError:
            pass


def longest_first(units):
    """Units in the order to hand out: slowest last time first, then by size.
    A unit never timed goes by test count, among units never timed."""
    seen = load_durations()
    return sorted(units, key=lambda u: (-(seen.get(u[1], -1.0)), -len(u[2])))


# ----------------------------------------------------------------- worker

def worker_main(spec):
    """`run.py --worker CMD,RES,LIFE[,SLOT]`, after hermetic()."""
    fds = [int(x) for x in spec.split(",")]
    for fd in fds:
        os.set_inheritable(fd, False)          # no test child can keep these
    cmd_fd, res_fd, life_fd = fds[:3]
    threading.Thread(target=_lifeline, args=(life_fd,), daemon=True).start()
    commands = Connection(cmd_fd, writable=False)
    results = Connection(res_fd, readable=False)
    config = commands.recv()

    import run
    import support
    globals_before = run.shared_callables()
    warnings.simplefilter("error", ResourceWarning)
    if config["coverage"]:
        tracer = trace.Trace(count=1, trace=0,
                             ignoredirs=[sys.prefix, sys.exec_prefix])
        tracer.runfunc(_serve, commands, results, config)
        counts = {}
        keep = config["cover"] + os.sep
        for (name, line), n in tracer.results().counts.items():
            if name.startswith("<"):           # <frozen posixpath>, <string>
                continue
            path = os.path.abspath(name)
            if path.startswith(keep):
                counts[(path, line)] = counts.get((path, line), 0) + n
    else:
        _serve(commands, results, config)
        counts = None
    leaked = run.leaked_callables(globals_before)
    observed = {t: sorted(c) for t, c in support.OBSERVED_COLUMNS.items()}
    results.send(("done", {"counts": counts, "observed": observed,
                           "leaked": leaked}))
    return 0


def _lifeline(fd):
    """Block until the parent's end closes, then take the whole group down."""
    while True:
        try:
            data = os.read(fd, 1)
        except InterruptedError:
            continue
        except OSError:
            data = b""
        if not data:
            break
    os.killpg(os.getpgrp(), signal.SIGKILL)


def _serve(commands, results, config):
    units = {index: (name, ids, suite)
             for index, name, ids, suite in discover(config["start"])}
    results.send(("hello", [(index, name, ids)
                            for index, (name, ids, _) in sorted(units.items())]))
    start = Start()
    while True:
        index = commands.recv()
        if index is None:
            return
        name, ids, suite = units[index]
        start.restore()
        results.send(("unit", index, run_unit(suite, config["verbosity"])))


class Start:
    """The process state every file starts from: os.environ and the cwd.

    Dozens of tests end with os.environ.pop("CLAUDE_PROJECT_DIR") where they
    meant "put back what was there", so after the first of them every later
    file ran without the sandbox hermetic() had set. On workers it is worse:
    which files share a worker changes from run to run, so what a file
    inherits would depend on the schedule. Taken after discovery, as a
    serial run sees it: every import has run before the first test does."""

    def __init__(self):
        self.environ, self.cwd = dict(os.environ), os.getcwd()

    def restore(self):
        if dict(os.environ) != self.environ:
            os.environ.clear()
            os.environ.update(self.environ)
        try:
            moved = os.getcwd() != self.cwd
        except FileNotFoundError:             # a test removed the dir it was in
            moved = True
        if moved:
            os.chdir(self.cwd)


def from_the_start(found):
    """`found` (a discovered suite) with each file starting from Start()."""
    start = Start()
    return unittest.TestSuite(_Restoring(start, [child]) for child in found)


class _Restoring(unittest.TestSuite):
    def __init__(self, start, tests):
        super().__init__(tests)
        self.start = start

    def run(self, result, debug=False):
        # As its own top-level run, the way a worker runs a file: so the
        # file's tearDownClass/tearDownModule run before the next file is
        # restored, not lazily when the next file's first test starts.
        self.start.restore()
        entered = getattr(result, "_testRunEntered", False)
        result._testRunEntered = False
        try:
            return super().run(result, debug)
        finally:
            result._testRunEntered = entered
            # torn down already; left set, the next file's first test would
            # tear this class (and its module) down a second time
            result._previousTestClass = None


def run_unit(suite, verbosity):
    """One unit, run as TextTestRunner.run would run it, minus the summary."""
    stream = io.StringIO()
    result = unittest.TextTestResult(unittest.runner._WritelnDecorator(stream),
                                     True, verbosity)
    started = time.perf_counter()
    with warnings.catch_warnings():
        if not sys.warnoptions:               # what TextTestRunner.run does
            warnings.simplefilter("default")
        result.startTestRun()
        try:
            unittest.TestSuite([suite])(result)
        finally:
            result.stopTestRun()
    return {"secs": time.perf_counter() - started,
            "text": stream.getvalue(),
            "run": result.testsRun,
            "failures": [_entry(t, s) for t, s in result.failures],
            "errors": [_entry(t, s) for t, s in result.errors],
            "skipped": [(_entry(t), r) for t, r in result.skipped],
            "expected": [_entry(t, s) for t, s in result.expectedFailures],
            "unexpected": [_entry(t) for t in result.unexpectedSuccesses],
            "durations": list(result.collectedDurations)}


def _entry(test, text=None):
    short = getattr(test, "shortDescription", None)
    return {"id": test.id(), "str": str(test),
            "short": short() if callable(short) else None, "text": text}


# ----------------------------------------------------------------- parent

class Named:
    """A test as the parent's result needs it: an id and a description."""

    def __init__(self, entry):
        self.entry = entry

    def id(self):
        return self.entry["id"]

    def __str__(self):
        return self.entry["str"]

    def shortDescription(self):  # noqa: N802
        return self.entry["short"]


def run_failure(name, why):
    return Named({"id": name, "str": "%s [%s]" % (name, why), "short": None,
                  "text": why})


class Worker:
    def __init__(self, slot_fd, config):
        cmd_r, cmd_w = os.pipe()
        res_r, res_w = os.pipe()
        life_r, life_w = os.pipe()
        passed = [cmd_r, res_w, life_r] + ([slot_fd] if slot_fd is not None
                                           else [])
        try:
            self.proc = subprocess.Popen(
                [sys.executable, RUN, "--worker", ",".join(map(str, passed))],
                pass_fds=passed, start_new_session=True, cwd=ROOT,
                stdin=subprocess.DEVNULL)
        finally:
            for fd in passed:
                os.close(fd)                  # the worker holds them now
        self.lifeline = life_w
        self.commands = Connection(cmd_w, readable=False)
        self.results = Connection(res_r, writable=False)
        self.ready = False
        self.current = None                   # (unit, started) while busy
        self.final = None
        self.gone = None                      # why it stopped, if it died
        self.commands.send(config)

    def give(self, unit):
        self.current = (unit, time.monotonic())
        self.commands.send(unit[0])

    def stop(self):
        try:
            self.commands.send(None)
        except OSError:
            pass

    def kill(self):
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def close(self):
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.kill()
            self.proc.wait()
        for end in (self.commands, self.results):
            end.close()
        try:
            os.close(self.lifeline)
        except OSError:
            pass


def deadline(tests):
    """Seconds a unit of `tests` tests may run before it is taken for hung:
    a second each and never under the default, unless the setting names one."""
    allowed = max(DEFAULT_DEADLINE, float(tests))
    try:
        return float(os.environ.get(DEADLINE_SETTING, "")) or allowed
    except ValueError:
        return allowed


class Fanout:
    """What the parent's TextTestRunner runs: every unit, on the workers.

    Called as a test is, `fanout(result)`, so the runner around it times the
    whole run and prints the summary in the usual way."""

    def __init__(self, units, jobs, coverage, verbosity, start=HERE,
                 whole=None):
        self.units = units
        # What every worker must discover, whichever part of it runs.
        self.whole = units if whole is None else whole
        self.start = start
        self.jobs = jobs
        self.coverage = coverage
        self.verbosity = verbosity
        self.counts = {} if coverage else None
        self.observed = {}
        self.leaked = set()
        self.complete = False
        self.note = ""
        self.seconds = {}

    def __call__(self, result):
        expected = [(i, n, ids) for i, n, ids, _ in self.whole]
        queue = deque(longest_first(self.units))
        slots = take_slots(min(self.jobs, len(queue)) - 1)
        self.note = ("suite: %d worker process(es) for %d files (%d extra "
                     "slot(s) of %d in %s)\n"
                     % (1 + len(slots), len(queue), len(slots), pool_size(),
                        POOL))
        result.stream.write(self.note)
        result.stream.flush()
        # Coverage is kept for files under the repo; a suite outside it (this
        # module's own tests) keeps its own directory's instead.
        config = {"coverage": self.coverage, "verbosity": self.verbosity,
                  "start": self.start,
                  "cover": ROOT if self.start == HERE else self.start}
        workers = []
        try:
            for slot in [None] + slots:
                workers.append(Worker(slot, config))
            self._drive(workers, queue, expected, result)
        finally:
            for w in workers:
                if w.final is None:
                    w.kill()
                w.close()
        return result

    def _drive(self, workers, queue, expected, result):
        chooser = selectors.DefaultSelector()
        for w in workers:
            chooser.register(w.results, selectors.EVENT_READ, w)
        total, done = len(queue), 0
        alive = set(workers)

        def lost(w, why):
            w.gone = why
            w.kill()
            alive.discard(w)
            chooser.unregister(w.results)
            if w.current:
                unit = w.current[0]
                self._add(result, run_failure(unit[1], why))
                w.current = None
            elif not w.ready:
                self._add(result, run_failure("worker %d" % w.proc.pid, why))

        while alive:
            for key, _ in chooser.select(timeout=1.0):
                w = key.data
                try:
                    message = w.results.recv()
                except (EOFError, OSError):
                    code = w.proc.wait()
                    lost(w, "worker exited (%s) before reporting"
                         % _exit_text(code))
                    continue
                kind = message[0]
                if kind == "hello":
                    if message[1] != expected:
                        lost(w, "worker discovered a different suite: %s"
                             % _discovery_difference(expected, message[1]))
                        continue
                    w.ready = True
                elif kind == "unit":
                    unit, _ = w.current
                    payload = message[2]
                    w.current = None
                    done += 1
                    self.seconds[unit[1]] = payload["secs"]
                    self._merge_unit(result, unit, payload, done, total)
                elif kind == "done":
                    w.final = message[1]
                    alive.discard(w)
                    chooser.unregister(w.results)
                    self._merge_final(w.final)
                    continue
                if w.ready and w.current is None and w in alive:
                    if queue:
                        w.give(queue.popleft())
                    else:
                        w.stop()
            now = time.monotonic()
            for w in list(alive):
                limit = deadline(len(w.current[0][2])) if w.current else 0
                if w.current and now - w.current[1] > limit:
                    lost(w, "ran past the %.0f s unit deadline; killed"
                         % limit)
                elif w.proc.poll() is not None and w.final is None:
                    lost(w, "worker exited (%s) before reporting"
                         % _exit_text(w.proc.returncode))
        for unit in queue:
            self._add(result, run_failure(unit[1], "never run: no worker "
                                                   "was left to run it"))
        missing = [w for w in workers if w.final is None]
        self.complete = not missing and not queue
        if self.complete:
            save_durations(self.seconds)

    def _add(self, result, named):
        result.errors.append((named, named.entry["text"]))
        result.stream.write("ERROR IN THE RUN: %s\n" % named)
        result.stream.flush()

    def _merge_unit(self, result, unit, payload, done, total):
        for e in payload["failures"]:
            result.failures.append((Named(e), e["text"]))
        for e in payload["errors"]:
            result.errors.append((Named(e), e["text"]))
        for e, reason in payload["skipped"]:
            result.skipped.append((Named(e), reason))
        for e in payload["expected"]:
            result.expectedFailures.append((Named(e), e["text"]))
        for e in payload["unexpected"]:
            result.unexpectedSuccesses.append(Named(e))
        result.testsRun += payload["run"]
        result.collectedDurations.extend(payload["durations"])
        bad = len(payload["failures"]) + len(payload["errors"]) + len(
            payload["unexpected"])
        result.stream.write(payload["text"])
        result.stream.write("[%*d/%d] %-28s %4d tests %6.1f s  %s\n"
                            % (len(str(total)), done, total, unit[1],
                               payload["run"], payload["secs"],
                               "ok" if not bad else "NOT OK (%d)" % bad))
        result.stream.flush()

    def _merge_final(self, final):
        if final["counts"] is not None and self.counts is not None:
            for key, n in final["counts"].items():
                self.counts[key] = self.counts.get(key, 0) + n
        for table, columns in final["observed"].items():
            self.observed.setdefault(table, set()).update(columns)
        self.leaked.update(final["leaked"])


def _exit_text(code):
    if code is None:
        return "still running"
    if code < 0:
        try:
            return "killed by %s" % signal.Signals(-code).name
        except ValueError:
            return "killed by signal %d" % -code
    return "status %d" % code


def _discovery_difference(mine, theirs):
    a = {i for _, _, ids in mine for i in ids}
    b = {i for _, _, ids in theirs for i in ids}
    if not b:
        return "it loaded no tests at all"
    parts = []
    if a - b:
        parts.append("%d id(s) missing, e.g. %s" % (len(a - b), min(a - b)))
    if b - a:
        parts.append("%d id(s) extra, e.g. %s" % (len(b - a), min(b - a)))
    return "; ".join(parts) or "the same ids, grouped differently"


def run_suite(units, jobs, coverage, verbosity, start=HERE, stream=None,
              whole=None):
    """(result, fanout): `units` on workers, summarised by TextTestRunner.

    `whole` is everything discovered, when `units` is only a part of it."""
    fanout = Fanout(units, jobs, coverage, verbosity, start, whole)
    runner = unittest.TextTestRunner(stream=stream, verbosity=verbosity,
                                     durations=slowest_wanted())
    result = runner.run(fanout)
    return result, fanout
