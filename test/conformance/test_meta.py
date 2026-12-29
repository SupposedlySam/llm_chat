"""The suite's own rules, checked rather than remembered.

1. THE RULE. No file in this package reaches into the implementation: every
   import is the standard library or this package, nothing executes code it
   loaded by path, nothing names `bin/`, `triggers/` or `hub/` except the one
   default in harness.py, and only harness.py starts a process.
2. THE IDS. Every test names the behavior IDs it proves; every named ID exists
   in docs/behaviors.md; every ID marked covered there has a test, and an ID a
   test proves is not marked "not yet covered" or "implementation". An
   implementation row (one another llm_chat may do otherwise unnoticed) names
   the in-process test/test_*.py that guards it, and that file exists.
3. THE SETTING. LLM_CHAT_CONFORMANCE_EXE is what the harness runs.
"""
import ast
import os
import re
import subprocess
import sys
import sysconfig
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
BEHAVIORS = os.path.join(ROOT, "docs", "behaviors.md")

IMPLEMENTATION = ("bin", "triggers", "hub")
# Calls that run code loaded at run time, the ways round an import check.
DYNAMIC_CALLS = {"exec", "eval", "compile", "__import__", "execfile"}
DYNAMIC_NAMES = {"importlib", "runpy", "imp", "SourceFileLoader",
                 "spec_from_file_location", "module_from_spec", "load_source",
                 "zipimport", "pkgutil"}
# Where this package may name the implementation's directories: the one
# default, and this checker's own list of what to look for.
ALLOWED_LITERALS = {("harness.py", "DEFAULT_EXE"),
                    ("test_meta.py", "IMPLEMENTATION")}
# The modules that may start a process: the harness, through exe(); the fake
# host, which runs the hook commands `setup` registered and ends the listeners
# they leave (only ones it proves it started); the MCP client, which runs the
# executable's sibling server; the bridge runner, which starts and stops the
# executable's two bridge siblings under a leash and runs their CLI calls from
# a copy; and this checker, which runs
# the harness itself (never the executable) to test the setting.
PROCESS_OK = {"harness.py", "host.py", "mcp.py", "bridges.py", "test_meta.py"}
# A delivery test finds the hooks by the event `setup` registered them for,
# never by the name of the script: these names may appear in no test file.
HOOK_SCRIPTS = ("llm-chat-deliver", "llm-chat-wake")
PROCESS_MODULES = {"subprocess", "multiprocessing", "pty"}
PROCESS_CALLS = {"system", "popen", "execv", "execve", "execvp", "spawnv",
                 "spawnl", "posix_spawn", "fork"}


def stdlib_names():
    """The standard library's top-level module names. Python 3.10 lists
    them; before that, they are what sits in the stdlib directory."""
    if hasattr(sys, "stdlib_module_names"):
        return set(sys.stdlib_module_names)
    lib = sysconfig.get_paths()["stdlib"]
    names = set(sys.builtin_module_names)
    for entry in os.listdir(lib):
        stem = entry.split(".")[0]
        if entry.endswith(".py") or os.path.isfile(os.path.join(lib, entry, "__init__.py")):
            names.add(stem)
    dynload = os.path.join(lib, "lib-dynload")
    if os.path.isdir(dynload):
        names |= {entry.split(".")[0] for entry in os.listdir(dynload)}
    return names - {"site-packages"}


def package_files():
    return sorted(name for name in os.listdir(HERE) if name.endswith(".py"))


def violations(name, source):
    """Every way `source` (the file `name`) breaks THE RULE, as strings."""
    found = []
    tree = ast.parse(source, name)
    allowed_nodes = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and (name, t.id) in ALLOWED_LITERALS
                        for t in node.targets)):
            allowed_nodes |= {id(n) for n in ast.walk(node)}
    stdlib = stdlib_names()
    for node in ast.walk(tree):
        where = "%s:%s" % (name, getattr(node, "lineno", "?"))
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in stdlib:
                    found.append("%s imports %s" % (where, alias.name))
                if top in DYNAMIC_NAMES:
                    found.append("%s uses %s" % (where, top))
                if top in PROCESS_MODULES and name not in PROCESS_OK:
                    found.append("%s starts processes outside harness.py" % where)
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            if node.level == 0 and top not in stdlib:
                found.append("%s imports from %s" % (where, node.module))
            if top in DYNAMIC_NAMES:
                found.append("%s uses %s" % (where, top))
            if node.level == 0 and top in PROCESS_MODULES and name not in PROCESS_OK:
                found.append("%s starts processes outside harness.py" % where)
            for alias in node.names:
                if alias.name in DYNAMIC_NAMES:
                    found.append("%s imports %s" % (where, alias.name))
        elif isinstance(node, ast.Call):
            func = node.func
            called = (func.id if isinstance(func, ast.Name)
                      else func.attr if isinstance(func, ast.Attribute) else None)
            # `compile` only as the builtin: re.compile is not a loader.
            if called in DYNAMIC_CALLS and (isinstance(func, ast.Name)
                                            or called != "compile"):
                found.append("%s calls %s" % (where, called))
            if called in PROCESS_CALLS and name not in PROCESS_OK:
                found.append("%s calls %s" % (where, called))
        elif isinstance(node, ast.Name) and node.id in DYNAMIC_NAMES:
            found.append("%s uses %s" % (where, node.id))
        elif isinstance(node, ast.Attribute):
            if node.attr in DYNAMIC_NAMES:
                found.append("%s uses %s" % (where, node.attr))
            if (node.attr == "path" and isinstance(node.value, ast.Name)
                    and node.value.id == "sys"):
                found.append("%s touches sys.path" % where)
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in allowed_nodes and names_implementation(node.value)):
            found.append("%s names the implementation: %r" % (where, node.value))
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and name.startswith("test_") and name != "test_meta.py"
                and any(h in node.value for h in HOOK_SCRIPTS)):
            found.append("%s names a hook script: %r" % (where, node.value))
    return found


def names_implementation(text):
    """True for a literal that is, or is a path into, bin/ triggers/ hub/."""
    for part in IMPLEMENTATION:
        if text == part or text.startswith(part + "/") or text.startswith(part + os.sep):
            return True
        if (os.sep + part + os.sep) in text and ROOT in text:
            return True
    return False


# ── behavior IDs ────────────────────────────────────────────────────────────

ROW = re.compile(r"^\|\s*`?([A-Z]+-\d+[a-z]?)`?\s*\|.*\|\s*([a-z ]+?)\s*\|\s*$")
STATUSES = {"covered", "not yet covered", "questionable", "implementation"}
# An implementation row names the in-process test that guards it, by path.
IN_PROCESS_TEST = re.compile(r"\btest/test_\w+\.py\b")


def documented():
    """{id: status} from the tables in docs/behaviors.md."""
    return {i: [s for s, _ in rows] for i, rows in documented_rows().items()}


def documented_rows():
    """{id: [(status, whole row)]} from the tables in docs/behaviors.md."""
    table = {}
    with open(BEHAVIORS) as f:
        for line in f:
            match = ROW.match(line.rstrip("\n"))
            if match:
                table.setdefault(match.group(1), []).append(
                    (match.group(2), line.rstrip("\n")))
    return table


def unguarded_implementation_rows(table):
    """The implementation rows whose text names no test/test_*.py that exists:
    such a row is judged by nobody, here or in-process."""
    bad = []
    for i, rows in table.items():
        status, text = rows[0]
        if status != "implementation":
            continue
        named = IN_PROCESS_TEST.findall(text)
        if not named or not all(os.path.exists(os.path.join(ROOT, n)) for n in named):
            bad.append(i)
    return sorted(bad)


def proved():
    """{id: [test]} from every @proves(...) in this package, and the tests
    that name none."""
    ids, bare = {}, []
    for name in package_files():
        if not name.startswith("test_") or name == "test_meta.py":
            continue
        with open(os.path.join(HERE, name)) as f:
            tree = ast.parse(f.read(), name)
        for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
            for fn in cls.body:
                if not (isinstance(fn, ast.FunctionDef) and fn.name.startswith("test")):
                    continue
                named = []
                for deco in fn.decorator_list:
                    if (isinstance(deco, ast.Call) and isinstance(deco.func, ast.Name)
                            and deco.func.id == "proves"):
                        named += [a.value for a in deco.args
                                  if isinstance(a, ast.Constant)]
                label = "%s:%s.%s" % (name, cls.name, fn.name)
                if not named:
                    bare.append(label)
                for behavior in named:
                    ids.setdefault(behavior, []).append(label)
    return ids, bare


class RuleTest(unittest.TestCase):
    def test_no_file_in_the_package_reaches_into_the_implementation(self):
        found = []
        for name in package_files():
            with open(os.path.join(HERE, name)) as f:
                found += violations(name, f.read())
        self.assertEqual(found, [])

    def test_the_rule_check_catches_each_way_round_it(self):
        # A guard that cannot fire is not a guard: each of these must be seen.
        broken = {
            "import support": "imports support",
            "from bin import llm_chat": "imports from bin",
            "import importlib": "uses importlib",
            "from importlib.machinery import SourceFileLoader": "imports SourceFileLoader",
            "exec(open('x').read())": "calls exec",
            "__import__('llm_chat')": "calls __import__",
            "import runpy": "uses runpy",
            "import sys\nsys.path.insert(0, 'x')": "touches sys.path",
            "p = 'bin/llm_chat'": "names the implementation",
            "p = os.path.join(ROOT, 'triggers')": "names the implementation",
            "p = 'hub'": "names the implementation",
            "import subprocess": "starts processes outside harness.py",
            "import os\nos.system('x')": "calls system",
            "cmd = '/x/llm-chat-wake --inbox'": "names a hook script",
        }
        for source, expected in broken.items():
            with self.subTest(source=source):
                found = violations("test_x.py", source)
                self.assertTrue(any(expected in v for v in found), found)
        # ...and the one allowed literal is allowed only where it lives.
        allowed = "DEFAULT_EXE = os.path.join(ROOT, 'bin', 'llm_chat')"
        self.assertEqual(violations("harness.py", allowed), [])
        self.assertNotEqual(violations("test_x.py", allowed), [])
        # A system path that merely contains /bin is not the implementation.
        self.assertEqual(violations("harness.py", "PATH = ':/usr/bin:/bin'"), [])


class IdTest(unittest.TestCase):
    def test_every_documented_id_is_unique_with_a_known_status(self):
        table = documented()
        self.assertGreater(len(table), 50, "docs/behaviors.md has too few rows")
        dupes = sorted(i for i, s in table.items() if len(s) > 1)
        self.assertEqual(dupes, [], "IDs listed twice")
        unknown = sorted("%s: %s" % (i, s[0]) for i, s in table.items()
                         if s[0] not in STATUSES)
        self.assertEqual(unknown, [])

    def test_every_test_names_the_behavior_it_proves(self):
        _, bare = proved()
        self.assertEqual(bare, [])

    def test_every_named_id_is_documented(self):
        ids, _ = proved()
        missing = sorted(i for i in ids if i not in documented())
        self.assertEqual(missing, [], "tests name IDs docs/behaviors.md lacks")

    def test_every_covered_id_has_a_test(self):
        ids, _ = proved()
        table = documented()
        untested = sorted(i for i, s in table.items()
                          if s[0] == "covered" and i not in ids)
        self.assertEqual(untested, [], "marked covered, but no test proves it")

    def test_an_id_with_a_test_is_not_marked_not_yet_covered(self):
        ids, _ = proved()
        table = documented()
        stale = sorted(i for i in ids if table.get(i, [""])[0] == "not yet covered")
        self.assertEqual(stale, [])

    def test_an_id_with_a_test_is_not_marked_implementation(self):
        # A row another llm_chat may do otherwise cannot also be one this
        # suite holds every implementation to.
        ids, _ = proved()
        table = documented()
        both = sorted(i for i in ids if table.get(i, [""])[0] == "implementation")
        self.assertEqual(both, [])

    def test_every_implementation_row_names_its_in_process_test(self):
        self.assertEqual(unguarded_implementation_rows(documented_rows()), [])
        # The check itself can fail: a row naming no file, and one naming a
        # file that is not there.
        fake = {"ACME-001": [("implementation", "| ACME-001 | bob | | implementation |")],
                "ACME-002": [("implementation",
                              "| ACME-002 | test/test_acme_bob.py | | implementation |")],
                "ACME-003": [("covered", "| ACME-003 | bob | | covered |")]}
        self.assertEqual(unguarded_implementation_rows(fake), ["ACME-001", "ACME-002"])


class NotJudgedTest(unittest.TestCase):
    def test_rows_whose_only_tests_skipped_are_named_in_the_summary(self):
        from .parallel import NOT_JUDGED, not_judged

        class Fake:
            """A test whose method carries @proves(*ids), as harness sets."""
            def __init__(self, *ids):
                def test_x():
                    pass
                test_x.proves = ids
                self._testMethodName, self.test_x = "test_x", test_x

        reason = NOT_JUDGED + ": /etc/claude-code/managed-settings.json exists"
        runs = [(Fake("WAKE-001", "DELIV-001"), [("addSkip", (None, reason))]),
                (Fake("DELIV-001"), [("addSuccess", (None,))]),
                (Fake("OWED-002"), [("addSkip", (None, "other reason"))])]
        report = not_judged(runs)
        self.assertIn("WAKE-001", report)
        self.assertIn("managed-settings.json", report)
        self.assertNotIn("DELIV-001", report)   # another test judged it
        self.assertNotIn("OWED-002", report)    # an ordinary skip
        self.assertEqual(not_judged(runs[1:]), "")


class ReplayTest(unittest.TestCase):
    def test_each_cases_time_reaches_the_real_result(self):
        """A slowest-tests table is how a case near its deadline shows."""
        from .parallel import ParallelSuite

        class Case(unittest.TestCase):
            def test_a(self):
                pass

            def test_b(self):
                pass

        result = unittest.TestResult()
        ParallelSuite([Case("test_a"), Case("test_b")]).run(result)
        self.assertEqual(sorted(name for name, _ in result.collectedDurations),
                         sorted(str(Case(m)) for m in ("test_a", "test_b")))


class SettingTest(unittest.TestCase):
    def test_the_harness_runs_what_the_one_setting_names(self):
        env = dict(os.environ, LLM_CHAT_CONFORMANCE_EXE="/nowhere/llm_chat-x")
        done = subprocess.run(
            [sys.executable, "-m", "conformance.harness"],
            cwd=os.path.dirname(HERE), env=env, capture_output=True,
            text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("judging /nowhere/llm_chat-x", done.stdout)


def leash_case():
    from .bridges import BridgeCase, Leash, group_alive, wait_until

    class LeashTest(BridgeCase):
        """A bridge's whole process group ends with the pipe that leashes it:
        closed by teardown, or closed by the kernel when the runner dies."""

        def started(self, held=False):
            fake = self.slack()
            self.human_room(fake)
            if held:
                return self.a.start_held("llm-chat-slack", agent="bob")
            leash = self.start_slack()
            self.assertTrue(group_alive(leash.pgid))
            return leash

        def test_closing_the_pipe_ends_the_bridges_group(self):
            leash = self.started()
            self.assertTrue(leash.release(),
                            "the group outlived its closed pipe")
            self.assertFalse(group_alive(leash.pgid))

        def test_a_runner_killed_outright_takes_the_bridge_with_it(self):
            runner, pgid = self.started(held=True)
            self.assertTrue(group_alive(pgid))
            runner.kill()
            wait_until(lambda: not group_alive(pgid),
                       what="the bridge's group to end with its runner")

        def test_the_supervisor_ends_cleanly_when_its_bridge_ends_first(self):
            # Its own exit, not the bridge's: an abort here is invisible to
            # every other case and puts up a crash dialog on macOS.
            leash = Leash([sys.executable, "-c", "raise SystemExit(7)"],
                          dict(os.environ), self.sandbox,
                          os.path.join(self.sandbox, "leash.log"))
            try:
                self.assertEqual(leash.wait_exit(), 7)
                self.assertEqual(leash.supervisor.wait(20), 0)
            finally:
                leash.release()

    return LeashTest


LeashTest = leash_case()


class StrayTest(unittest.TestCase):
    """What `test_bridge_isolation` calls a write into this checkout."""

    def test_a_real_bridge_saving_its_own_marks_is_not_a_stray(self):
        from .test_bridge_isolation import strays
        before = {"bridge-state.json": b'{"ops": {"up": 1}}'}
        for after, found in (
                ({"bridge-state.json": b'{"ops": {"up": 2}}'}, []),
                ({"bridge-state.json": b'{"acme-desk": {"up": 2}}'},
                 ["bridge-state.json"]),
                (dict(before, **{"slack-claimed.json": b"{}"}),
                 ["slack-claimed.json"])):
            with self.subTest(after=after):
                self.assertEqual(strays(before, after, ("acme-desk",)),
                                 found)


if __name__ == "__main__":
    unittest.main()
