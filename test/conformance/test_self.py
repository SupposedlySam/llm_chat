"""`self --to`: move the clone llm_chat runs from, and only that clone.

Judged on a throwaway clone of a copy of the program, whose origin is a
local directory in the sandbox: `fetch` never leaves the sandbox, the git
guard on PATH refuses any URL, and the commits the test makes carry the
sandbox's own identity. The checkout this suite runs from is never moved.
"""
import json
import os

from .harness import Case, copy_program, proves


class SelfTest(Case):
    def setUp(self):
        super().setUp()
        self.origin, self.clone, self.program = self.clone_program()

    def head(self, tree=None, ref="HEAD"):
        return self.git("rev-parse", ref, cwd=tree or self.clone).stdout.strip()

    def commit_in(self, tree, name, text="acme\n"):
        with open(os.path.join(tree, name), "w") as f:
            f.write(text)
        self.git("add", name, cwd=tree)
        self.git("commit", "-qm", "acme: " + name, cwd=tree)
        return self.head(tree)

    def move(self, *args):
        r = self.cli("self", "--to", *args, "--json")
        lines = [ln for ln in r.out.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, r)
        return r.code, json.loads(lines[0])

    def release(self):
        """A commit on origin, tagged `stable` and `stable-<sha8>`."""
        ahead = self.commit_in(self.origin, "acme-release.txt")
        self.git("tag", "-f", "stable", cwd=self.origin)
        self.git("tag", "stable-" + ahead[:8], cwd=self.origin)
        return ahead

    @proves("SELF-001", "TOOL-001")
    def test_fast_forwards_to_stable_after_fetching(self):
        start = self.head()
        ahead = self.release()
        self.assertEqual([c for c in self.tool_calls("git") if "fetch" in c["argv"]],
                         [], "the test itself fetched")
        code, record = self.move("stable")
        # the program found git on PATH: the sandbox's git logged its fetch
        self.assertTrue([c for c in self.tool_calls("git") if "fetch" in c["argv"]],
                        self.tool_calls("git"))
        self.assertEqual(code, 0, record)
        self.assertEqual((record["from"], record["to"], record["how"]),
                         (start, ahead, "fast-forward"))
        self.assertEqual(self.head(), ahead)
        # the branch moved too, so `git pull` keeps working
        self.assertEqual(self.head(ref="main"), ahead)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD",
                                  cwd=self.clone).stdout.strip(), "main")
        self.assertIn("commit", record)       # version --json's fields too

    @proves("SELF-001")
    def test_a_permanent_stable_tag_and_a_sha_resolve(self):
        ahead = self.release()
        code, record = self.move("stable-" + ahead[:8])
        self.assertEqual((code, record["to"]), (0, ahead), record)
        code, record = self.move(ahead)
        self.assertEqual((code, record["how"]), (0, "already-there"), record)

    @proves("SELF-001")
    def test_refuses_local_changes_to_a_tracked_file(self):
        self.release()
        start = self.head()
        tracked = sorted(self.git("ls-files", cwd=self.clone).stdout.split())[0]
        with open(os.path.join(self.clone, tracked), "a") as f:
            f.write("bob was here\n")
        code, record = self.move("stable")
        self.assertEqual(code, 1, record)
        self.assertIn("refused", record)
        self.assertEqual(self.head(), start)
        with open(os.path.join(self.clone, tracked)) as f:
            self.assertTrue(f.read().endswith("bob was here\n"))

    @proves("SELF-001")
    def test_refuses_an_unknown_target(self):
        start = self.head()
        code, record = self.move("acme-no-such-tag")
        self.assertEqual(code, 1, record)
        self.assertIn("refused", record)
        self.assertEqual(self.head(), start)

    @proves("SELF-001")
    def test_refuses_to_leave_commits_behind_unless_detached(self):
        ahead = self.release()
        local = self.commit_in(self.clone, "acme-local.txt")
        code, record = self.move("stable")
        self.assertEqual(code, 1, record)
        self.assertIn("refused", record)
        self.assertEqual(self.head(), local)
        code, record = self.move("stable", "--detach")
        self.assertEqual(code, 0, record)
        self.assertEqual(record["how"], "detached")
        self.assertEqual(self.head(), ahead)
        # detached: the branch keeps the local commit
        self.assertNotEqual(self.git("symbolic-ref", "-q", "HEAD",
                                     cwd=self.clone, check=False).returncode, 0)
        self.assertEqual(self.head(ref="main"), local)

    @proves("SELF-001")
    def test_a_copy_that_is_not_a_clone_is_refused(self):
        self.program = copy_program(os.path.join(self.sandbox, "plain"))
        code, record = self.move("stable")
        self.assertEqual(code, 1, record)
        self.assertIn("refused", record)
