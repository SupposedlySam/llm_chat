"""Run conformance cases concurrently, report them in order.

WHY. Every case runs the executable as a child process, and one invocation of
this repo's CLI costs about 0.2 s before it does anything: a 9,000-line script
is compiled on every start, and a script run as `__main__` is never cached.
Run one after another, the slice costs well over the ~30 s it may add to
`test/run.py`, and the mutation sweep pays that on every escalation.

The cases share nothing: each has its own temp home, projects, store and fake
server on its own port. So they run in a thread pool, each into a private
recorder, and the recorded outcomes are replayed into the real result in the
original order, on the calling thread. The runner's output and its verdict are
the same as a serial run's; only the wall time changes.

`LLM_CHAT_CONFORMANCE_JOBS=1` runs them one at a time, for debugging.

A case that runs bridges (its class sets `pool = "bridges"`) spends its time
waiting on a bridge's poll, not on a CPU, so it runs in a pool of its own:
at most LLM_CHAT_CONFORMANCE_BRIDGES (default 8) at once, started first,
beside the CPU-sized pool rather than taking turns in it. The two settings
are the bound on how much runs at once.
"""
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor

JOBS_SETTING = "LLM_CHAT_CONFORMANCE_JOBS"
BRIDGES_SETTING = "LLM_CHAT_CONFORMANCE_BRIDGES"


def jobs():
    try:
        return max(1, int(os.environ.get(JOBS_SETTING, "")))
    except ValueError:
        return max(1, min(8, (os.cpu_count() or 2)))


def bridge_slots():
    try:
        return max(1, int(os.environ.get(BRIDGES_SETTING, "")))
    except ValueError:
        return 8


class _Recorder(unittest.TestResult):
    """Keeps each outcome's raw arguments so they can be replayed later."""

    def __init__(self):
        super().__init__()
        self.events = []

    def addSuccess(self, test):  # noqa: N802
        self.events.append(("addSuccess", (test,)))

    def addFailure(self, test, err):  # noqa: N802
        self.events.append(("addFailure", (test, err)))

    def addError(self, test, err):  # noqa: N802
        self.events.append(("addError", (test, err)))

    def addSkip(self, test, reason):  # noqa: N802
        self.events.append(("addSkip", (test, reason)))

    def addExpectedFailure(self, test, err):  # noqa: N802
        self.events.append(("addExpectedFailure", (test, err)))

    def addUnexpectedSuccess(self, test):  # noqa: N802
        self.events.append(("addUnexpectedSuccess", (test,)))

    def addSubTest(self, test, subtest, err):  # noqa: N802
        self.events.append(("addSubTest", (test, subtest, err)))

    def addDuration(self, test, elapsed):  # noqa: N802
        # without it a case's time was dropped, and a slowest-tests table
        # could not show the cases nearest their 8 s deadlines
        self.events.append(("addDuration", (test, elapsed)))


def _flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten(item)
        else:
            yield item


class ParallelSuite(unittest.TestSuite):
    def run(self, result, debug=False):
        tests = list(_flatten(self))

        def one(test):
            recorder = _Recorder()
            test(recorder)
            return recorder.events

        if jobs() == 1:
            outcomes = [one(test) for test in tests]
        else:
            with ThreadPoolExecutor(max_workers=bridge_slots()) as waiting, \
                    ThreadPoolExecutor(max_workers=jobs()) as working:
                futures = {}
                for test in sorted(tests, key=lambda t: getattr(t, "pool", "") != "bridges"):
                    pool = waiting if getattr(test, "pool", "") == "bridges" else working
                    futures[id(test)] = pool.submit(one, test)
                outcomes = [futures[id(test)].result() for test in tests]
        for test, events in zip(tests, outcomes):
            if result.shouldStop:
                break
            result.startTest(test)
            for name, args in events:
                getattr(result, name)(*args)
            result.stopTest(test)
        report = not_judged(zip(tests, outcomes))
        if report:
            sys.stderr.write(report)
        return result


NOT_JUDGED = "NOT JUDGED ON THIS RUN"


def _ids(test):
    method = getattr(test, getattr(test, "_testMethodName", ""), None)
    return set(getattr(method, "proves", ()))


def not_judged(runs):
    """The rows this run did not judge, for the summary: every ID whose only
    tests were skipped with a NOT JUDGED reason (host.HostCase does that when
    a machine setting would send a case down the wrong path). A skip is not a
    pass, so these rows are not covered by this run. "" when there are none.
    """
    skipped, judged, reasons = set(), set(), {}
    for test, events in runs:
        skips = [args[1] for name, args in events if name == "addSkip"]
        if skips and skips[0].startswith(NOT_JUDGED):
            skipped |= _ids(test)
            reasons.setdefault(skips[0], set()).update(_ids(test))
        elif not skips:
            judged |= _ids(test)
    missing = skipped - judged
    if not missing:
        return ""
    lines = ["\n%s: %d row(s) skipped, so NOT covered by this run:\n"
             % (NOT_JUDGED, len(missing))]
    for reason, ids in sorted(reasons.items()):
        rows = sorted(ids & missing)
        if rows:
            lines.append("  %s\n    because: %s\n" % (", ".join(rows), reason))
    return "".join(lines)
