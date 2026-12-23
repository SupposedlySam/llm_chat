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
"""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor

JOBS_SETTING = "LLM_CHAT_CONFORMANCE_JOBS"


def jobs():
    try:
        return max(1, int(os.environ.get(JOBS_SETTING, "")))
    except ValueError:
        return max(1, min(8, (os.cpu_count() or 2)))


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

        with ThreadPoolExecutor(max_workers=jobs()) as pool:
            outcomes = list(pool.map(one, tests))
        for test, events in zip(tests, outcomes):
            if result.shouldStop:
                break
            result.startTest(test)
            for name, args in events:
                getattr(result, name)(*args)
            result.stopTest(test)
        return result
