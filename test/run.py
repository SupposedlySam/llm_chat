#!/usr/bin/env python3
"""Run the suite and gate on line coverage. Stdlib only — `python3 test/run.py`.

    python3 test/run.py              # tests + coverage report
    python3 test/run.py --min 85     # fail below the coverage floor
    python3 test/run.py --tests-only # skip coverage (faster inner loop)
    python3 test/run.py --contract   # and check the client against the schema

The files run across worker processes (test/workers.py says how, and what
makes a worker's trouble a failure rather than a smaller pass).
LLM_CHAT_SUITE_JOBS=1 runs everything in this one process, as it always did.
Either way each file starts from the same os.environ and cwd.
LLM_CHAT_SUITE_SLOWEST=N lists the N slowest tests after the run.

Coverage comes from `trace`, which ships with Python, because the runtime this
tests refuses a `pip install` and a suite that needs installing is a suite that
stops being run.

WHAT THIS MEASURES, AND WHAT IT DOES NOT. It counts lines executed. A line
executed by a test that asserts nothing counts here exactly the same as one
defended by a test that fails when the behaviour breaks — so 100% is evidence
that nothing is UNVISITED, never evidence that anything is CORRECT. It is the
measure, not the goal. Treat a coverage number as a list of places nobody has
looked, and read the tests for whether they would fail.

Warnings are errors: a suite that prints warnings trains you to ignore its
output, and the first real one then goes unread.
"""
import argparse
import ast
import fcntl
import glob
import hashlib
import inspect
import itertools
import json
import os
import sys
import tempfile
import trace
import unittest
import warnings

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BIN = os.path.join(ROOT, "bin")

# DISCOVERED, not listed. This was a hardcoded tuple of three names, and the
# moment a fourth script arrived it reported a confident 100% over a set that
# had quietly stopped containing it — while the mutation sweep, whose identical
# defect had already been fixed, saw the new file immediately. Two sibling
# tools, one fixed, one not, disagreeing about the same repo.
#
# Imported rather than reimplemented: two copies of a discovery rule drift, and
# a completeness check that has drifted reports completeness about the wrong
# set. That is the whole family of failures this file exists to talk about.
import mutate
from mutate import (discover_sources, FAILED_IDS, ERRORED_IDS,  # noqa: E402
                    OUTSIDE, PARTS)
import workers  # noqa: E402


def sweep_in_progress():
    """Is a mutation sweep running right now?

    Asked of the sweep's OWN lock rather than an environment variable a child
    could inherit by accident or a caller could set to silence the check. If
    the lock is free, nothing is sweeping and a mutation in the tree is
    genuinely stranded.

    Fails CLOSED: if the lock cannot be examined at all, this says no sweep,
    which leaves the stranded check running. A guard that switches itself off
    when it cannot tell is not a guard.
    """
    try:
        handle = open(mutate.LOCK, "a")
    except OSError:
        return False
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True            # somebody holds it: a sweep is mid-measurement
    finally:
        handle.close()         # releases the lock we just took, if we got it
    return False


def stranded_mutations():
    """Mutations left applied in the working tree by a sweep that was killed.

    mutate.py restores in a `finally`, which SIGKILL does not run. So a sweep
    killed with -9 leaves the repo holding a deliberately broken program — and
    other agents invoke bin/llm_chat and bin/llm-chat-wake by ABSOLUTE PATH
    into this tree, so they run it too, for as long as nobody notices.

    Nobody noticed. Four mutations sat stranded across two files: the
    supersession check removed from the waker, and `chan_count_placeholder is
    not defined` in the CLI — which is the exact NameError a neighbouring agent
    reported hours earlier and which retired its waker permanently. The damage
    was attributed to a transient sweep window; it was not transient, it was
    left behind.

    Checked here because this runs on every verify and every commit, so the
    window between stranding and screaming is one check rather than hours.
    """
    # A SWEEP IN PROGRESS IS NOT A STRANDING, and failing to say so made this
    # guard silently destroy the one it sits beside.
    #
    # The sweep writes a mutation and then runs this suite to see whether
    # anything notices. This check saw the mutation, refused to run at all,
    # and returned 1 — which the sweep read as "the suite went red, so the
    # behaviour is defended". Every mutation came back `caught` because the
    # tests never executed. 130 of 133 in the run that found this.
    #
    # Two guards, each right alone, and the newer one silently emptied the
    # older. Asking whether a sweep holds its lock is the difference between
    # "this tree is broken" and "this tree is mid-measurement".
    if sweep_in_progress():
        return []
    stranded = []
    for name, relative, find, replace, _ in mutate.MUTATIONS:
        path = os.path.join(ROOT, relative)
        try:
            with open(path) as f:
                source = f.read()
        except OSError:
            continue
        if find not in source and replace in source:
            stranded.append((name, relative))
    return stranded


def measured():
    """Repo-relative paths, shared with the mutation sweep.

    This returned BASENAMES and joined them onto bin/, which was invisible while
    every measured file happened to live there. The moment discovery reached
    triggers/ it went looking for bin/learnings-broadcast and crashed — the
    lucky failure. A quieter version of the same assumption would have measured
    the wrong file and reported a number.
    """
    return discover_sources()

def executable_lines(path):
    """Statement lines the tracer could plausibly report, via the parser.

    Heuristics get this wrong in the direction that LIES: the first version
    counted every line of a module docstring as executable, which inflated the
    denominator and understated coverage. `ast` knows what a statement is.

    Excluded on purpose, and only these: the `if __name__ == "__main__"` guard
    and its body, which exist to be run as a script and cannot be reached by
    importing the module. An exclusion is a stated decision; anything else
    uncovered is reported as a gap to explain.
    """
    with open(path) as f:
        source = f.read()
    tree = ast.parse(source)

    guarded = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            test = node.test
            if (isinstance(test, ast.Compare)
                    and isinstance(test.left, ast.Name)
                    and test.left.id == "__name__"):
                guarded.add(node.lineno)
                for child in ast.walk(node):
                    if isinstance(child, ast.stmt):
                        guarded.add(child.lineno)

    lines = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.stmt):
            continue
        # a bare string expression is a docstring, not work
        if (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            continue
        if node.lineno in guarded:
            continue
        lines.add(node.lineno)
    return lines


# The GITIGNORED state directories the suite must never modify. A test that
# writes here has escaped its temp directory: one did, setting
# CLAUDE_PROJECT_DIR to the real checkout and leaving a junk room in
# .llm_chat/joined.json that the live hooks would then have polled on every
# tool call. Nothing in the run failed; it was found by accident.
#
# THIS LIST USED TO BE THE WHOLE GUARD, and that was the defect acme named in
# #learnings: "a guard that names directories reports all-clear about a set
# that stopped containing everything." It watched two directories, so a test
# escaping into bin/, triggers/, lib/ or the repo root was invisible — and
# bin/ is where the mutation sweep edits files in place, which has already
# stranded four of them here for hours.
#
# Everything git can enumerate is now asked of git instead (see
# guarded_paths), so a directory added next week is covered the day it is
# created rather than the day somebody remembers this tuple. What stays named
# here is only what git is TOLD to ignore, which is a genuinely closed set:
# state our own hooks write.
#
# acme's literal form was `git ls-files --cached --others`, without
# --exclude-standard. Measured here that is 189 files including an 815MB
# SQLite database, so the principle is adopted and the command is not.
GUARDED_IGNORED = (".llm_chat", ".claude")

# Shared callables a test might swap and forget to restore. Reaching into a
# module the code under test imported — `mod.subprocess.run = stub` — patches
# the REAL module for every test that follows, and nothing puts it back. That
# happened here: the shell tests then "ran" install.sh, received a canned exit
# 0, and asserted against files nothing had written. Nineteen failures with one
# cause, and none of them pointed at it.
#
# urllib.request.urlopen joined the list when test_slack_out left a stub that
# answers 429 behind for every test after it. In one process, in alphabetical
# order, the one file that would notice ran first, so it went unseen; split
# across processes, test_bridge ran after it and eight of its tests failed.
def shared_callables():
    import subprocess
    import urllib.request
    return {"subprocess.run": subprocess.run, "os.kill": os.kill,
            "os.makedirs": os.makedirs,
            "urllib.request.urlopen": urllib.request.urlopen}


def leaked_callables(before):
    """Names of what a test patched for every test after it in this process.

    The programs load a fresh copy per test, but the modules they import from
    bin/ are one copy per process. Those need no snapshot, and may not be
    loaded yet when one would be taken: a function that is no longer the one
    its own file defines was replaced."""
    after = shared_callables()
    leaked = [name for name in before if before[name] is not after[name]]
    for path in sorted(glob.glob(os.path.join(BIN, "*.py"))):
        module = sys.modules.get(os.path.basename(path)[:-3])
        if module is None:
            continue
        with open(path) as f:
            defined = [node.name for node in ast.parse(f.read()).body
                       if isinstance(node, ast.FunctionDef)]
        for name in defined:
            code = getattr(inspect.unwrap(getattr(module, name)),
                           "__code__", None)
            if code is None or not os.path.samefile(code.co_filename, path):
                leaked.append("%s.%s" % (module.__name__, name))
    return sorted(leaked)


def report_global_leaks(before, in_workers=()):
    """`in_workers` names what a worker process found patched at its end:
    the same check, made where the tests ran."""
    leaked = leaked_callables(before)
    leaked += [name for name in in_workers if name not in leaked]
    if not leaked:
        return False
    print("\nTHE SUITE LEFT SHARED CALLABLES PATCHED: %s" % ", ".join(leaked),
          file=sys.stderr)
    print("  A test patched a module the code under test imported, so every"
          "\n  test after it ran against the stub. Patch the attribute on the"
          "\n  module under test instead, or restore it.", file=sys.stderr)
    return True


# Written by the LIVE hooks on every tool call in this repo, asynchronously
# with respect to the suite — `llm-chat-deliver` stamps post-tool-use, the
# waker stamps its own. Their contents are evidence about the SESSION, not
# about the suite, and this check cannot tell the two apart: a marker that
# appears mid-run means an agent ran a tool, which is the normal state of
# working here.
#
# Including them made the gate fail intermittently on its own author. It cost
# a refused `lamp publish` whose reason was then discarded by a pager, and the
# failure was written up as unreproducible — it was not, it was this, and it
# only reproduces while something is actively using the repo.
#
# THE LIST WAS SHORTER THAN ITS OWN REASONING. It named only `probe`, while the
# paragraph above says "the waker stamps its own" — and the waker's stamps are
# `wake.pid` and `wake.exit`, written every time it starts or is superseded.
# So the same defect the comment describes came back through the two files the
# comment mentions and the list omitted, and it cost a second refused
# `lamp publish`: 891 tests OK, 100% coverage, exit 1, because a waker
# restarted during a 20-second run.
#
# It reproduces only while an agent is working in this repo, which is exactly
# when a release is being cut, and never while nothing is running — which is
# how it survived a green gate minutes earlier.
#
# AND IT WENT SHORT AGAIN, which is why the last entry is now a PREFIX. Adding
# `wake.alive` to the waker put a third stamp beside the two named here, and
# naming files one at a time means the list is complete on the day it is
# written and silently incomplete afterwards — the exact criticism this
# module's own `guarded_paths` makes of hand-written lists, two functions
# down. `wake.` covers pid, exit, alive, rewake and landed, and covers the
# next one nobody has thought of yet. A rule about shape outlives a list of
# names.
#
# `.llm_chat/sessions/` is deliberately NOT excluded, though live hooks write
# there too. A test escaping into session state is a thing that has actually
# happened here — the bridge's question-tracking wrote into the real repo
# mid-suite — and the guard caught it. Losing that to silence a rarer race
# would be trading a real catch for a quiet gate.
#
# THIRD TIME. `slack-replies.json` failed a release while a live bridge polled
# during the run, and the maintenance queue the waker now writes on its
# heartbeat would have been the fourth. Enumerating by hand has now been wrong
# once per file added, so the LIST is still here but a test derives the
# expected set from the live processes' own path constants — see
# test_gate.py's test_every_LIVE_WRITTEN_path_is_excluded. Adding a state file
# to a background process without adding it here now fails a test that names
# it, instead of failing a release that does not.
UNGUARDED = (os.path.join(".llm_chat", "probe"),
             os.path.join(".llm_chat", "wake."),
             os.path.join(".llm_chat", "slack-"),
             os.path.join(".llm_chat", "maintenance."),
             # The hub bridge's cursor and per-identity projects, rewritten
             # every few seconds while it runs from this checkout. `bridge.json`
             # (its config) does not match the prefix and stays guarded.
             os.path.join(".llm_chat", "bridge-"),
             # The delivery watermark, for the same reason as `wake.` above:
             # the LIVE hooks write it, on essentially every tool call, and
             # this suite takes a minute to run. Any message arriving in that
             # minute changes it, and the check then reports the repo damaged
             # and names a cause — "a test escaped its temp directory" — that
             # is confidently wrong. Observed: a gate run in the background
             # while its own author sent two chat messages.
             #
             # No test writes this path (they all build their own temp
             # `.llm_chat/`), so nothing is being excused here — what is being
             # removed is a file that CANNOT be stable while an agent is
             # working in this checkout, which is the only condition under
             # which anybody runs it.
             os.path.join(".llm_chat", "delivered.json"))

# THE WAKER'S STAMPS MOVED INTO THE SESSION (#48), and the `wake.` prefix
# above stopped covering them: the first gate run after the move reported the
# repo damaged by `.llm_chat/sessions/<this session>/wake.alive` — the live
# listener's heartbeat, not a test. Excluded by NAME INSIDE a session
# directory, never by the directory: `sessions/` stays guarded for the reason
# given above, so a test that escaped into `joined.json` is still caught.
#
# AND WHAT THE DELIVERY HOOK WRITES THERE, on any tool call this session makes
# while the suite runs: 3,190 tests passed and the gate said FAILED, because
# the agent waiting for it had run a tool (2026-12-24).
UNGUARDED_IN_SESSION = ("wake.", "tool.ran", "handover.lock", "handed.json",
                        "unpeeked.json", "read.lock")


def unguarded(relative):
    """Is this repo-relative path one the live processes rewrite?"""
    if any(relative.startswith(skip) for skip in UNGUARDED):
        return True
    parts = relative.split(os.sep)
    return (len(parts) == 4 and parts[:2] == [".llm_chat", "sessions"]
            and any(parts[3].startswith(p) for p in UNGUARDED_IN_SESSION))


def guarded_paths():
    """Every file the suite must leave alone: git's answer, plus the ignored
    state directories git deliberately will not mention.

    Asking git is the half that cannot go stale. A hand-written directory list
    is complete on the day it is written and silently incomplete afterwards,
    which is how bin/ and triggers/ went unwatched while the mutation sweep
    was editing them in place.

    A git failure falls back to the named directories rather than raising:
    this guard runs inside every suite run, including in throwaway trees that
    are not repositories, and a check that cannot start is worse than one
    watching less. It is narrower, not silent — the fallback still catches the
    escape that motivated the guard.
    """
    seen = set()
    try:
        for relative in mutate.tracked_files():
            seen.add(os.path.join(ROOT, relative))
    except Exception:
        pass                      # not a checkout; the named dirs still apply
    for relative in GUARDED_IGNORED:
        base = os.path.join(ROOT, relative)
        for dirpath, _, filenames in os.walk(base):
            for name in filenames:
                seen.add(os.path.join(dirpath, name))
    return seen


def fingerprint_repo():
    state = {}
    for path in guarded_paths():
        # Matched per FILE, not per directory. The exclusion used to be
        # applied to `dirpath`, which worked only because the one entry was a
        # directory (`.llm_chat/probe/`). Adding a plain file to the list
        # would then have changed nothing at all — the tuple would name it,
        # the walk would still hash it, and the fix would look applied while
        # the gate kept failing.
        if unguarded(os.path.relpath(path, ROOT)):
            continue
        try:
            with open(path, "rb") as f:
                state[path] = hashlib.sha256(f.read()).hexdigest()
        except OSError:
            continue              # absent is not evidence; only a CHANGE is
    return state


def report_repo_damage(before, after):
    changed = sorted(set(before) ^ set(after))
    changed += sorted(k for k in set(before) & set(after) if before[k] != after[k])
    if not changed:
        return False
    print("\nTHE SUITE MODIFIED THE REPO IT TESTS:", file=sys.stderr)
    for path in changed:
        print("  %s" % os.path.relpath(path, ROOT), file=sys.stderr)
    # WHAT WAS OBSERVED, THEN THE TWO THINGS THAT CAUSE IT — because this used
    # to assert the first one as fact. "A test escaped its temp directory. Fix
    # the test, not this check." is a diagnosis, and the check has not made it:
    # all it knows is that a hash moved while the suite was running. It was
    # wrong the first time anybody ran the gate in the background and kept
    # working, which is the ordinary way to run something that takes minutes.
    #
    # An instruction to go and fix a test that is not broken costs more than
    # the false alarm: the reader either finds nothing and learns to distrust
    # the check, or "fixes" a test that was correct.
    print("  Either a test escaped its temp directory, or something outside "
          "the suite\n  wrote here while it ran — a live hook, another agent, "
          "or you, editing.\n  The check knows a hash moved; it does not know "
          "which. Re-run it alone\n  before changing a test.",
          file=sys.stderr)
    return True


def in_part(ids, part):
    """Do these tests, one file's or the conformance package's, belong to
    `part` of the suite? None is all of it."""
    outside = workers.unit_name(ids) == "conformance"
    return part is None or outside == (part == OUTSIDE)


def units_in(units, part):
    return [unit for unit in units if in_part(unit[2], part)]


def suite(part=None):
    loader = unittest.TestLoader()
    found = loader.discover(start_dir=HERE, pattern="test_*.py",
                            top_level_dir=HERE)
    # The conformance suite (test/conformance/) judges the executable from
    # outside. It is found by the same discovery, through its load_tests, so a
    # rename or a broken __init__ would drop it without a word. Say so instead.
    require_conformance(t.id() for t in flatten(found))
    named = ((child, [t.id() for t in flatten(child)]) for child in found)
    return unittest.TestSuite(child for child, ids in named
                              if ids and in_part(ids, part))


def require_conformance(ids):
    if not any("conformance" in i.split(".") for i in ids):
        raise SystemExit("test/run.py: discovery found no conformance tests "
                         "under test/conformance/")


class Outcome:
    """One run of the suite: its result, and what the run recorded."""

    def __init__(self, result, counts, observed, leaked=(), complete=True):
        self.result = result
        self.counts = counts          # trace counts, or None without coverage
        self.observed = observed      # {table: {column}} sent on the wire
        self.leaked = list(leaked)    # shared callables a WORKER left patched
        self.complete = complete      # every worker reported its coverage


def execute(coverage, verbosity, part=None):
    """Run the suite, or one half of it, once: on workers, or in this process for one job.

    THE ONE-JOB PATH IS THE OLD RUNNER, in this process, not a worker pool
    of size one: it is what a mutation sweep's shard runs, and what anyone
    reaches for with LLM_CHAT_SUITE_JOBS=1 to rule the workers out. Its one
    change is the workers' own: each file starts from the same environ and
    cwd (workers.Start), so both paths run each file from the same state."""
    import support
    warnings.simplefilter("error", ResourceWarning)
    jobs = workers.jobs_wanted()
    if jobs <= 1:
        support.OBSERVED_COLUMNS.clear()
        result = {}

        def go():
            runner = unittest.TextTestRunner(
                verbosity=verbosity, durations=workers.slowest_wanted())
            # each file from the same environ and cwd, as on a worker
            result["value"] = runner.run(
                workers.from_the_start(suite(part)))

        counts = None
        if coverage:
            tracer = trace.Trace(count=1, trace=0,
                                 ignoredirs=[sys.prefix, sys.exec_prefix])
            tracer.runfunc(go)
            counts = tracer.results().counts
        else:
            go()
        return Outcome(result["value"], counts,
                       {t: set(c) for t, c in support.OBSERVED_COLUMNS.items()})
    units = workers.discover()
    require_conformance(i for _, _, ids, _ in units for i in ids)
    result, fanout = workers.run_suite(units_in(units, part), jobs, coverage,
                                       verbosity, whole=units)
    return Outcome(result, fanout.counts, fanout.observed, sorted(fanout.leaked),
                   fanout.complete)


def flatten(tests):
    for test in tests:
        if isinstance(test, unittest.TestSuite):
            yield from flatten(test)
        else:
            yield test


def run_tests(name_failures=False, part=None):
    """Run the suite. Optionally print WHICH tests failed, machine-readably.

    `name_failures` exists for the mutation sweep. Reverting a fix and running
    1737 tests to learn whether ONE assertion fires is most of why gating a
    change took twenty minutes — but the sweep can only ask a smaller question
    if it knows which tests answered it last time. This is where that list
    comes from: it is recorded from a real kill, never guessed.

    Ids only, on one line, so the caller parses a list rather than a report.
    """
    outcome = execute(coverage=False, verbosity=2, part=part)
    if name_failures:
        for line in named_results(outcome.result):
            print(line)
    return outcome


def ask(ids):
    """Do any of these tests fail? Stops at the first one that does.

    For the sweep's killer ledger. One process, and each file from the same
    environ and cwd as in a run of the whole suite.
    """
    found = unittest.defaultTestLoader.loadTestsFromNames(ids)
    by_file = itertools.groupby(flatten(found), lambda t: type(t).__module__)
    units = [unittest.TestSuite(tests) for _, tests in by_file]
    return unittest.TextTestRunner(failfast=True).run(
        workers.from_the_start(units))


def named_results(result):
    """The two machine-readable lines `--name-failures` prints: which tests
    FAILED, and, on a line of its own, which ERRORED.

    FAILED-IDS IS FAILURES ONLY, not errors. A test that ERRORED did not
    measure the behaviour — that is this project's whole crash-versus-kill
    distinction — so an errored test is not a killer and must not be recorded
    as one. The killer ledger reads that line and nothing else.

    ERRORED-IDS IS FOR THE REFUSAL, issue #53. The nightly refused twice with
    "the suite is already red (0 failed, 1 errored)" and "It did not report
    WHICH tests", because the only line naming anybody was the one that
    leaves errors out on purpose: right for the ledger, blind for the one
    reader that needed the name. A separate marker keeps both true. The
    ledger still cannot see an errored test, and the refusal can.
    """
    return [FAILED_IDS + json.dumps(sorted(test.id() for test, _
                                           in result.failures)),
            ERRORED_IDS + json.dumps(sorted(test.id() for test, _
                                            in result.errors))]


def body_spans(relative):
    """{"file:func": (first executable line, last line)} for every def in a file.

    NOT (lineno, end_lineno). A function's `def` line runs at IMPORT, so a
    span starting there reports every function in an imported module as
    executed — including ones nothing ever calls. That is the check answering
    a different question than the one asked, which is the defect this whole
    function exists to find, and I wrote it that way first.

    The docstring is skipped too: it is a constant folded into __doc__ at
    compile time, not a statement the tracer sees on a call.
    """
    path = os.path.join(ROOT, relative)
    try:
        with open(path) as f:
            tree = ast.parse(f.read())
    except (OSError, SyntaxError, ValueError, UnicodeDecodeError):
        return {}
    import mutate                         # one key scheme, shared (#sweep-gaps)
    spans = {}
    for name, node in mutate.qualified_defs(tree):
        body = node.body
        if (body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            body = body[1:]
        if not body:
            continue                      # nothing but a docstring to run
        spans["%s:%s" % (relative, name)] = (body[0].lineno,
                                             node.end_lineno)
    return spans


def inert_exclusions(counts):
    """Excluded functions the suite NEVER EXECUTES, which is not an exclusion.

    THE FAILURE THIS ENCODES. `test/mutate.py:sweep_in_a_copy` sat in
    NOT_SWEPT with the reason "asserted directly by stubbing it and checking
    main() calls it before touching a source file". Both halves true, and
    together a claim about the CALL SITE — the only test that touched it
    replaced it with a lambda. The body had never run under a test, and it
    contains `max(child.wait() for child in running)`, which reduces eight
    shards to the number `verify` reads. `return 0` there would have made
    every sweep this project ever ran report success.

    A mutation cannot find this: aimed at that function it is applied inside
    the copy, whose main() never calls it, so the mutant cannot run itself.
    The verdict would be SURVIVED, which reads as "undefended" and is a
    different and much smaller claim than "never executes".

    WHY AN EXCLUSION IS THE RIGHT PLACE TO LOOK. For everything under the
    coverage floor, this can never fire — 100% line coverage already proves
    execution. The floor is built from `discover_sources`, which excludes
    test/ ("test/ measures; it is not the thing measured"), so the gate's own
    files have no floor. NOT_SWEPT is the only list that names functions in
    them, and it is exactly where a gap gets to wear the words of a decision.

    WHAT THIS MISSES, stated rather than implied: a function in test/ that
    nothing sweeps AND nothing excludes is invisible to this, because nothing
    names it. `report_unaccounted` catches that for the floored files and has
    no jurisdiction here. Closing it would mean giving test/ a floor of its
    own, which is a bigger decision than this one and has not been made.
    """
    import mutate
    inert = []
    for key, why in sorted(mutate.NOT_SWEPT.items()):
        relative = key.rsplit(":", 1)[0]
        span = body_spans(relative).get(key)
        if span is None:
            continue          # not a function — a file-level or module entry
        path = os.path.join(ROOT, relative)
        start, end = span
        ran = any(os.path.abspath(f) == path and start <= n <= end
                  for (f, n) in counts)
        if not ran:
            inert.append((key, why))
    return inert


def report_inert_exclusions(counts):
    if not (inert := inert_exclusions(counts)):
        return False
    print("\nEXCLUDED, AND NEVER EXECUTED — which is not the same claim:",
          file=sys.stderr)
    for key, why in inert:
        print("  %s\n      excused as: %s" % (key, why), file=sys.stderr)
    print("\n  An exclusion says a behaviour is covered some other way. Nothing"
          "\n  ran these at all, so whatever the reason describes, it is not"
          "\n  this function. Either give it a test or say plainly that it is"
          "\n  unexecuted — both are honest; the current entry is not.",
          file=sys.stderr)
    return True


def measure():
    """Run the suite under trace: (ok, {script: (covered, total, missing)},
    counts, outcome)."""
    outcome = execute(coverage=True, verbosity=0)
    counts = outcome.counts
    report = {}
    for script in measured():
        path = os.path.join(ROOT, script)
        executable = executable_lines(path)
        hit = {n for (f, n) in counts if os.path.abspath(f) == path}
        missing = sorted(executable - hit)
        report[script] = (len(executable) - len(missing), len(executable), missing)
    # `counts` goes back too, because the same traced run answers a second
    # question — whether every EXCLUDED function was executed at all — and
    # tracing the suite twice to ask it would double the gate.
    return outcome.result.wasSuccessful(), report, counts, outcome


def report_incomplete(outcome):
    """A worker that never sent its coverage makes the number a claim about
    fewer tests than ran. That is a failure, never a lower score."""
    if outcome.complete:
        return False
    print("\nTHE RUN IS INCOMPLETE: a worker process did not report (see the "
          "errors above),\n  so the results and the coverage below are about "
          "fewer tests than the suite has.", file=sys.stderr)
    return True


def check_contract(outcome):
    """test/contract.py's comparison, on the columns this run recorded."""
    import contract
    if not outcome.result.wasSuccessful():
        print("\ncontract not checked: the suite failed; fix that before "
              "trusting it", file=sys.stderr)
        return False
    return contract.compare(contract.schema_columns(), outcome.observed) == 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min", type=float, default=None,
                    help="fail below this line-coverage percentage")
    ap.add_argument("--tests-only", action="store_true")
    ap.add_argument("--name-failures", action="store_true",
                    help="print the ids of the tests that FAILED, one JSON "
                         "line. For the mutation sweep: it records which test "
                         "killed each mutation so the next sweep can ask that "
                         "test directly instead of running all of them.")
    ap.add_argument("--contract", action="store_true",
                    help="also check every column the client sent against "
                         "lib/src/schemas/*.dart (test/contract.py), from "
                         "this same run instead of a second one")
    ap.add_argument("--part", choices=PARTS,
                    help="with --tests-only, only the tests that run in this "
                         "process (inside), or only test/conformance, which "
                         "judges the executable (outside). For the mutation "
                         "sweep, which asks the cheap half first.")
    ap.add_argument("--ask", nargs="+", metavar="ID",
                    help="run only these tests, by id, stopping at the first "
                         "that fails. For the mutation sweep, which asks the "
                         "tests that caught a mutation last time first.")
    ap.add_argument("--worker", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.part and not args.tests_only:
        ap.error("--part needs --tests-only: coverage is of the whole suite")

    if args.worker:                     # one of test/workers.py's processes
        hermetic()
        return workers.worker_main(args.worker)

    # BEFORE anything else. A stranded mutation makes every result below a
    # measurement of a program nobody meant to ship, and the tests may even
    # pass — the point is that the TREE is wrong, not that the suite is red.
    if (stranded := stranded_mutations()):
        print("STRANDED MUTATIONS — this working tree is holding code a "
              "mutation sweep\nmeant to revert. A sweep killed with -9 skips "
              "its restore, and other agents\nrun these files by absolute "
              "path, so they are running it too.\n")
        for name, relative in stranded:
            print("  %-45s in %s" % (name, relative))
        print("\nRepair the tree before trusting anything below.")
        return 1

    hermetic()
    if args.ask:
        return 0 if ask(args.ask).wasSuccessful() else 1
    before = fingerprint_repo()
    globals_before = shared_callables()

    if args.tests_only:
        outcome = run_tests(args.name_failures, args.part)
        if report_repo_damage(before, fingerprint_repo()):
            return 1
        if report_global_leaks(globals_before, outcome.leaked):
            return 1
        if report_incomplete(outcome):
            return 1
        if args.contract and not check_contract(outcome):
            return 1
        return 0 if outcome.result.wasSuccessful() else 1

    ok, report, counts, outcome = measure()
    damaged = (report_repo_damage(before, fingerprint_repo())
               or report_global_leaks(globals_before, outcome.leaked)
               or report_incomplete(outcome)
               or report_inert_exclusions(counts))
    print("\n=== line coverage (executed / executable) ===")
    total_hit = total = 0
    for script, (hit, count, missing) in sorted(report.items()):
        total_hit += hit
        total += count
        pct = 100.0 * hit / count if count else 100.0
        print("  %-20s %4d/%-4d  %5.1f%%" % (script, hit, count, pct))
        if missing:
            print("      not executed: %s" % _ranges(missing))
    overall = 100.0 * total_hit / total if total else 100.0
    print("  %-20s %4d/%-4d  %5.1f%%" % ("TOTAL", total_hit, total, overall))
    print("\n  Coverage says what nobody LOOKED at. It cannot say whether a"
          "\n  test would fail if the behaviour broke — read the tests for that.")

    if damaged:
        return 1
    if not ok:
        print("\nTESTS FAILED", file=sys.stderr)
        return 1
    if args.min is not None and overall + 1e-9 < args.min:
        print("\nCOVERAGE %.1f%% is below the required %.1f%%"
              % (overall, args.min), file=sys.stderr)
        return 1
    if args.contract:
        print()
        if not check_contract(outcome):
            return 1
    return 0


def hermetic():
    """Point everything a test could escape into somewhere disposable.

    Called by EVERY entry point that runs the suite, not just `main`:
    test/contract.py runs it too, and running it without this created the
    real machine store under ~/.local/share during a verify, which a live
    server was then pointed at.
    """
    # HERMETIC BY DEFAULT, because the alternative is remembering.
    #
    # A test that calls into bin/llm_chat without pointing CLAUDE_PROJECT_DIR
    # somewhere disposable writes into whatever repo the suite runs from —
    # `crowded_room_hint` leaves `.llm_chat/hint.<channel>`, `do_read` takes a
    # lock file, `join` records membership. Twenty-one test files set it for
    # exactly this reason, and the comment on test_audience.ServerTest spells
    # the hazard out.
    #
    # It was not enough. A class written BESIDE that comment did not carry the
    # guard across and turned the CI cold-clone job red for a day: 2068 tests
    # passed, then the damage check found `.llm_chat/hint.room` that had not
    # been there before.
    #
    # AND THE DAMAGE CHECK COULD NOT SEE IT HERE. It compares content hashes,
    # so creating a file the tree already has, with the same bytes, moves
    # nothing — on any machine that has used llm_chat, `hint.room` already
    # exists and is empty, which is precisely what the test wrote. The guard
    # was blind on every developer's machine and loud only on a cold clone.
    # That is the guard-that-cannot-fire shape, inside the guard.
    #
    # So the ambient value is replaced for the whole run. A test that wants a
    # specific project dir still sets its own; a test that forgets now writes
    # somewhere harmless instead of into the repo under test. Escapes that
    # hardcode a path rather than read the variable are still caught below.
    import support  # noqa: F401 -- importing it is what does this

    # STDIN, FOR THE SAME REASON AND FOUND THE SAME WAY. The suite inherited
    # whatever stdin its caller had. In a terminal that is a tty, and code
    # guarded by `if not sys.stdin.isatty(): sys.stdin.read()` never runs — so
    # every developer run passed. `lamp publish` runs this suite as its gate
    # with stdin an open socket that never reaches EOF, and
    # test_docs.ReportTest blocked in `read()` inside
    # triggers/undocumented-surface for as long as anyone waited: the publish
    # that would have released nineteen fixes hung at its first gate.
    #
    # Any wrapper that does not close stdin — a CI step, an agent's
    # subprocess, a remote user's harness — would hang identically, and only
    # the machines where it works are the ones anybody checks from.
    #
    # Both levels, because they fail separately: `sys.stdin` for code that
    # reads in-process, and fd 0 for the subprocesses tests spawn, which
    # inherit the descriptor rather than the Python object.
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    sys.stdin = open(0, closefd=False)


def _ranges(numbers):
    out, start, previous = [], numbers[0], numbers[0]
    for n in numbers[1:]:
        if n == previous + 1:
            previous = n
            continue
        out.append(str(start) if start == previous else "%d-%d" % (start, previous))
        start = previous = n
    out.append(str(start) if start == previous else "%d-%d" % (start, previous))
    return ", ".join(out)


if __name__ == "__main__":
    sys.exit(main())
