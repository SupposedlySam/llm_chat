"""`llm_chat self --to <commit|tag>`: move the clone to a named version (#52).

The documented update, `git pull --ff-only`, only ever reaches the branch's
tip, so a host that tested llm_chat at one commit had no supported way to
install that commit. Every case here runs real git against a bare "origin"
and a clone of it, in a temp dir; nothing touches the network.
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import load  # noqa: E402

cli = load("llm_chat")

GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


class SelfToTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = self.tmp.name
        self.origin = os.path.join(base, "origin.git")
        self.work = os.path.join(base, "upstream")     # where commits are made
        self.clone = os.path.join(base, "clone")       # the clone being moved
        self.git(base, "init", "-q", "--bare", "-b", "main", self.origin)
        self.git(base, "clone", "-q", self.origin, self.work)
        self.git(self.work, "checkout", "-q", "-b", "main")
        self.first = self.commit(self.work, "one")
        self.git(self.work, "push", "-q", "origin", "main")
        self.git(base, "clone", "-q", self.origin, self.clone)
        # version_record reads the project and the server; neither is the
        # subject here, and the server probe would reach for a real one.
        project = os.path.join(base, "repo")
        os.makedirs(os.path.join(project, ".llm_chat"))
        os.environ["CLAUDE_PROJECT_DIR"] = project
        self.addCleanup(os.environ.pop, "CLAUDE_PROJECT_DIR", None)
        real = cli.reads_are_limited
        cli.reads_are_limited = lambda server: None
        self.addCleanup(setattr, cli, "reads_are_limited", real)
        old_env = {k: os.environ.get(k) for k in GIT_ENV
                   if k.startswith("GIT_")}
        os.environ.update({k: v for k, v in GIT_ENV.items()
                           if k.startswith("GIT_")})

        def restore():
            for key, value in old_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.addCleanup(restore)

    def git(self, where, *args):
        return subprocess.run(["git", "-C", where] + list(args), check=True,
                              capture_output=True, text=True,
                              env=GIT_ENV).stdout.strip()

    def commit(self, where, name):
        with open(os.path.join(where, name), "w") as f:
            f.write(name)
        self.git(where, "add", name)
        self.git(where, "commit", "-q", "-m", name)
        return self.git(where, "rev-parse", "HEAD")

    def publish(self, name, tag=None):
        sha = self.commit(self.work, name)
        self.git(self.work, "push", "-q", "origin", "main")
        if tag:
            self.git(self.work, "tag", "-f", tag, sha)
            self.git(self.work, "push", "-q", "--force", "origin",
                     "refs/tags/%s" % tag)
        return sha

    def head(self):
        return self.git(self.clone, "rev-parse", "HEAD")

    def branch_at(self, name="main"):
        return self.git(self.clone, "rev-parse", "refs/heads/" + name)

    def run_self(self, target, detach=False):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.do_self("http://localhost:7717", target, detach,
                               as_json=True, tree=self.clone)
        lines = out.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1, "not ONE json object: %r"
                         % out.getvalue())
        return code, json.loads(lines[0])

    # ── moves ────────────────────────────────────────────────────────────
    def test_a_target_AHEAD_fast_forwards_the_branch(self):
        second = self.publish("two")
        code, found = self.run_self(second)
        self.assertEqual(code, 0)
        self.assertEqual((found["from"], found["to"], found["how"]),
                         (self.first, second, "fast-forward"))
        self.assertEqual(self.head(), second)
        # Still ON main, so the documented `git pull --ff-only` keeps working.
        self.assertEqual(self.git(self.clone, "symbolic-ref", "--short",
                                  "HEAD"), "main")
        self.assertEqual(self.branch_at(), second)

    def test_a_SHORT_sha_is_accepted(self):
        second = self.publish("two")
        code, found = self.run_self(second[:8])
        self.assertEqual((code, found["to"]), (0, second))

    def test_already_THERE_moves_nothing(self):
        code, found = self.run_self(self.first)
        self.assertEqual((code, found["how"], found["from"], found["to"]),
                         (0, "already-there", self.first, self.first))

    def test_a_MOVED_stable_tag_is_picked_up(self):
        """Without --force on the fetch git keeps the `stable` it already has,
        and the clone lands on the OLD release while reporting success."""
        old = self.publish("two", tag="stable")
        self.git(self.clone, "fetch", "-q", "--tags", "origin")
        self.assertEqual(self.git(self.clone, "rev-parse", "stable^{commit}"),
                         old)
        new = self.publish("three", tag="stable")
        code, found = self.run_self("stable")
        self.assertEqual(found.get("refused"), None)
        self.assertEqual((code, found["to"]), (0, new))
        self.assertEqual(self.head(), new)

    # ── refusals ─────────────────────────────────────────────────────────
    def test_TRACKED_changes_refuse_and_are_named(self):
        second = self.publish("two")
        with open(os.path.join(self.clone, "one"), "w") as f:
            f.write("edited")
        code, found = self.run_self(second)
        self.assertEqual(code, 1)
        self.assertIn("local changes", found["refused"])
        self.assertEqual(found["files"], ["one"])
        self.assertEqual(self.head(), self.first)

    def test_UNTRACKED_files_do_not_refuse(self):
        second = self.publish("two")
        with open(os.path.join(self.clone, "scratch"), "w") as f:
            f.write("mine")
        code, found = self.run_self(second)
        self.assertEqual((code, found["how"]), (0, "fast-forward"))

    def test_a_REWIND_refuses_and_says_how_much_would_be_left(self):
        self.publish("two")
        third = self.publish("three")
        self.git(self.clone, "pull", "-q", "--ff-only")
        code, found = self.run_self(self.first)
        self.assertEqual(code, 1)
        self.assertEqual((found["behind"], found["branch"]), (2, "main"))
        self.assertIn("--detach", found["refused"])
        self.assertEqual(self.head(), third)

    def test_DETACH_rewinds_and_leaves_the_branch_where_it_was(self):
        self.publish("two")
        third = self.publish("three")
        self.git(self.clone, "pull", "-q", "--ff-only")
        code, found = self.run_self(self.first, detach=True)
        self.assertEqual((code, found["how"], found["to"]),
                         (0, "detached", self.first))
        self.assertEqual(self.head(), self.first)
        self.assertEqual(self.branch_at(), third)
        self.assertEqual(found["branch_left_at"], third)

    def test_a_DIVERGED_branch_refuses_without_detach(self):
        second = self.publish("two")
        mine = self.commit(self.clone, "local")
        code, found = self.run_self(second)
        self.assertEqual((code, found["behind"]), (1, 1))
        self.assertEqual(self.head(), mine)

    def test_an_UNKNOWN_ref_refuses(self):
        code, found = self.run_self("0" * 40)
        self.assertEqual(code, 1)
        self.assertIn("unknown ref", found["refused"])
        code, found = self.run_self("no-such-tag")
        self.assertEqual(code, 1)
        self.assertEqual(self.head(), self.first)

    def test_a_FAILED_fetch_refuses_rather_than_moving_on_stale_refs(self):
        second = self.publish("two")
        self.git(self.clone, "remote", "set-url", "origin",
                 os.path.join(self.tmp.name, "gone.git"))
        code, found = self.run_self(second)
        self.assertEqual(code, 1)
        self.assertIn("fetch", found["refused"])

    def test_git_REFUSING_the_move_is_a_refusal_not_a_success(self):
        """An untracked file the target tracks: git will not overwrite it.
        The move must report that, on both paths, never claim it landed."""
        second = self.publish("two")
        with open(os.path.join(self.clone, "two"), "w") as f:
            f.write("mine, untracked")
        code, found = self.run_self(second)                  # fast-forward
        self.assertEqual(code, 1)
        self.assertIn("merge --ff-only", found["refused"])
        self.git(self.clone, "checkout", "-q", "--detach", self.first)
        code, found = self.run_self(second)                  # detached
        self.assertEqual(code, 1)
        self.assertIn("checkout --detach", found["refused"])
        self.assertEqual(self.head(), self.first)

    def test_a_tree_with_NO_git_refuses(self):
        bare = os.path.join(self.tmp.name, "vendored")
        os.makedirs(bare)
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.do_self("http://localhost:7717", "stable",
                               as_json=True, tree=bare)
        self.assertEqual(code, 1)
        self.assertIn("not a git clone", json.loads(out.getvalue())["refused"])

    # ── detached already ─────────────────────────────────────────────────
    def test_DETACHED_on_a_reachable_commit_moves_without_detach(self):
        second = self.publish("two")
        self.git(self.clone, "checkout", "-q", "--detach", self.first)
        code, found = self.run_self(second)
        self.assertEqual((code, found["how"]), (0, "detached"))
        self.assertEqual(self.head(), second)

    def test_DETACHED_on_an_orphan_commit_refuses_without_detach(self):
        self.git(self.clone, "checkout", "-q", "--detach", self.first)
        orphan = self.commit(self.clone, "loose")
        code, found = self.run_self(self.first)
        self.assertEqual(code, 1)
        self.assertIn("unreachable", found["refused"])
        self.assertEqual(self.head(), orphan)
        code, found = self.run_self(self.first, detach=True)
        self.assertEqual((code, self.head()), (0, self.first))

    # ── the record ───────────────────────────────────────────────────────
    def test_the_JSON_carries_every_version_field(self):
        second = self.publish("two")
        code, found = self.run_self(second)
        self.assertEqual(code, 0)
        for key in cli.version_record("http://localhost:7717"):
            with self.subTest(field=key):
                self.assertIn(key, found)
        self.assertIn("server_restart_needed", found)
        self.assertIn("rewire_needed", found)
        self.assertEqual(found["clone"], self.clone)

    def test_PROSE_without_json_says_what_happened(self):
        second = self.publish("two")
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.do_self("http://localhost:7717", second,
                               tree=self.clone)
        self.assertEqual(code, 0)
        self.assertIn("fast-forwarded main", out.getvalue())
        self.assertIn(second[:12], out.getvalue())

    def test_the_CLI_parses_the_verb(self):
        args = cli.build_parser().parse_args(["self", "--to", "stable",
                                              "--detach", "--json"])
        self.assertEqual((args.cmd, args.to, args.detach, args.as_json),
                         ("self", "stable", True, True))


if __name__ == "__main__":
    unittest.main()
