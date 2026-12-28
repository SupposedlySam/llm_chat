"""The gate's own guards — the checks that watch the suite rather than the code.

`fingerprint_repo` exists to catch a test that escapes its temp directory and
writes into the real repo. It watches `.llm_chat/` and `.claude/`, which is
also where the LIVE hooks write while anyone is working here — so it could
report the session's own activity as suite damage, and did.
"""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run as gate  # noqa: E402


class RepoDamageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.real_root = gate.ROOT
        gate.ROOT = self.tmp.name
        os.makedirs(os.path.join(self.tmp.name, ".llm_chat", "probe"))
        os.makedirs(os.path.join(self.tmp.name, ".claude"))

    def tearDown(self):
        gate.ROOT = self.real_root
        self.tmp.cleanup()

    def write(self, *parts, text="x"):
        path = os.path.join(self.tmp.name, *parts)
        with open(path, "w") as f:
            f.write(text)
        return path

    def damage_found(self, before, names=None):
        """(verdict, report) — and the report goes into a buffer, not stderr.

        `report_repo_damage` PRINTS as a side effect of returning True, which
        is right for its real caller and pure noise here. Six of these blocks
        stood above every green suite run:

            THE SUITE MODIFIED THE REPO IT TESTS:
              bin/llm_chat
              A test escaped its temp directory. Fix the test, not this check.

        naming files nothing had touched. They cost me ten minutes mid-verify,
        in a session where a test really had escaped three times, and the
        suite had exited 0 the whole time. Issue #29. Same shape as the two
        false positives removed from the ghost check in 24ab166: a report that
        reads as an alarm, is not one, and has stood long enough to be
        furniture.

        Fixed HERE and not in the function, because for the real caller the
        message is the entire point — the boolean says something happened, the
        text says what. That distinction is lamp-owner's, from #learnings.

        And since the text has to be captured anyway, it gets asserted:
        `names` is the file the report must NAME. Nothing checked that before,
        so the report could have listed the wrong path, or none at all.
        """
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer):
            verdict = gate.report_repo_damage(before, gate.fingerprint_repo())
        said = buffer.getvalue()
        if names is not None:
            self.assertIn(names, said,
                          "the report did not name what it found")
        return verdict, said

    def test_a_PROBE_MARKER_APPEARING_MID_RUN_IS_NOT_SUITE_DAMAGE(self):
        """The regression. `llm-chat-deliver` stamps .llm_chat/probe/ on every
        tool call in this repo, so a marker appearing during the run means an
        agent ran a tool — the normal state of working here, and nothing this
        check can tell apart from a test escaping.

        It failed the gate intermittently on its own author: a `lamp publish`
        was refused, the reason was then discarded by a pager, and the failure
        was written up as unreproducible. It was not. It reproduces whenever
        something is actively using the repo."""
        before = gate.fingerprint_repo()
        self.write(".llm_chat", "probe", "post-tool-use")
        after = gate.fingerprint_repo()
        self.assertFalse(gate.report_repo_damage(before, after))

    def test_a_CHANGED_probe_marker_is_also_not_damage(self):
        """They are rewritten, not just created — every tool call restamps."""
        self.write(".llm_chat", "probe", "post-tool-use", text="first")
        before = gate.fingerprint_repo()
        self.write(".llm_chat", "probe", "post-tool-use", text="second")
        self.assertFalse(gate.report_repo_damage(before, gate.fingerprint_repo()))

    def test_A_WAKER_STAMP_MID_RUN_IS_NOT_SUITE_DAMAGE(self):
        """The same regression as the probe marker, through the two files the
        comment describing it already named and the exclusion list omitted.

        The waker writes wake.pid and wake.exit every time it starts or is
        superseded, which during a 20-second suite run is ordinary. It refused
        a second `lamp publish` — 891 tests OK, 100% coverage, exit 1 — and
        like the first one it reproduces only while an agent is working in the
        repo, which is exactly when a release is cut.

        AND IT WENT SHORT AGAIN when `wake.alive` was added, so the exclusion
        is a PREFIX now and this list is every stamp the waker writes. The
        point of asserting all five is that the next one added should make
        somebody come here — not discover it through a refused release.
        """
        for stamp in ("wake.pid", "wake.exit", "wake.alive", "wake.rewake",
                      "wake.landed"):
            with self.subTest(file=stamp):
                before = gate.fingerprint_repo()
                self.write(".llm_chat", stamp, text="37300")
                self.assertFalse(
                    gate.report_repo_damage(before, gate.fingerprint_repo()))

    def test_A_SWEEP_IN_PROGRESS_IS_NOT_A_STRANDING(self):
        """The interaction that emptied this repo's mutation gate.

        The stranded check runs before anything else and returns 1 when it
        finds mutation text in the tree. A sweep's whole method is to put
        mutation text in the tree and then run the suite — so the check fired
        every time, the suite never executed, and the sweep read a non-zero
        exit as "the behaviour is defended". 130 of 133 came back `caught`
        having run no tests at all.

        Asked of the sweep's own lock rather than an environment variable,
        because a variable can be inherited by accident or set to silence the
        check."""
        real = gate.sweep_in_progress
        gate.sweep_in_progress = lambda: True
        try:
            self.assertEqual(gate.stranded_mutations(), [])
        finally:
            gate.sweep_in_progress = real

    def test_with_NO_sweep_running_the_check_actually_SCANS(self):
        """Paired, and the half that matters: this guard exists because four
        mutations were left applied by a sweep killed with -9, and a
        neighbouring agent ran the broken tree by absolute path until its
        waker died. Silencing it during a sweep must not silence it after
        one, so the no-sweep path has to reach the files."""
        import mutate
        # A mutation that WOULD look stranded: its `find` is absent from the
        # file and its `replace` is present, which is exactly the shape of a
        # sweep killed before it restored.
        #
        # Written into gate.ROOT, which setUp has pointed at a temp directory
        # — the first version named a real repo file and found nothing,
        # because stranded_mutations resolves paths against that ROOT.
        with open(os.path.join(gate.ROOT, "planted.txt"), "w") as f:
            f.write("A-STRANDED-MARKER\n")
        planted = ("planted", "planted.txt", "ZZ-not-in-this-file-ZZ",
                   "A-STRANDED-MARKER", "a fixture")
        real_muts, real_sweep = mutate.MUTATIONS, gate.sweep_in_progress
        mutate.MUTATIONS = [planted]
        try:
            gate.sweep_in_progress = lambda: False
            self.assertEqual(gate.stranded_mutations(),
                             [("planted", "planted.txt")],
                             "the no-sweep path did not scan")
            gate.sweep_in_progress = lambda: True
            self.assertEqual(gate.stranded_mutations(), [],
                             "a sweep in progress must silence it")
        finally:
            mutate.MUTATIONS, gate.sweep_in_progress = real_muts, real_sweep

    def test_sweep_in_progress_READS_THE_LOCK_not_an_env_var(self):
        """Against a temp lock, so the answer does not depend on whether this
        suite happens to be running inside a sweep — which it does, whenever
        the sweep runs it. The first version asserted the ambient state and so
        failed for real during the very sweep it was written for."""
        import fcntl
        import mutate
        with tempfile.TemporaryDirectory() as tmp:
            spare = os.path.join(tmp, ".mutate.lock")
            real = mutate.LOCK
            mutate.LOCK = spare
            try:
                self.assertFalse(gate.sweep_in_progress())
                holder = open(spare, "a")
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    self.assertTrue(gate.sweep_in_progress())
                finally:
                    holder.close()
                self.assertFalse(gate.sweep_in_progress())
            finally:
                mutate.LOCK = real

    def test_the_sweep_isolates_itself_from_the_LIVE_tree(self):
        """A sweep mutates files five other agents execute by absolute path.
        It was survivable while each mutation lasted about a second because
        nothing was running; making the sweep real made each one last a full
        test run."""
        import mutate
        seen = []
        real = mutate.sweep_in_a_copy
        mutate.sweep_in_a_copy = lambda: seen.append(True) or 0
        env = os.environ.pop(mutate.IN_COPY, None)
        argv, sys.argv = sys.argv, ["mutate.py"]   # not the test runner's own
        try:
            mutate.main()
        finally:
            sys.argv = argv
            mutate.sweep_in_a_copy = real
            if env is not None:
                os.environ[mutate.IN_COPY] = env
        self.assertEqual(seen, [True],
                         "the sweep ran without isolating itself first")

    def test_every_LIVE_WRITTEN_path_is_excluded(self):
        """The anti-drift rule, after getting this wrong three times.

        The exclusion list has now gone short of its own reasoning once per
        file added to a background process: first `wake.pid`/`wake.exit`, then
        `wake.alive`, then `slack-replies.json` — each discovered by a REFUSED
        RELEASE, because the failure only reproduces while something is
        actively using the repo, which is exactly when a release is cut.

        So the expected set is derived from the processes themselves rather
        than remembered. A new state file on a live writer fails this test,
        which names it, instead of failing a publish that does not.
        """
        from support import load
        waker = load("llm-chat-wake")
        bridge = load("bin/llm-chat-slack")
        cli = load("llm_chat")
        # THE DELIVERY HOOK WAS NOT ON THIS LIST, and that is how its
        # watermark got past a test whose docstring promises the set is
        # derived from the processes rather than remembered. It IS derived —
        # from three processes, in a repo that has four that write here. The
        # list that aged was the list of writers, not the list of paths, so
        # every guarantee above held and the gap was one import wide.
        #
        # It cost a failed gate weeks later: `delivered.json` is rewritten on
        # essentially every tool call, the suite takes a minute, and the check
        # reported the repo damaged by a test while naming a file no test
        # touches.
        deliver = load("bin/llm-chat-deliver")
        # FIFTH WRITER, same gap: the hub bridge (#61) shipped without being
        # added here, and its cursor refused the very next release while
        # Jonah's bridge ran from this checkout.
        hub = load("bin/llm-chat-bridge")
        # AND THE SAME WAKER IN A SESSION, which is how it actually runs
        # here. Since #48 its stamps live under `sessions/<id>/`, and this
        # test loaded it with no session id only — so it checked the paths
        # the waker writes for a terminal and passed while the gate failed on
        # the ones it writes for an agent.
        os.environ["CLAUDE_CODE_SESSION_ID"] = "gate0001"
        try:
            in_session = load("llm-chat-wake")
        finally:
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)

        live = [waker.PID_PATH, waker.EXIT_PATH, waker.ALIVE_PATH,
                waker.REWAKE_PATH, waker.LANDED_PATH,
                in_session.PID_PATH, in_session.EXIT_PATH,
                in_session.ALIVE_PATH, in_session.REWAKE_PATH,
                in_session.LANDED_PATH, in_session.MISSED_PATH,
                deliver.WATERMARK,
                hub.STATE_FILE, os.path.join(hub.PROJECT, "joined.json"),
                bridge.CURSOR, bridge.THREADS, bridge.REPLIES, bridge.ASKED,
                cli.maintenance_path(gate.ROOT),
                cli.maintenance_lock(gate.ROOT)]
        for path in live:
            # Kept from `.llm_chat` down, so a writer's SUBDIRECTORY (the hub
            # bridge's per-identity projects) is checked as the walk sees it.
            parts = path.split(os.sep)
            relative = os.path.join(*parts[parts.index(".llm_chat"):]) \
                if ".llm_chat" in parts \
                else os.path.join(".llm_chat", os.path.basename(path))
            with self.subTest(path=relative):
                self.assertTrue(
                    gate.unguarded(relative),
                    "%s is written by a live background process and is not "
                    "excluded — it will fail a release while an agent is "
                    "working, which is when releases happen" % relative)

    def test_the_CONFIG_the_bridge_reads_is_still_guarded(self):
        """Paired, and the line the prefix has to fall on. `slack-` covers the
        bridge's live cursors; `slack.json` is configuration a human wrote,
        and a test that rewrote it would be real damage."""
        relative = os.path.join(".llm_chat", "slack.json")
        self.assertFalse(
            any(relative.startswith(entry) for entry in gate.UNGUARDED))

    def test_a_SESSIONS_rooms_are_still_guarded_beside_its_waker_stamps(self):
        """Paired with the per-session `wake.` exclusion: it must fall on the
        file name inside one session directory, not on `sessions/`. A test
        that escaped into a session's `joined.json` is the escape this guard
        has actually caught, and excusing the directory would lose it."""
        session = os.path.join(".llm_chat", "sessions", "gate0001")
        for live in ("wake.alive", "tool.ran", "handover.lock", "handed.json",
                     "unpeeked.json", "read.lock"):
            with self.subTest(live=live):
                self.assertTrue(gate.unguarded(os.path.join(session, live)))
        for relative in (os.path.join(session, "joined.json"),
                         os.path.join(session, "identity.json"),
                         os.path.join(session, "deeper", "wake.alive")):
            with self.subTest(path=relative):
                self.assertFalse(gate.unguarded(relative))

    def test_the_hub_bridge_CONFIG_is_still_guarded(self):
        """The same line for the hub bridge: `bridge-` covers its cursor and
        per-identity projects; `bridge.json` names the hub and the Keychain
        entry, and a test that rewrote it would be real damage."""
        relative = os.path.join(".llm_chat", "bridge.json")
        self.assertFalse(
            any(relative.startswith(entry) for entry in gate.UNGUARDED))

    def test_something_ELSE_in_the_state_dir_is_still_damage(self):
        """Paired with the prefix, and the reason it is `wake.` rather than
        `.llm_chat`. A test escaping into session state has actually happened
        here — the bridge's question-tracking wrote into the real repo
        mid-suite — and the guard caught it. A wider exclusion would have
        traded that catch for a quieter gate."""
        before = gate.fingerprint_repo()
        self.write(".llm_chat", "identity.json", text="{}")
        found, _ = self.damage_found(before, names="identity.json")
        self.assertTrue(found)

    def test_a_CHANGED_waker_stamp_is_also_not_damage(self):
        """Restamped on every restart, not only created."""
        self.write(".llm_chat", "wake.pid", text="1")
        before = gate.fingerprint_repo()
        self.write(".llm_chat", "wake.pid", text="2")
        self.assertFalse(gate.report_repo_damage(before, gate.fingerprint_repo()))

    def test_the_exclusion_is_matched_per_FILE_not_per_directory(self):
        """The fix would have looked applied and changed nothing.

        The exclusion was tested against `dirpath`, which worked only because
        the single entry was a DIRECTORY (`.llm_chat/probe/`). Adding a plain
        file to the tuple would have left the walk hashing it anyway — the list
        naming it, the gate still failing, and the difference invisible without
        this assertion. `wake.pid` sits directly in `.llm_chat/`, whose own
        relpath matches no exclusion.

        The entry is a PREFIX now rather than a filename, so this asks whether
        `wake.pid` is COVERED rather than whether it is listed — the question
        the check actually turns on. Asserting the literal string was what
        broke when the list became a rule, and a test that fails on a
        correctness-preserving change is testing the spelling."""
        self.assertTrue(
            any(os.path.join(".llm_chat", "wake.pid").startswith(entry)
                for entry in gate.UNGUARDED),
            "no UNGUARDED entry covers wake.pid")
        self.write(".llm_chat", "wake.pid", text="x")
        hashed = gate.fingerprint_repo()
        self.assertFalse(any(path.endswith("wake.pid") for path in hashed),
                         "wake.pid is in UNGUARDED and still got fingerprinted "
                         "— the exclusion is being matched against directories")

    def test_AN_ESCAPE_OUTSIDE_THE_NAMED_DIRECTORIES_IS_CAUGHT(self):
        """The gap acme named in #learnings: "a guard that names directories
        reports all-clear about a set that stopped containing everything."

        This watched `.llm_chat/` and `.claude/` only, so a test writing into
        bin/, triggers/, lib/ or the repo root was invisible — and bin/ is
        where the mutation sweep edits files in place, which has already
        stranded four mutations here for hours. git enumerates the rest now,
        so a directory added next week is covered on the day it is created.
        """
        for tracked in (os.path.join("bin", "llm_chat"),
                        os.path.join("triggers", "piped-verdict"),
                        "README.md"):
            with self.subTest(file=tracked):
                before = gate.fingerprint_repo()
                path = os.path.join(self.tmp.name, tracked)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as f:
                    f.write("a test escaped and wrote here")
                found, _ = self.damage_found(before, names=tracked)
                self.assertTrue(
                    found,
                    "%s was modified and the guard did not notice" % tracked)
                os.remove(path)

    def test_the_guarded_set_is_not_a_hand_written_directory_list(self):
        """Asserted directly, because the failure mode is that it silently
        goes back to being one. The named tuple may only contain things git is
        TOLD to ignore — everything else has to come from git, or the list
        starts aging again the moment somebody adds a directory."""
        self.assertEqual(set(gate.GUARDED_IGNORED), {".llm_chat", ".claude"})
        paths = gate.guarded_paths()
        outside = [p for p in paths
                   if not any(os.path.relpath(p, gate.ROOT).startswith(d)
                              for d in gate.GUARDED_IGNORED)]
        self.assertTrue(outside,
                        "guarded_paths returned nothing beyond the named "
                        "directories — the git half is not contributing")

    def test_a_real_escape_ELSEWHERE_in_llm_chat_is_still_caught(self):
        """Paired, and the reason this is an exclusion rather than dropping
        the guard: a test writing identity or membership into the real repo is
        exactly what it is for."""
        before = gate.fingerprint_repo()
        self.write(".llm_chat", "identity.json")
        found, _ = self.damage_found(before, names="identity.json")
        self.assertTrue(found)

    def test_a_real_escape_into_claude_is_still_caught(self):
        before = gate.fingerprint_repo()
        self.write(".claude", "settings.local.json")
        found, _ = self.damage_found(before, names="settings.local.json")
        self.assertTrue(found)

    def test_an_unchanged_repo_reports_nothing(self):
        self.write(".claude", "settings.local.json")
        before = gate.fingerprint_repo()
        self.assertFalse(gate.report_repo_damage(before, gate.fingerprint_repo()))


class VerdictTest(unittest.TestCase):
    """`killed_by_measurement` — the function that decides every verdict the
    sweep prints, and until now the only thing in this repo with no test.

    IT IS OUTSIDE THE MUTATION DENOMINATOR BY DESIGN. `discover_sources`
    excludes `test/` with a stated reason — "test/ measures; it is not the
    thing measured" — which is honest and stays. Excluded from mutation is not
    the same as excluded from ASSERTION, though, and that gap is what this
    closes: no mutation proves these tests would fail, but at least the
    arithmetic is pinned.

    WRITTEN FROM A LOGGED FAILURE IN A SIBLING PROJECT rather than from a
    hypothetical. gameloop reported that their equivalent had been printing
    222, 222 and 171 kills from runs that never finished — because a suite
    that dies before its summary yields no counts, and a harness that treats
    "no failures reported" as "nothing survived" turns every assertion that
    never ran into a kill. They had shipped a fix, told the room it worked,
    and six producers stayed unmeasured underneath it.

    That cannot happen here, for a structural reason worth stating: kills are
    counted as a DELTA against a control run, not as a total. A summary-less
    run yields (False, 0, 0), which is neither more failures nor more errors
    than the control — so it falls through to "crashed", not to a number.
    These pin that behaviour so the structure cannot be quietly refactored
    into the other one.
    """

    def setUp(self):
        import mutate
        self.mutate = mutate
        self.green = (True, 0, 0)

    def verdict(self, after, before=None):
        return self.mutate.killed_by_measurement(before or self.green, after)[0]

    def test_A_SUMMARY_LESS_RUN_IS_NOT_A_KILL(self):
        """gameloop's tell. The suite went red and reported no counts at all,
        which means it did not finish — and every assertion that never ran
        would otherwise be counted as having killed the mutant."""
        self.assertEqual(self.verdict((False, 0, 0)), "crashed")

    def test_a_new_FAILURE_is_a_measurement(self):
        self.assertEqual(self.verdict((False, 1, 0)), "measured")

    def test_a_new_ERROR_alone_is_not(self):
        """A crash proves the line is load-bearing, not that anything watches
        what it does."""
        self.assertEqual(self.verdict((False, 0, 1)), "crashed")

    def test_a_failure_ALONGSIDE_errors_still_counts_as_measured(self):
        """One assertion that looked and disagreed is enough. Errors beside it
        are noise from the same broken program, not evidence against it."""
        self.assertEqual(self.verdict((False, 1, 9)), "measured")

    def test_a_green_suite_is_a_SURVIVOR(self):
        self.assertEqual(self.verdict((True, 0, 0)), "survived")

    def test_a_HUNG_suite_is_its_own_verdict(self):
        """Waiting for a mutation that hangs measures nothing either."""
        self.assertEqual(self.verdict((None, 0, 0)), "hung")

    def test_a_red_control_NAMES_what_was_already_failing(self):
        """The refusal was correct and unactionable for five nights.

        `REFUSING TO SWEEP: the suite is already red (1 failed, 0 errored)` ran
        nightly with no name, on a macOS runner, while the ubuntu `tests`
        workflow stayed green on the same commit. The name was in hand the
        whole time — `run_suite` returns it as the fourth element, for exactly
        this kind of question.
        """
        said = self.mutate.red_suite_refusal(
            (False, 2, 0, ["test_wiring.ReloadTest.test_it_reloads",
                           "test_cli.DoctorTest.test_host"]))
        self.assertIn("REFUSING TO SWEEP", said)
        self.assertIn("2 failed", said)
        self.assertIn("test_wiring.ReloadTest.test_it_reloads", said)
        self.assertIn("test_cli.DoctorTest.test_host", said)

    def test_NO_NAMES_is_reported_as_its_own_state(self):
        """A suite that failed without saying what is a different fact from
        one that named its failures. Rendering an empty list as nothing puts
        the reader back where the five nights left them."""
        said = self.mutate.red_suite_refusal((False, 1, 0, []))
        self.assertIn("did not report WHICH", said)
        self.assertIn("its own defect", said)

    def test_it_survives_a_three_element_baseline(self):
        """Older callers and every test above build a 3-tuple. A refusal that
        raised IndexError while explaining why it refuses would replace an
        unactionable message with no message."""
        said = self.mutate.red_suite_refusal((False, 1, 0))
        self.assertIn("REFUSING TO SWEEP", said)
        self.assertIn("did not report WHICH", said)

    def test_a_suite_that_DID_NOT_FINISH_is_not_called_red(self):
        """Issue #34, and the message's own version of the defect it reports.

        The nightly printed "the suite is already red (0 failed, 0 errored)"
        — a sentence that contradicts itself, because a red suite has
        something red in it. What had happened was that run.py exited before
        printing a verdict at all, in 45 seconds of a 600-second budget.
        `run_suite` even returns None for green on a timeout, a deliberate
        third state, and `if not baseline[0]` collapsed it into "red".
        """
        said = self.mutate.red_suite_refusal(
            (False, 0, 0, [], "exited 1 without printing a verdict, so it "
                              "did not finish. Its last output:\nboom"))
        self.assertIn("DID NOT FINISH", said)
        self.assertNotIn("already red", said)
        self.assertIn("boom", said,
                      "the child's own last output is the only place the "
                      "reason exists, and it was being discarded")

    def test_a_suite_that_PASSED_is_not_called_unfinished(self):
        """The CI run that proved the branch above also disproved its wording.

        `VERDICT` matches `failures=`/`errors=`, which unittest prints only
        when something failed — so a GREEN suite has no verdict to find, and
        the first version reported "did not finish" for a run that printed
        `Ran 2067 tests` and `OK` before run.py failed its own damage check
        afterwards. Sending the reader to look for a failing test that passed
        is the same wrong-subject defect one rung along.
        """
        said = self.mutate.red_suite_refusal(
            (False, 0, 0, [],
             "PASSED (Ran 2067 tests in 41.493s) and then run.py exited 1 on "
             "a check of its OWN, after the tests. Nothing here is a failing "
             "test. Its last output:\nTHE SUITE MODIFIED THE REPO IT TESTS"))
        self.assertIn("PASSED", said)
        self.assertNotIn("DID NOT FINISH", said)
        self.assertNotIn("already red", said)
        self.assertIn("MODIFIED THE REPO", said)

    def test_a_GENUINELY_red_suite_still_reads_as_red(self):
        """Paired, so the branch above cannot be satisfied by never saying
        red at all."""
        said = self.mutate.red_suite_refusal((False, 2, 0, ["test_a.B.c"], None))
        self.assertIn("already red", said)
        self.assertNotIn("DID NOT FINISH", said)
        self.assertIn("test_a.B.c", said)

    # #53: the nightly refused twice with "0 failed, 1 errored" and no name.
    # The sixth slot of a baseline names the tests that RAISED.

    def test_an_ERRORED_only_control_names_the_test_that_raised(self):
        """Issue #53 as it happened: nothing failed, one test errored. The
        refusal must name it, labelled as ERRORED, and must not also say it
        named nobody."""
        said = self.mutate.red_suite_refusal(
            (False, 0, 1, [], None, ["test_cli.HubTest.test_flaky"]))
        self.assertIn("0 failed, 1 errored", said)
        self.assertIn("Already ERRORED BEFORE", said)
        self.assertIn("    test_cli.HubTest.test_flaky", said)
        self.assertNotIn("Already failing BEFORE", said,
                         "an errored test is not a failed one")
        self.assertNotIn("did not report WHICH", said,
                         "it named the test, then said it named nobody")

    def test_FAILED_and_ERRORED_are_listed_under_their_OWN_labels(self):
        said = self.mutate.red_suite_refusal(
            (False, 1, 1, ["test_a.F.failed"], None, ["test_b.E.errored"]))
        failing = said.index("Already failing BEFORE")
        erroring = said.index("Already ERRORED BEFORE")
        self.assertLess(failing, said.index("test_a.F.failed"))
        self.assertLess(said.index("test_a.F.failed"), erroring,
                        "the failed test is listed under the ERRORED heading")
        self.assertLess(erroring, said.index("test_b.E.errored"))
        self.assertNotIn("did not report WHICH", said)

    def test_NEITHER_named_still_says_so_with_six_slots(self):
        """'Did not report WHICH' survives for the run that named nobody, and
        only for that one."""
        said = self.mutate.red_suite_refusal((False, 0, 1, [], None, []))
        self.assertIn("did not report WHICH", said)
        self.assertNotIn("Already ERRORED BEFORE", said)

    def test_counts_are_a_DELTA_not_a_total(self):
        """The structural reason gameloop's failure cannot occur here. A
        control run that is already red does not let its own failures be
        claimed as kills by every mutation after it."""
        already_red = (False, 3, 0)
        self.assertEqual(self.verdict((False, 3, 0), before=already_red),
                         "crashed")
        self.assertEqual(self.verdict((False, 4, 0), before=already_red),
                         "measured")

    def test_the_summary_parser_reads_unittests_own_arithmetic(self):
        """Both halves optional, because unittest omits whichever is zero —
        and a second implementation of the count would be a second thing to be
        wrong."""
        read = dict((kind, int(n)) for kind, n
                    in self.mutate.VERDICT.findall(
                        "FAILED (failures=2, errors=1)"))
        self.assertEqual(read, {"failures": 2, "errors": 1})
        read = dict((kind, int(n)) for kind, n
                    in self.mutate.VERDICT.findall("FAILED (errors=3)"))
        self.assertEqual(read, {"errors": 3})

    def test_an_OK_line_yields_no_counts_at_all(self):
        """Which is what makes a summary-less run indistinguishable from a
        clean one in the numbers alone — and why the exit code is carried
        separately rather than inferred from them."""
        self.assertEqual(self.mutate.VERDICT.findall("OK (skipped=2)"), [])

    def test_EXPECTED_failures_are_not_failures(self):
        """The night of Dec 24: 118 mutations, 118 "CRASHED, not measured".
        Expected failures print last, so they overwrote the real count in the
        control and in every mutant alike."""
        self.assertEqual(self.mutate.VERDICT.findall(
            "OK (skipped=2, expected failures=3)"), [])
        self.assertEqual(self.mutate.VERDICT.findall(
            "FAILED (failures=6, skipped=2, expected failures=3)"),
            [("failures", "6")])


class InertExclusionTest(unittest.TestCase):
    """The check that an exclusion names a function something actually runs.

    Written for `sweep_in_a_copy`, whose NOT_SWEPT reason described the call
    site and was filed as coverage of the body. It found a second one —
    `probe`, excused as "asserted by running it", which was a HAND-RUN
    recorded as coverage — on its first execution.

    THE TRAP IT TURNS ON, and I wrote it the wrong way first: a function's
    `def` line executes at IMPORT. Spanning from `node.lineno` reports every
    function in an imported module as run, including ones nothing ever calls,
    so the check would pass on exactly the case it exists to catch. It spans
    from the first non-docstring statement instead.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.real_root = gate.ROOT
        gate.ROOT = self.tmp.name
        self.addCleanup(self.restore)
        self.path = os.path.join(self.tmp.name, "prog.py")
        with open(self.path, "w") as f:
            f.write('def ran():\n'
                    '    """doc."""\n'
                    '    return 1\n'
                    '\n'
                    'def never():\n'
                    '    """doc."""\n'
                    '    return 2\n')

    def restore(self):
        gate.ROOT = self.real_root
        self.tmp.cleanup()

    def counts_for(self, *lines):
        return {(self.path, n): 1 for n in lines}

    def test_the_span_starts_AFTER_the_def_and_the_docstring(self):
        """The whole check rests on this. `def` runs at import and the
        docstring is folded into __doc__ at compile time, so neither is
        evidence that anything CALLED the function."""
        spans = gate.body_spans("prog.py")
        self.assertEqual(spans["prog.py:ran"][0], 3)
        self.assertEqual(spans["prog.py:never"][0], 7)

    def test_a_function_NOTHING_CALLS_is_reported(self):
        import mutate
        real = mutate.NOT_SWEPT
        mutate.NOT_SWEPT = {"prog.py:never": "excused for some reason"}
        self.addCleanup(lambda: setattr(mutate, "NOT_SWEPT", real))
        found = gate.inert_exclusions(self.counts_for(3))
        self.assertEqual([k for k, _ in found], ["prog.py:never"])

    def test_a_function_the_suite_DOES_call_is_not_reported(self):
        """Paired, so the test above cannot be satisfied by reporting
        everything — which is what a span anchored on `def` would do in
        reverse, reporting nothing."""
        import mutate
        real = mutate.NOT_SWEPT
        mutate.NOT_SWEPT = {"prog.py:ran": "excused for some reason"}
        self.addCleanup(lambda: setattr(mutate, "NOT_SWEPT", real))
        self.assertEqual(gate.inert_exclusions(self.counts_for(3)), [])

    def test_IMPORTING_the_module_is_not_calling_the_function(self):
        """The failure the def-line span would have caused, asserted as its
        own case: line 5 is `def never():`, which runs on import. If that
        counted, an entirely uncalled function would read as executed."""
        import mutate
        real = mutate.NOT_SWEPT
        mutate.NOT_SWEPT = {"prog.py:never": "excused for some reason"}
        self.addCleanup(lambda: setattr(mutate, "NOT_SWEPT", real))
        found = gate.inert_exclusions(self.counts_for(1, 5))
        self.assertEqual([k for k, _ in found], ["prog.py:never"],
                         "the def line was counted as a call")

    def test_a_NON_FUNCTION_exclusion_is_skipped_not_reported(self):
        """NOT_SWEPT also carries file-level and module-level entries. A check
        that reported those would fire on every run and be switched off."""
        import mutate
        real = mutate.NOT_SWEPT
        mutate.NOT_SWEPT = {"prog.py:not_a_function_here": "whatever",
                            "no/such/file.py:thing": "whatever"}
        self.addCleanup(lambda: setattr(mutate, "NOT_SWEPT", real))
        self.assertEqual(gate.inert_exclusions(self.counts_for(3)), [])

    def test_the_report_NAMES_the_excuse_it_is_contradicting(self):
        """The reason is the whole point: a reader has to see the sentence
        that claimed coverage next to the evidence that there is none."""
        import mutate
        import contextlib
        import io
        real = mutate.NOT_SWEPT
        mutate.NOT_SWEPT = {"prog.py:never": "excused as thoroughly asserted"}
        self.addCleanup(lambda: setattr(mutate, "NOT_SWEPT", real))
        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer):
            failed = gate.report_inert_exclusions(self.counts_for(3))
        self.assertTrue(failed)
        self.assertIn("prog.py:never", buffer.getvalue())
        self.assertIn("excused as thoroughly asserted", buffer.getvalue())


class ProbeTest(unittest.TestCase):
    """`probe` — the second thing the inert-exclusion check found, one run in.

    Its NOT_SWEPT reason read "all three outcomes asserted by running it —
    caught, survived, no-anchor and ambiguous, exit codes read unpiped". The
    suite never called it. Whoever wrote that had run it by hand, which is
    true and is not a test, and the entry recorded the hand-run as coverage.

    Identical shape to `sweep_in_a_copy` an hour earlier, found by the check
    written for that one on its FIRST execution — which is the argument for
    encoding a finding rather than remembering it.

    `run_suite` is stubbed because the real one runs the whole suite twice per
    probe, and `sole_sweep` because it takes the flock this process's own
    sweep uses. Everything between them is the real function, including the
    restore.
    """

    def setUp(self):
        import mutate
        self.mutate = mutate
        self.tmp = tempfile.TemporaryDirectory()
        self.real_root = mutate.ROOT
        self.real_suite = mutate.run_suite
        self.real_lock = mutate.sole_sweep
        mutate.ROOT = self.tmp.name
        mutate.sole_sweep = lambda: None
        self.runs = []
        self.addCleanup(self.restore)
        self.path = os.path.join(self.tmp.name, "prog.py")
        with open(self.path, "w") as f:
            f.write("def f():\n    return 1\n")

    def restore(self):
        self.mutate.ROOT = self.real_root
        self.mutate.run_suite = self.real_suite
        self.mutate.sole_sweep = self.real_lock
        self.tmp.cleanup()

    def results(self, *outcomes):
        """Feed run_suite one (green, failures, errors) per call."""
        queue = list(outcomes)

        def fake():
            self.runs.append(True)
            return queue.pop(0)

        self.mutate.run_suite = fake

    def probe(self, old="    return 1", new="    return 2"):
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = self.mutate.probe("prog.py", old, new)
        return code, buffer.getvalue()

    def test_a_measured_kill_is_CAUGHT(self):
        self.results((True, 0, 0), (False, 1, 0))
        code, said = self.probe()
        self.assertEqual(code, 0)
        self.assertIn("CAUGHT", said)

    def test_a_green_mutant_SURVIVED(self):
        self.results((True, 0, 0), (True, 0, 0))
        code, said = self.probe()
        self.assertEqual(code, 1)
        self.assertIn("SURVIVED", said)

    def test_a_CRASH_is_not_a_kill(self):
        """The distinction the whole tool turns on: red by raising is not red
        by measuring, and the old version printed CAUGHT for both."""
        self.results((True, 0, 0), (False, 0, 1))
        code, said = self.probe()
        self.assertEqual(code, 2)
        self.assertIn("CRASHED", said)

    def test_an_ALREADY_RED_suite_yields_no_verdict(self):
        """Without the control run, a suite that is already failing makes
        every mutation look measured — confidently wrong in the direction of
        `do not build`."""
        self.results((False, 1, 0))
        code, said = self.probe()
        self.assertEqual(code, 2)
        self.assertIn("CANNOT TELL", said)

    def test_a_MISSING_anchor_is_not_a_verdict_about_defence(self):
        self.results()
        code, said = self.probe(old="    return 99")
        self.assertEqual(code, 2)
        self.assertIn("NO ANCHOR", said)
        self.assertEqual(self.runs, [], "the suite ran without a mutation")

    def test_an_AMBIGUOUS_anchor_is_refused_rather_than_guessed(self):
        with open(self.path, "w") as f:
            f.write("def f():\n    return 1\n\ndef g():\n    return 1\n")
        self.results()
        code, said = self.probe()
        self.assertEqual(code, 2)
        self.assertIn("AMBIGUOUS", said)
        self.assertEqual(self.runs, [], "the suite ran on a guessed anchor")

    def test_THE_TREE_IS_RESTORED_including_its_mtime(self):
        """The one nothing was watching, and the most damaging to get wrong.
        This mutates a file other agents execute by absolute path, and the
        commit gate reads mtime to decide whether evidence is stale — so a
        probe that restored the bytes but not the timestamp would silently
        mark every check owed by this file as out of date."""
        stat_before = os.stat(self.path)
        with open(self.path) as f:
            source_before = f.read()
        self.results((True, 0, 0), (False, 1, 0))
        self.probe()
        with open(self.path) as f:
            self.assertEqual(f.read(), source_before, "the tree was left mutated")
        self.assertEqual(os.stat(self.path).st_mtime, stat_before.st_mtime,
                         "the mtime moved, so the commit gate now sees this "
                         "file as newer than its evidence")

    def test_the_tree_is_restored_even_when_the_SUITE_RAISES(self):
        """A probe that dies partway leaves a deliberately broken program in a
        tree five other agents run out of. That has happened here — a
        NameError from a mutation reached a neighbouring agent and retired its
        waker."""
        def explode():
            self.runs.append(True)
            if len(self.runs) == 1:
                return (True, 0, 0)
            raise KeyboardInterrupt("killed mid-probe")

        self.mutate.run_suite = explode
        with self.assertRaises(KeyboardInterrupt):
            self.probe()
        with open(self.path) as f:
            self.assertEqual(f.read(), "def f():\n    return 1\n")


class SweepOrchestratorTest(unittest.TestCase):
    """`sweep_in_a_copy` — measured INERT, then given a body that executes.

    HOW IT WAS FOUND, and the method is the useful part. lamp-owner and
    gameloop split SURVIVED into two findings in #learnings: the line runs and
    nothing asserts it (undefended), versus the line never runs at all
    (INERT). A value mutation cannot separate them — both go green. A `raise`
    on the arm can.

    I first reasoned that this repo could not have the INERT case, because the
    gate enforces 100% line coverage. That is only true of what the coverage
    floor covers, and `discover_sources` excludes test/ — "test/ measures; it
    is not the thing measured". So the gate's own files have no floor. Then
    lamp-owner's warning landed: they had shipped a rule on two probes that
    both came back killed, which proves a throw reddens a suite that runs the
    arm and says nothing about the other direction. They had demonstrated the
    control and called it the experiment.

    So both directions, measured rather than argued:

        raise in a line the suite runs      -> CAUGHT    (suite red)
        raise at the top of THIS function   -> SURVIVED  (suite green) = INERT

    The only test that touched it replaced it with a lambda, which asserts
    that main() CALLS it. Its NOT_SWEPT reason recorded that as "asserted
    directly by stubbing it" — a claim about the call site, filed as coverage
    of the function. The body had never executed under a test.

    WHAT THAT BODY DECIDES. `max(child.wait() for child in running)` is the
    line that carries eight shards' verdicts back to `verify`. Had it read
    `return 0`, every mutation sweep this project has ever run would have
    reported success, and nothing anywhere would have said otherwise. It is
    the single most load-bearing line in the gate and it was inert.

    STILL NOT SWEPT, and now for the honest reason rather than the recorded
    one: a mutation here is applied inside the COPY, whose main() has IN_COPY
    set and therefore never calls this function at all. The mutant cannot run
    itself. That is structural, so these tests are the defence, and the
    exclusion says so.
    """

    class FakeChild:
        def __init__(self, code):
            self.code = code
            self.waited = False

        def wait(self):
            self.waited = True
            return self.code

        def poll(self):
            return self.code if self.waited else None

        def terminate(self):
            pass

    def setUp(self):
        import mutate
        import sweep_folder
        self.mutate = mutate
        self.tmp = tempfile.TemporaryDirectory()
        # `worker_count` TOO — `run_it` pins it, and a patch left behind here
        # would hand a later test a shard count from a lambda closed over
        # somebody else's list.
        self.real = {name: getattr(mutate, name)
                     for name in ("subprocess", "ROOT", "worker_count")}
        mutate.ROOT = self.tmp.name
        self.spawned = []
        self.children = []
        self.copy_code = 0
        outer = self

        class FakeSubprocess:
            PIPE = None

            @staticmethod
            def run(argv, **kw):
                # The copy step. Make the destination so the caller's later
                # use of the path is not fiction.
                if argv[0] in ("rsync", "cp"):
                    # THE DESTINATION BY NAME, NOT BY POSITION. `argv[-1]`
                    # is the copy today for both rsync and cp, and it is an
                    # unwritten assertion that nobody ever appends a flag to
                    # a command line built 600 lines away. That exact
                    # assumption broke the script assertion below on its
                    # first run yesterday, and auditor found the same shape
                    # in their gate and in this repo's `say` check in one
                    # week: selecting by POSITION when the claim is about
                    # IDENTITY. The copy is the argument named repoN.
                    dest = [a for a in argv
                            if re.search(r"/repo\d+/?$", a)]
                    self.assertEqual(len(dest), 1,
                                     "no single copy path in %r" % (argv,))
                    os.makedirs(dest[0], exist_ok=True)
                return type("Done", (), {"returncode": outer.copy_code,
                                         "stderr": "no rsync here"})()

            @staticmethod
            def Popen(argv, cwd=None, env=None, **kw):
                outer.spawned.append((argv, cwd, env))
                child = outer.FakeChild(
                    outer.child_codes[len(outer.spawned) - 1]
                    if len(outer.spawned) <= len(outer.child_codes) else 0)
                outer.children.append(child)
                return child

        self.child_codes = []
        mutate.subprocess = FakeSubprocess
        # The shards are started by the folder they run in.
        shards = mock.patch.object(sweep_folder, "subprocess", FakeSubprocess)
        shards.start()
        self.addCleanup(shards.stop)

    def tearDown(self):
        for name, value in self.real.items():
            setattr(self.mutate, name, value)
        self.tmp.cleanup()

    def run_it(self, child_codes, expect_shards=True):
        """Run the sweep with EXACTLY as many shards as codes supplied.

        `expect_shards=False` for the one scenario where spawning nothing is
        the correct outcome — a failed copy, where the codes are supplied only
        to prove they go unused.

        The shard count used to come from the host's CPU count, and every
        test here silently inherited it. This one machine spawns eight, so
        `[0, 0, 1, 0, 0, 0, 0, 0]` put a red shard at index 2 and passed; the
        CI runner spawns two, index 2 was never reached, all shards returned
        green and the assertion failed there and only there — for four of
        five nights, with the sweep refusing to run at all as a result.

        Pinning it to `len(child_codes)` makes each test's scenario mean the
        same thing everywhere, and makes the number a property of the test
        rather than of the laptop it was written on.
        """
        import contextlib
        import io
        self.child_codes = child_codes
        self.mutate.worker_count = lambda: len(child_codes)
        # PER CALL, not per test. These accumulated across calls, so a test
        # running two scenarios saw the second one's shards added to the
        # first's — which the check below caught immediately, on its way in.
        self.spawned = []
        self.children = []
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = self.mutate.sweep_in_a_copy()
        # THE SCENARIO ACTUALLY HAPPENED. Without this, a future change to
        # the sharding quietly returns these tests to passing on a count that
        # cannot express what they describe — which is the exact failure being
        # fixed, and it was invisible precisely because everything was green.
        if expect_shards:
            self.assertEqual(
                len(self.spawned), len(child_codes),
                "asked for %d shards and %d ran, so the exit codes past index "
                "%d were never used and this test measured something narrower "
                "than it claims" % (len(child_codes), len(self.spawned),
                                    len(self.spawned) - 1))
        return code, buffer.getvalue()

    def test_EVERY_SHARD_IS_WAITED_ON_BEFORE_A_VERDICT_IS_RETURNED(self):
        """The comment says this; nothing checked it. Returning early leaves
        copies mutating files in the background and reports a result that had
        not finished being measured."""
        self.run_it([0, 0, 0, 0, 0, 0, 0, 0])
        self.assertTrue(self.children, "no shards were started at all")
        self.assertTrue(all(c.waited for c in self.children),
                        "a shard was not waited on")

    def test_ONE_FAILING_SHARD_FAILS_THE_WHOLE_SWEEP(self):
        """The line that carries eight verdicts back to `verify`. If this
        returned 0 regardless, every sweep this project has run would have
        reported success and nothing would have contradicted it."""
        code, _ = self.run_it([0, 0, 1, 0, 0, 0, 0, 0])
        self.assertEqual(code, 1, "a red shard did not fail the sweep")

    def test_an_ALL_GREEN_sweep_returns_zero(self):
        """Paired, so the test above cannot be satisfied by always failing."""
        code, _ = self.run_it([0] * 8)
        self.assertEqual(code, 0)

    def test_a_TWO_SHARD_HOST_still_reports_a_red_shard(self):
        """The machine CI actually is, which nothing here ever ran.

        Every scenario in this class was written with eight codes because
        this laptop has fourteen CPUs and spawns eight shards. The runner
        spawns two. That was not a smaller version of the same test — it was
        a different one, and it had no coverage at all until the nightly
        failed on it four nights running.
        """
        self.assertEqual(self.run_it([0, 1])[0], 1)
        self.assertEqual(self.run_it([0, 0])[0], 0)

    def test_a_SINGLE_SHARD_HOST_still_reports_a_red_shard(self):
        """`worker_count` floors at 1, so a one-CPU host is reachable and the
        aggregation has to survive having nothing to aggregate."""
        self.assertEqual(self.run_it([1])[0], 1)
        self.assertEqual(self.run_it([0])[0], 0)

    def test_each_shard_is_told_WHICH_shard_it_is(self):
        """The share drives `my_share`, and it is also the variable the crash
        ceiling turns on — a worker that did not know its index would take the
        whole list, and eight workers would each sweep everything."""
        self.run_it([0] * 8)
        shares = [env[self.mutate.SHARD] for _, _, env in self.spawned]
        self.assertEqual(sorted(shares),
                         sorted("%d/%d" % (i, len(shares))
                                for i in range(len(shares))))
        self.assertTrue(all(env[self.mutate.IN_COPY] == "1"
                            for _, _, env in self.spawned),
                        "a shard was not told it is running inside a copy")

    def test_each_shard_runs_the_COPY_not_the_live_tree(self):
        """The whole reason this function exists. Other agents run
        bin/llm_chat out of the live tree by absolute path, and a mutation
        applied there is a deliberately broken program in their hands — that
        is how a NameError once reached a neighbouring agent and retired its
        waker."""
        self.run_it([0] * 8)
        for argv, cwd, _ in self.spawned:
            self.assertNotEqual(cwd, self.mutate.ROOT,
                                "a shard ran in the live tree")
            # NOT argv[-1] — the child inherits this process's own sys.argv
            # tail, so under unittest the last element is a test name. The
            # script is the element that ends in mutate.py, and asserting on
            # position rather than on identity is how I wrote it wrong first.
            script = [a for a in argv if a.endswith("mutate.py")]
            self.assertEqual(len(script), 1, "no single script in %r" % (argv,))
            self.assertTrue(script[0].startswith(cwd),
                            "a shard ran a script from outside its own copy")

    def test_a_FAILED_COPY_stops_rather_than_sweeping_a_partial_tree(self):
        """Both copiers failing means there is no tree to measure. Carrying on
        would sweep whatever happened to land, and report a number about it."""
        self.copy_code = 3
        code, said = self.run_it([0] * 8, expect_shards=False)
        self.assertEqual(code, 1)
        self.assertIn("could not copy", said)
        self.assertEqual(self.spawned, [], "shards ran on a failed copy")


class KillerLedgerTest(unittest.TestCase):
    """The ledger that turned a 25-minute gate into a 7-minute one.

    The sweep asks one question per mutation — does anything notice — and it
    answered by running 1827 tests, 223 times, twice per gate. A mutation
    killed by `test_cli.WhoTest.test_x` yesterday is almost certainly killed
    by the same test today, and that test takes 0.06s. Measured on a real
    gate run: 444 of 446 mutations answered by name.

    THE CACHE CAN ONLY COST TIME. A killer that no longer fails escalates to
    the full suite and the entry is rewritten from whatever killed it there;
    a missing or corrupt file is simply absent. Nothing here can produce a
    wrong verdict, which is why none of it is defended harder than this.
    """

    def setUp(self):
        import mutate
        self.mutate = mutate
        self.tmp = tempfile.TemporaryDirectory()
        self.real = {k: os.environ.get(k)
                     for k in (mutate.LIVE_ROOT, mutate.SHARD)}
        os.makedirs(os.path.join(self.tmp.name, "test"), exist_ok=True)
        os.environ[mutate.LIVE_ROOT] = self.tmp.name
        os.environ.pop(mutate.SHARD, None)
        self.addCleanup(self.restore)

    def restore(self):
        for key, value in self.real.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def test_EVERY_WORKER_WRITES_ITS_OWN_FILE(self):
        """Eight shards each learn the killers for a different 28 mutations.
        One shared file means eight writers replacing each other and
        seven-eighths of the run's findings thrown away — the next sweep
        would still run the whole suite for most of them and the cache would
        look like it had not worked."""
        os.environ[self.mutate.SHARD] = "3/8"
        self.mutate.save_killers({"three": ["t.C.test_a"]})
        os.environ[self.mutate.SHARD] = "5/8"
        self.mutate.save_killers({"five": ["t.C.test_b"]})
        os.environ.pop(self.mutate.SHARD, None)
        self.assertEqual(self.mutate.read_killers(),
                         {"three": ["t.C.test_a"], "five": ["t.C.test_b"]})

    def test_a_shard_writes_beside_the_LIVE_tree_not_its_copy(self):
        """A shard runs inside a copy the sweep deletes on the way out, so a
        ledger written beside its own test/ is thrown away with it — the
        speedup would be measured once and never seen again."""
        os.environ[self.mutate.SHARD] = "2/8"
        self.assertEqual(os.path.dirname(self.mutate.killers_path()),
                         os.path.join(self.tmp.name, "test"))
        self.assertTrue(
            self.mutate.killers_path().endswith("killers.2.json"))

    def test_an_unsharded_run_writes_the_plain_name(self):
        self.assertTrue(self.mutate.killers_path().endswith("killers.json"))

    def test_a_CORRUPT_ledger_is_absent_rather_than_fatal(self):
        """Losing it costs one slow sweep. Raising on it costs the gate."""
        with open(os.path.join(self.tmp.name, "test", "killers.7.json"),
                  "w") as f:
            f.write("{not json")
        self.mutate.save_killers({"good": ["t.C.test_a"]})
        self.assertEqual(self.mutate.read_killers(), {"good": ["t.C.test_a"]})

    def test_the_NEWEST_entry_wins_whatever_the_files_are_called(self):
        """Adding a mutation moves later ones to other workers, so an old
        entry and a new one can be in two files."""
        for age, name, killer in ((20, "killers.7.json", "old"),
                                  (10, "killers.0.json", "new")):
            path = os.path.join(self.tmp.name, "test", name)
            with open(path, "w") as f:
                json.dump({"moved": [killer]}, f)
            when = time.time() - age
            os.utime(path, (when, when))
        self.assertEqual(self.mutate.read_killers(), {"moved": ["new"]})

    def test_the_slices_ledgers_become_ONE_for_the_next_night(self):
        real = self.mutate.MUTATIONS
        self.addCleanup(setattr, self.mutate, "MUTATIONS", real)
        self.mutate.MUTATIONS = [(n, "", "", "", "") for n in "abc"]
        paths = [os.path.join(self.tmp.name, n) for n in ("last", "s0", "s1")]
        for path, ledger in zip(paths, ({"a": ["old"], "b": ["kept"],
                                         "gone from the table": ["x"]},
                                        {"a": ["new"]}, {"c": ["c"]})):
            with open(path, "w") as f:
                json.dump(ledger, f)
        out = paths[0]        # written over the ledger it started from
        argv = sys.argv
        self.addCleanup(setattr, sys, "argv", argv)
        sys.argv = ["mutate.py", "--merge-killers", out] + paths + ["missing"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.mutate.main(), 0)
        with open(out) as f:
            self.assertEqual(json.load(f),
                             {"a": ["new"], "b": ["kept"], "c": ["c"]})

    def test_a_ledger_that_is_not_a_MAPPING_is_ignored(self):
        with open(os.path.join(self.tmp.name, "test", "killers.1.json"),
                  "w") as f:
            json.dump(["not", "a", "map"], f)
        self.assertEqual(self.mutate.read_killers(), {})

    def test_a_MISSING_directory_is_not_an_error(self):
        os.environ[self.mutate.LIVE_ROOT] = os.path.join(self.tmp.name, "gone")
        self.assertEqual(self.mutate.read_killers(), {})

    def test_an_UNWRITABLE_ledger_costs_speed_not_the_run(self):
        os.makedirs(os.path.join(self.tmp.name, "test", "killers.json"),
                    exist_ok=True)
        self.mutate.save_killers({"any": ["t.C.test_a"]})
        self.assertEqual(self.mutate.read_killers(), {})

    def test_files_that_are_not_ledgers_are_left_alone(self):
        with open(os.path.join(self.tmp.name, "test", "test_cli.py"),
                  "w") as f:
            f.write("not a ledger")
        self.mutate.save_killers({"good": ["t.C.test_a"]})
        self.assertEqual(self.mutate.read_killers(), {"good": ["t.C.test_a"]})

    def test_note_killers_records_and_says_whether_it_changed(self):
        ledger = {}
        self.assertTrue(self.mutate.note_killers("m", ["a"], ledger))
        self.assertEqual(ledger, {"m": ["a"]})
        self.assertFalse(self.mutate.note_killers("m", ["a"], ledger),
                         "an unchanged entry is not a change")
        self.assertFalse(self.mutate.note_killers("m", [], ledger),
                         "a kill with no named failures teaches nothing")

    def test_FAILING_IDS_are_read_off_the_runners_own_line(self):
        line = self.mutate.FAILED_IDS + '["t.C.test_a", "t.C.test_b"]'
        self.assertEqual(self.mutate.failing_ids("noise\n" + line + "\nmore"),
                         ["t.C.test_a", "t.C.test_b"])

    def test_a_line_that_does_not_parse_names_nobody(self):
        self.assertEqual(
            self.mutate.failing_ids(self.mutate.FAILED_IDS + "{not json"), [])
        self.assertEqual(
            self.mutate.failing_ids(self.mutate.FAILED_IDS + '{"a": 1}'), [])
        self.assertEqual(self.mutate.failing_ids("no such line"), [])
        self.assertEqual(self.mutate.failing_ids(None), [])

    # #53: run.py prints ERRORED-IDS beside FAILED-IDS. Two lines, two
    # readers: the ledger reads only the first, the refusal reads both.

    BOTH = ('noise\nFAILED-IDS: ["t.F.test_failed"]\n'
            'ERRORED-IDS: ["t.E.test_raised"]\nmore')

    def test_ERRORED_IDS_are_read_off_their_own_line(self):
        self.assertEqual(
            self.mutate.failing_ids(self.BOTH, self.mutate.ERRORED_IDS),
            ["t.E.test_raised"])

    def test_the_DEFAULT_still_reads_failures_only(self):
        """The ledger calls failing_ids with no marker. An errored test in
        that answer would be recorded as a killer."""
        self.assertEqual(self.mutate.failing_ids(self.BOTH),
                         ["t.F.test_failed"])

    def test_a_bad_ERRORED_line_names_nobody(self):
        marker = self.mutate.ERRORED_IDS
        self.assertEqual(self.mutate.failing_ids(marker + "{bad", marker), [])
        self.assertEqual(self.mutate.failing_ids("FAILED-IDS: []", marker), [])

    def run_suite_on(self, text, code=1):
        real = self.mutate.subprocess

        class Fake:
            TimeoutExpired = real.TimeoutExpired

            @staticmethod
            def run(argv, **kw):
                return type("R", (), {"stdout": text, "stderr": "",
                                      "returncode": code})()
        self.mutate.subprocess = Fake
        self.addCleanup(lambda: setattr(self.mutate, "subprocess", real))
        return self.mutate.run_suite()

    def test_run_suite_hands_back_ERRORED_ids_APART_from_failures(self):
        """The fourth slot feeds note_killers and the sixth feeds the
        refusal. Merging them either way is a defect: one caches a crash as
        a kill, the other leaves the refusal blind (#53)."""
        got = self.run_suite_on(
            "Ran 3 tests in 1.0s\n\nFAILED (errors=1)\n"
            'FAILED-IDS: []\nERRORED-IDS: ["t.E.test_raised"]\n')
        self.assertEqual(got[2], 1)
        self.assertEqual(got[3], [], "an errored test reached the killer slot")
        self.assertEqual(got[5], ["t.E.test_raised"])

    def test_run_suite_hands_back_WHY_each_red_test_was_red(self):
        """A name alone could not be acted on: the test passed everywhere but
        on the runner, and what it saw there was dropped (#59)."""
        rule = "=" * 70 + "\n"
        line = "-" * 70 + "\n"
        got = self.run_suite_on(
            rule + "FAIL: test_a (t.F.test_a)\nWhat it is about.\n" + line
            + "Traceback (most recent call last):\n  earliest\n  two\n  three\n"
            "AssertionError: 1 != 2 : the listener had gone\n\n"
            + rule + "ERROR: test_b (t.E.test_b)\n" + line
            + "Traceback (most recent call last):\nKeyError: 'x'\n\n"
            + line + "Ran 3 tests in 1.0s\n\nFAILED (failures=1, errors=1)\n"
            'FAILED-IDS: ["t.F.test_a"]\nERRORED-IDS: ["t.E.test_b"]\n')
        self.assertEqual(len(got.reasons), 2, got.reasons)
        self.assertIn("the listener had gone", got.reasons[0])
        self.assertNotIn("earliest", got.reasons[0], "only the end of it")
        self.assertIn("KeyError: 'x'", got.reasons[1])
        said = self.mutate.red_suite_refusal(got)
        self.assertIn("the listener had gone", said)
        self.assertIn("KeyError: 'x'", said)

    def test_a_HUNG_suite_has_six_slots_too(self):
        real = self.mutate.subprocess

        class Slow:
            TimeoutExpired = real.TimeoutExpired

            @staticmethod
            def run(argv, **kw):
                raise real.TimeoutExpired(argv, 1)
        self.mutate.subprocess = Slow
        self.addCleanup(lambda: setattr(self.mutate, "subprocess", real))
        got = self.mutate.run_suite()
        self.assertIsNone(got[0])
        self.assertEqual(got[5], [])

    def test_run_py_PRINTS_both_lines_and_keeps_them_apart(self):
        """The producer end of the same contract. A result with one failure
        and one error: FAILED-IDS must name only the failure, ERRORED-IDS
        only the error."""
        class T:
            def __init__(self, name):
                self.name = name

            def id(self):
                return self.name

        result = type("Result", (), {
            "failures": [(T("t.F.test_failed"), "trace")],
            "errors": [(T("t.E.test_raised"), "trace")]})()
        lines = gate.named_results(result)
        self.assertEqual(self.mutate.failing_ids("\n".join(lines)),
                         ["t.F.test_failed"])
        self.assertEqual(self.mutate.failing_ids("\n".join(lines),
                                                 self.mutate.ERRORED_IDS),
                         ["t.E.test_raised"])


class AskTheKillersTest(unittest.TestCase):
    """Does asking the named killers give the right answer in BOTH
    directions? A cache checked only where it says yes is a cache nobody has
    checked."""

    def setUp(self):
        import mutate
        self.mutate = mutate

    def answer(self, text, code=1):
        real = self.mutate.subprocess

        class Fake:
            TimeoutExpired = real.TimeoutExpired

            @staticmethod
            def run(argv, **kw):
                return type("R", (), {"stdout": text, "stderr": "",
                                      "returncode": code})()
        self.mutate.subprocess = Fake
        self.addCleanup(lambda: setattr(self.mutate, "subprocess", real))

    def test_a_killer_that_FAILED_is_a_measurement(self):
        self.answer("FAILED (failures=1)")
        self.assertTrue(self.mutate.ask_the_killers("m", ["t.C.test_a"]))

    def test_a_killer_that_ERRORED_is_not(self):
        """The crash-versus-kill distinction this whole file is built on. A
        test that blew up on the way to its assertion measured nothing, and
        recording it as a killer would make the next sweep trust a reading
        that never happened."""
        self.answer("FAILED (errors=1)")
        self.assertFalse(self.mutate.ask_the_killers("m", ["t.C.test_a"]))

    def ask_run(self, *ids):
        """`run.py --ask`, for real, on a file of tests of its own."""
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "asked.py"), "w") as f:
                f.write("import unittest\n"
                        "class C(unittest.TestCase):\n"
                        "    def test_a_passes(self): pass\n"
                        "    def test_b_fails(self): self.fail()\n"
                        "    def test_c_never(self): print('RAN ON')\n")
            done = subprocess.run(
                [sys.executable, os.path.join(
                    os.path.dirname(os.path.abspath(__file__)), "run.py"),
                 "--ask"] + ["asked.C." + i for i in ids],
                capture_output=True, text=True,
                env=dict(os.environ, PYTHONPATH=tmp))
        return done.returncode, done.stdout + done.stderr

    def test_the_question_STOPS_at_the_first_failure(self):
        code, said = self.ask_run("test_a_passes", "test_b_fails",
                                  "test_c_never")
        self.assertEqual(code, 1, said)
        self.assertIn("FAILED (failures=1)", said)
        self.assertNotIn("RAN ON", said)

    def test_the_question_can_be_answered_NO(self):
        code, said = self.ask_run("test_a_passes", "test_c_never")
        self.assertEqual(code, 0, said)
        self.assertIn("RAN ON", said)

    def test_a_killer_that_is_GONE_errors_and_never_fails(self):
        code, said = self.ask_run("test_renamed")
        self.assertEqual(self.mutate.VERDICT.findall(said), [("errors", "1")])

    def test_the_SLOW_killers_are_asked_last(self):
        asked = []
        real = self.mutate.subprocess.run
        self.addCleanup(setattr, self.mutate.subprocess, "run", real)
        self.mutate.subprocess.run = lambda argv, **kw: asked.append(argv) or \
            type("R", (), {"stdout": "OK", "stderr": ""})()
        self.mutate.ask_the_killers("m", ["conformance.test_a.C.t",
                                          "test_z.C.t"])
        self.assertEqual(asked[0][-3:], ["--ask", "test_z.C.t",
                                         "conformance.test_a.C.t"])

    def test_a_killer_that_now_PASSES_sends_us_to_the_full_suite(self):
        self.answer("OK", code=0)
        self.assertFalse(self.mutate.ask_the_killers("m", ["t.C.test_a"]))

    def test_NO_KNOWN_KILLERS_asks_nothing_at_all(self):
        ran = []

        class Fake:
            TimeoutExpired = self.mutate.subprocess.TimeoutExpired

            @staticmethod
            def run(argv, **kw):
                ran.append(argv)
                return type("R", (), {"stdout": "", "stderr": "",
                                      "returncode": 0})()
        real = self.mutate.subprocess
        self.mutate.subprocess = Fake
        self.addCleanup(lambda: setattr(self.mutate, "subprocess", real))
        self.assertFalse(self.mutate.ask_the_killers("m", []))
        self.assertFalse(self.mutate.ask_the_killers("m", None))
        self.assertEqual(ran, [], "it spawned a process to ask about nothing")

    def test_a_killer_run_that_HUNG_falls_back_rather_than_deciding(self):
        real = self.mutate.subprocess

        class Slow:
            TimeoutExpired = real.TimeoutExpired

            @staticmethod
            def run(argv, **kw):
                raise real.TimeoutExpired(argv, 1)
        self.mutate.subprocess = Slow
        self.addCleanup(lambda: setattr(self.mutate, "subprocess", real))
        self.assertFalse(self.mutate.ask_the_killers("m", ["t.C.test_a"]))

    def test_a_killer_run_that_could_not_START_falls_back(self):
        real = self.mutate.subprocess

        class Broken:
            TimeoutExpired = real.TimeoutExpired

            @staticmethod
            def run(argv, **kw):
                raise OSError("no interpreter")
        self.mutate.subprocess = Broken
        self.addCleanup(lambda: setattr(self.mutate, "subprocess", real))
        self.assertFalse(self.mutate.ask_the_killers("m", ["t.C.test_a"]))


class AccountingClosesTest(unittest.TestCase):
    """The published sum must equal its own left side, and both must equal the
    candidate count.

    This line has been wrong twice, each time for a different reason and each
    time while looking right. First `swept` was not intersected with the
    denominator: `115 + 222 = 337` printed as `= 293`. That was fixed by
    intersecting — and it still read `125 + 225 + 0 = 303`, whose left side is
    350, because the two sets OVERLAP: 47 candidates are swept AND carry a
    NOT_SWEPT reason.

    Both versions printed a sum computed from the denominator rather than
    from the terms, so the displayed equals sign was decorative. It could
    never disagree with itself, which is the only thing that would have shown
    either bug. This reads the line the tool actually prints and does the
    addition, against the REAL candidate set rather than a fixture — a
    fixture here would only pin whatever grouping I happened to write.
    """

    def test_the_three_groups_PARTITION_the_candidate_set(self):
        import io
        import contextlib
        import re
        import mutate
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            failed = mutate.report_unaccounted()
        said = buffer.getvalue()
        found = re.search(r"candidates (\d+) .*?\((\d+) \+ (\d+) \+ (\d+) = "
                          r"(\d+)\)", said, re.S)
        self.assertIsNotNone(found, "no accounting line in:\n%s" % said)
        total, a, b, c, printed = (int(g) for g in found.groups())
        self.assertEqual(a + b + c, printed,
                         "the printed sum is not the sum of its own terms")
        self.assertEqual(printed, total,
                         "the groups do not add up to the candidate set")
        self.assertFalse(failed, "the real tree has unaccounted candidates")

    # THE CLOSURE CHECK ITSELF IS NOT TESTED HERE, deliberately, and this note
    # is the reason rather than an omission.
    #
    # As written the three terms are a partition of the candidate set by
    # construction — swept, excluded-minus-swept, and neither — so no stubbing
    # of `candidates` or `swept_functions` can make them disagree. Any test
    # that appeared to check the failure branch would be asserting a value it
    # had arranged, which is how the two bugs above survived in the first
    # place: a sum computed from the denominator can never contradict itself.
    #
    # It fires on exactly one thing: someone editing the terms so they overlap
    # again, which is what happened twice. That is measured by the mutation
    # `the accounting line's terms are DISJOINT`, which reverts the middle
    # term to the overlapping form and must turn this suite red. The mutation
    # is the test. Writing a second, stubbed one would add a green light
    # without adding a check.


class QualifiedKeyTest(unittest.TestCase):
    """A candidate is keyed by its QUALIFIED name, never its bare one.

    Keyed `file:name`, every same-named def in one file was one dict entry:
    the last one walked kept the span and the rest vanished from the
    denominator, so `get` in four classes was one candidate, and sweeping or
    excusing it said something about whichever came last. Measured on this
    tree: 667 keys over 705 defs, 38 hidden. Nothing reported them, because a
    def that is not in the candidate set cannot be unaccounted.
    """

    SOURCE = ('def get():\n'
              '    return 0\n'
              '\n'
              'class A:\n'
              '    def get(self):\n'
              '        return 1\n'
              '\n'
              'class B:\n'
              '    def get(self):\n'
              '        """doc."""\n'
              '        return 2\n'
              '\n'
              'def outer():\n'
              '    def get():\n'
              '        return 3\n'
              '    class Inner:\n'
              '        def get(self):\n'
              '            return 4\n'
              '    return get\n')

    def setUp(self):
        import mutate
        self.mutate = mutate
        self.tmp = tempfile.TemporaryDirectory()
        with open(os.path.join(self.tmp.name, "prog.py"), "w") as f:
            f.write(self.SOURCE)
        real_root, real_gate_root = mutate.ROOT, gate.ROOT
        real_sources = mutate.discover_sources
        mutate.ROOT = gate.ROOT = self.tmp.name
        mutate.discover_sources = lambda: ["prog.py"]

        def restore():
            mutate.ROOT, gate.ROOT = real_root, real_gate_root
            mutate.discover_sources = real_sources
            self.tmp.cleanup()
        self.addCleanup(restore)

    EXPECTED = {"prog.py:get": (1, 2), "prog.py:outer": (13, 19),
                "prog.py:A.get": (5, 6), "prog.py:B.get": (9, 11),
                "prog.py:outer.get": (14, 15),
                "prog.py:outer.Inner.get": (17, 18)}

    def test_same_named_defs_in_one_file_are_separate_candidates(self):
        self.assertEqual(self.mutate.candidates(), self.EXPECTED)

    def test_a_mutation_in_one_method_sweeps_that_method_only(self):
        """The harm, not the bookkeeping: with one key for all four, a
        mutation in B.get would read as covering whichever `get` came last."""
        real = self.mutate.MUTATIONS
        self.mutate.MUTATIONS = [("m", "prog.py", "return 2", "return 9", "w")]
        self.addCleanup(lambda: setattr(self.mutate, "MUTATIONS", real))
        self.assertEqual(self.mutate.swept_functions(), {"prog.py:B.get"})

    def test_the_inert_check_uses_the_same_keys_as_the_candidates(self):
        """Two key schemes for one set would let an exclusion name a def in
        one and be silently skipped by the other as 'not a function'."""
        self.assertEqual(set(gate.body_spans("prog.py")), set(self.EXPECTED))
        self.assertEqual(gate.body_spans("prog.py")["prog.py:B.get"], (11, 11))


class NotSweptLiteralTest(unittest.TestCase):
    """NOT_SWEPT is a dict literal, and a key written twice in a literal is
    not an error: the second reason silently replaces the first. That is the
    same defect as bare-name keys one level up — one entry hiding another —
    and it was in the tree twice when this was written."""

    def test_no_key_is_written_twice(self):
        import ast
        import collections
        import mutate
        with open(mutate.__file__) as f:
            tree = ast.parse(f.read())
        (literal,) = [node.value for node in ast.walk(tree)
                      if isinstance(node, ast.Assign)
                      and getattr(node.targets[0], "id", None) == "NOT_SWEPT"]
        keys = collections.Counter(k.value for k in literal.keys)
        self.assertEqual([k for k, n in keys.items() if n > 1], [])

    def test_every_key_in_a_measured_file_names_a_candidate(self):
        """A key left behind by a rename excuses nothing and reads as a
        decision. Keys for files outside the measured set (the gate's own
        files in test/) are the inert check's, not this one's."""
        import mutate
        measured = set(mutate.discover_sources())
        everything = set(mutate.candidates())
        stale = sorted(k for k in mutate.NOT_SWEPT
                       if k.rsplit(":", 1)[0] in measured
                       and k not in everything)
        self.assertEqual(stale, [])


class CrashCeilingTest(unittest.TestCase):
    """The ceiling must fire IN A SHARD, because a shard is the only thing
    that ever evaluates it.

    It was written `if crashed and not share:`. `sweep_in_a_copy` sets SHARD
    on all eight workers, so in production `share` is always truthy and the
    ceiling never ran. Nothing noticed for as long as it was that way: the
    line had 100% coverage — from these tests, which reached it precisely
    because they did NOT set SHARD — and `verify` printed `all owed checks
    passed ✓` over a report naming a CRASHED mutation.

    So every case here is exercised at BOTH values of `share`. A test that
    only passes the unsharded value re-creates the exact blindness, and would
    look identical in the coverage table.
    """

    def setUp(self):
        import mutate
        self.mutate = mutate
        self.crash = [("some behaviour", "1 test(s) ERRORED and none FAILED")]
        # report_unaccounted reads the real MUTATIONS list against the real
        # tree and is a whole-list property; this test is about the verdict,
        # so it is pinned rather than exercised.
        self.real_unaccounted = mutate.report_unaccounted
        mutate.report_unaccounted = lambda: False
        self.addCleanup(
            lambda: setattr(mutate, "report_unaccounted",
                            self.real_unaccounted))

    def code(self, crashed, survivors, share):
        import io
        import contextlib
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            got = self.mutate.sweep_exit_code(crashed, survivors, share)
        return got, buffer.getvalue()

    SHARES = (None, "0/8", "3/8")

    def test_a_CRASH_OVER_THE_CEILING_FAILS_IN_EVERY_SHARD(self):
        """The regression, stated as the thing that was false: a worker with
        SHARD set returned 0 while naming a mutation nothing measured."""
        self.assertEqual(self.mutate.CRASHED_CEILING, 0,
                         "this test assumes the ceiling is zero; a sharded "
                         "count cannot be compared against a higher one")
        for share in self.SHARES:
            got, said = self.code(self.crash, [], share)
            self.assertEqual(got, 1, "share=%r let a crash pass" % share)
            self.assertIn("ceiling", said)

    def test_it_does_not_ALSO_claim_everything_was_caught(self):
        """The summary that contradicted the report six lines above it, and
        the reason there is no separate guard for it.

        My first fix was a second branch here, so the sentence could not print
        beside a crash. The mutation reverting that branch SURVIVED — and the
        reason is the point: at CRASHED_CEILING = 0 the ceiling returns before
        control ever reaches the summary, so the branch was unreachable and
        this assertion passed without exercising anything. It holds now
        because of the early return above, which the ceiling test covers.

        Deleted rather than kept, because an unreachable guard reads as a
        defended one. The condition under which it would be needed is written
        beside CRASHED_CEILING, where someone would change it.
        """
        for share in self.SHARES:
            got, said = self.code(self.crash, [], share)
            self.assertEqual(got, 1)
            self.assertNotIn("Every reverted fix", said,
                             "share=%r claimed a clean sweep" % share)
            self.assertIn("CRASHED", said,
                          "share=%r did not name what crashed" % share)

    def test_a_CLEAN_share_still_passes(self):
        """The other direction, and the reason the fix is not just `return 1`
        wherever `crashed` is truthy: eight workers each have to be able to
        report success, and only shard 0 owns the accounting."""
        for share in self.SHARES:
            got, said = self.code([], [], share)
            self.assertEqual(got, 0, "share=%r failed a clean sweep" % share)
            self.assertIn("Every reverted fix", said)

    def test_a_SURVIVOR_fails_in_every_shard_too(self):
        """Unlike the ceiling this one was always right, and it is pinned here
        because it sits in the same function and would be easy to lose while
        moving the crash rule around it."""
        for share in self.SHARES:
            got, _ = self.code([], [("a behaviour", "green")], share)
            self.assertEqual(got, 1, "share=%r let a survivor pass" % share)

    def test_only_shard_ZERO_owns_the_whole_list_accounting(self):
        """Eight identical reports of the same set is eight chances to read a
        repeat as a confirmation."""
        seen = []
        self.mutate.report_unaccounted = lambda: seen.append(True) or False
        self.code([], [], "3/8")
        self.assertEqual(seen, [], "a non-zero shard re-ran the accounting")
        self.code([], [], "0/8")
        self.code([], [], None)
        self.assertEqual(len(seen), 2,
                         "shard 0 and the unsharded run must both account")


class DirectRunTest(unittest.TestCase):
    def test_a_test_file_run_directly_runs_ALL_of_its_tests(self):
        """`unittest.main()` never returns, so a class below it does not exist
        yet when the file is run by hand. test_slack.py said OK after 30 of
        its 108 tests, and a mutation it catches read as SURVIVED."""
        here = os.path.dirname(os.path.abspath(__file__))
        early = []
        for folder, _, names in os.walk(here):
            for name in names:
                if not (name.startswith("test_") and name.endswith(".py")):
                    continue
                with open(os.path.join(folder, name)) as f:
                    source = f.read()
                _, main, after = source.partition(
                    '\nif __name__ == "__main__":')
                if main and "\nclass " in after:
                    early.append(name)
        self.assertEqual(sorted(early), [])


class OwnMachineTest(unittest.TestCase):
    def test_a_test_file_run_directly_leaves_the_REAL_machine(self):
        """A file run by hand never passes through run.py. It read the real
        bridge records and wrote `--once` records into the real store."""
        inherited = {"CLAUDE_CODE_SESSION_ID": "real",
                     "CLAUDE_CODE_MESSAGING_SOCKET": "/real/socket",
                     "CLAUDE_CODE_MESSAGING_TOKEN": "real",
                     "CLAUDE_PROJECT_DIR": "/real/project",
                     "LLM_CHAT_STORE": "/real/store"}
        done = subprocess.run(
            [sys.executable, "-c", "import support, os, json; print(json.dumps"
             "({k: os.environ.get(k) for k in %r}))" % sorted(inherited)],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            env=dict(os.environ, **inherited), capture_output=True, text=True)
        seen = json.loads(done.stdout)
        for name, value in inherited.items():
            self.assertNotEqual(seen[name], value, name)
        self.assertTrue(seen["LLM_CHAT_STORE"].startswith(
            seen["CLAUDE_PROJECT_DIR"]))


if __name__ == "__main__":
    unittest.main()
