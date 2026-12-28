"""`llm_chat version`: what is installed, machine-readably.

Asked for by showrunner-code-owner (2026-11-12): SRCode shows, per agent,
whether its tools are current and sends a stock "upgrade" message. Nothing
answered "which llm_chat is this repo on": a clone knows its commit through
git, a lamp copy through `.lamp-wish.json`, and neither was reported.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import load  # noqa: E402

cli = load("llm_chat")


class TreeCase(unittest.TestCase):
    """An empty directory, and git in it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tree = self.tmp.name

    def git(self, *args):
        subprocess.run(["git", "-C", self.tree] + list(args), check=True,
                       capture_output=True,
                       env=dict(os.environ, GIT_AUTHOR_NAME="t",
                                GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                                GIT_COMMITTER_EMAIL="t@t"))


class CommitOfTest(TreeCase):
    def test_a_CLONE_reports_its_HEAD(self):
        self.git("init", "-q")
        with open(os.path.join(self.tree, "f"), "w") as f:
            f.write("x")
        self.git("add", "f")
        self.git("commit", "-q", "-m", "one")
        head = subprocess.run(["git", "-C", self.tree, "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        found = cli.commit_of(self.tree)
        self.assertEqual((found["commit"], found["source"], found["release"]),
                         (head, "git", None))
        self.assertIs(found["dirty"], False)

    def test_a_LAMP_copy_reports_the_commit_and_release_it_was_vendored_at(self):
        with open(os.path.join(self.tree, ".lamp-wish.json"), "w") as f:
            json.dump({"geanie": "llm_chat", "wish": 66, "sha": "c94ab49"}, f)
        found = cli.commit_of(self.tree)
        self.assertEqual((found["commit"], found["source"], found["release"]),
                         ("c94ab49", "lamp", 66))

    def test_NEITHER_is_said_rather_than_guessed(self):
        found = cli.commit_of(self.tree)
        self.assertEqual((found["commit"], found["source"]), (None, "unknown"))


class HasTest(TreeCase):
    """`version --has`: a copy AHEAD of the newest release has that release.
    SRCode compared the two commits, found them different, and told sessions
    on main that they were behind (2026-12-28)."""

    def commit(self, text):
        with open(os.path.join(self.tree, "f"), "w") as f:
            f.write(text)
        self.git("add", "f")
        self.git("commit", "-q", "-m", text)
        return cli.commit_of(self.tree)["commit"]

    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.first = self.commit("one")
        self.second = self.commit("two")

    def test_a_copy_AHEAD_of_a_commit_has_it(self):
        self.assertIs(cli.has_commit(self.tree, self.first), True)
        self.assertIs(cli.has_commit(self.tree, self.second), True)

    def test_a_copy_BEHIND_a_commit_does_not(self):
        self.git("checkout", "-q", self.first)
        self.assertIs(cli.has_commit(self.tree, self.second), False)

    def test_a_commit_the_clone_has_NEVER_FETCHED_is_a_no(self):
        """The usual case of being behind: git has no such object, and says
        so with an error, not with a no."""
        self.assertIs(cli.has_commit(self.tree, "0" * 39 + "1"), False)

    def test_a_SHALLOW_clone_cannot_tell(self):
        shallow = self.tree + "-shallow"
        self.addCleanup(shutil.rmtree, shallow, True)
        subprocess.run(["git", "clone", "-q", "--depth", "1",
                        "file://" + self.tree, shallow], check=True,
                       capture_output=True)
        self.assertIs(cli.has_commit(shallow, self.second), True)
        self.assertIsNone(cli.has_commit(shallow, self.first))

    def test_a_VENDORED_copy_knows_only_its_own_commit(self):
        with tempfile.TemporaryDirectory() as tree:
            with open(os.path.join(tree, ".lamp-wish.json"), "w") as f:
                json.dump({"sha": self.second}, f)
            self.assertIs(cli.has_commit(tree, self.second), True)
            self.assertIsNone(cli.has_commit(tree, self.first))
            with open(os.path.join(tree, ".lamp-wish.json"), "w") as f:
                json.dump({"sha": self.second[:7]}, f)
            self.assertIs(cli.has_commit(tree, self.second), True)

    def test_a_NAME_is_refused(self):
        """`stable` here is whatever this clone last fetched, so the answer
        would be yes for a clone months behind."""
        with self.assertRaises(SystemExit) as refused:
            cli.has_commit(self.tree, "stable")
        self.assertIn("full commit sha", str(refused.exception))

    def test_an_EMPTY_commit_is_refused_not_ignored(self):
        """What a program passes when its own `git ls-remote` failed."""
        with self.assertRaises(SystemExit):
            cli.do_version("http://localhost:7717", as_json=True, has="")


class VersionReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = os.path.join(self.tmp.name, "repo")
        os.makedirs(os.path.join(self.project, ".llm_chat"))
        os.environ["CLAUDE_PROJECT_DIR"] = self.project
        self.addCleanup(os.environ.pop, "CLAUDE_PROJECT_DIR", None)
        real = cli.reads_are_limited
        cli.reads_are_limited = lambda server: None
        self.addCleanup(setattr, cli, "reads_are_limited", real)

    def stamp(self, fingerprint, checkout):
        with open(os.path.join(self.project, ".llm_chat", "installed.json"),
                  "w") as f:
            json.dump({"fingerprint": fingerprint, "checkout": checkout}, f)

    def report(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.do_version("http://localhost:7717", as_json=True)
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def test_has_is_in_the_record_ONLY_when_asked(self):
        self.assertNotIn("has", self.report())
        head = cli.commit_of(cli.ROOT)["commit"] or "a" * 40
        out = io.StringIO()
        with redirect_stdout(out):
            cli.do_version("http://localhost:7717", as_json=True, has=head)
        self.assertIn("has", json.loads(out.getvalue()))

    def test_an_UNWIRED_repo_is_told_how_to_wire_it(self):
        found = self.report()
        self.assertIs(found["wired"], False)
        self.assertIn("install.sh", found["rewire_command"])

    def test_a_repo_wired_from_THIS_copy_needs_no_rewire_even_if_stamped_old(self):
        """doctor's rule: its hooks are absolute paths into this checkout, so
        it already runs the current scripts."""
        self.stamp("old", cli.ROOT)
        found = self.report()
        self.assertIs(found["wired"], True)
        self.assertIs(found["rewire_needed"], False)
        self.assertEqual(found["copy"], os.path.abspath(cli.ROOT))

    def test_a_repo_wired_from_ANOTHER_copy_with_an_old_stamp_needs_one(self):
        other = os.path.join(self.tmp.name, "vendored")
        os.makedirs(os.path.join(other, "bin"))
        self.stamp("old", other)
        found = self.report()
        self.assertIs(found["rewire_needed"], True)
        self.assertEqual(found["rewire_command"],
                         "%s %s" % (os.path.join(other, "install.sh"),
                                    self.project))
        self.assertEqual(found["copy"], other)

    def test_a_current_stamp_from_another_copy_needs_none(self):
        other = os.path.join(self.tmp.name, "vendored")
        os.makedirs(os.path.join(other, "bin"))
        self.stamp(cli.wiring_fingerprint(other), other)
        self.assertIs(self.report()["rewire_needed"], False)

    def test_CANNOT_TELL_about_the_server_is_null_not_false(self):
        self.assertIsNone(self.report()["server_restart_needed"])

    def test_an_older_server_is_said(self):
        cli.reads_are_limited = lambda server: True
        self.assertIs(self.report()["server_restart_needed"], True)


if __name__ == "__main__":
    unittest.main()
