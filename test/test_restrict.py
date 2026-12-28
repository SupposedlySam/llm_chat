"""`llm_chat restrict`: confining a project to the rooms it may write in.

showrunner#123. An orchestrator restricts a Crawler's worktree to the room it
was spawned for; the Crawler doing the ordinary thing in the wrong room is
then refused, and nothing inside the tree can lift it. Every refusal here is
paired with the same call allowed, so a check that refuses EVERYTHING fails
too.
"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import FakeServer, load  # noqa: E402

cli = load("llm_chat")


class RestrictTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = os.path.realpath(self.tmp.name)
        self.orchestrator = os.path.join(base, "main")
        self.crawler = os.path.join(base, "main", "wt", "leaf")
        os.makedirs(os.path.join(self.crawler, ".llm_chat"))
        for key, value in ((cli.STORE_ENV, os.path.join(base, "machine")),
                           ("CLAUDE_PROJECT_DIR", self.orchestrator),
                           ("CLAUDE_CODE_SESSION_ID", None)):
            saved = os.environ.get(key)
            self.addCleanup(lambda k=key, v=saved: os.environ.__setitem__(k, v)
                            if v is not None else os.environ.pop(k, None))
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.orchestrator)
        self.fake = FakeServer()
        self.fake.channel("mine")
        self.fake.channel("other")
        real = cli.call
        cli.call = self.fake.call
        self.addCleanup(setattr, cli, "call", real)

    def run_cli(self, *argv, project=None):
        """(exit code, stdout + stderr), as `project` if given."""
        if project:
            os.environ["CLAUDE_PROJECT_DIR"] = project
        saved = sys.argv
        sys.argv = ["llm_chat"] + list(argv)
        out = io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(out):
                code = cli.run()
        finally:
            sys.argv = saved
            os.environ["CLAUDE_PROJECT_DIR"] = self.orchestrator
        return code, out.getvalue()

    def restrict(self, *rooms):
        code, text = self.run_cli("restrict", "--project", self.crawler,
                                  "--rooms", ",".join(rooms))
        self.assertEqual(code, 0, text)

    def stored(self):
        with open(cli.restrictions_path()) as f:
            return json.load(f)

    # --- the refusal, paired with the allowed call --------------------------

    def test_a_restricted_project_cannot_say_in_another_room(self):
        self.restrict("mine")
        code, text = self.run_cli("say", "other", "hi", "--as", "crawler",
                                  project=self.crawler)
        self.assertEqual(code, 1)
        self.assertIn("other", text)
        self.assertIn("mine", text)          # names what IS allowed
        self.assertFalse([m for m in self.fake.tables.get("messages", [])
                          if m["channel"] == "other"])

    def test_a_DAMAGED_record_lifts_nothing(self):
        self.restrict("mine")
        with open(cli.restrictions_path(), "w") as f:
            f.write("{torn")
        for room in ("other", "mine"):
            code, text = self.run_cli("say", room, "hi", "--as", "crawler",
                                      "--to-none", project=self.crawler)
            self.assertNotEqual(code, 0, text)
            self.assertIn(cli.restrictions_path(), text)
        self.assertEqual(self.fake.tables.get("messages", []), [])

    def test_a_restricted_project_can_still_say_in_its_own_room(self):
        self.restrict("mine")
        self.run_cli("join", "mine", "--as", "crawler", project=self.crawler)
        code, text = self.run_cli("say", "mine", "hi", "--as", "crawler",
                                  project=self.crawler)
        self.assertEqual(code, 0, text)

    def test_any_name_is_held_not_just_one(self):
        """By project, so `--as` someone else is no way round it."""
        self.restrict("mine")
        code, _ = self.run_cli("say", "other", "hi", "--as", "orchestrator",
                               project=self.crawler)
        self.assertEqual(code, 1)

    def test_standing_in_a_subdirectory_is_held(self):
        sub = os.path.join(self.crawler, "src")
        os.makedirs(sub)
        self.restrict("mine")
        code, _ = self.run_cli("join", "other", "--as", "crawler", project=sub)
        self.assertEqual(code, 1)

    def test_standing_in_the_tree_is_held_whatever_project_is_named(self):
        """The cwd is asked as well as the project."""
        self.restrict("mine")
        os.chdir(self.crawler)
        code, _ = self.run_cli("join", "other", "--as", "crawler")
        self.assertEqual(code, 1)

    def test_the_orchestrator_outside_the_tree_is_not_held(self):
        self.restrict("mine")
        code, text = self.run_cli("join", "other", "--as", "orchestrator")
        self.assertEqual(code, 0, text)

    def test_every_room_write_is_held(self):
        self.restrict("mine")
        for argv in (["open", "new"], ["join", "other"],
                     ["setup", "other"],
                     ["topic", "other", "t"], ["briefing", "other", "b"],
                     ["close", "other", "--reason", "r"], ["reopen", "other"],
                     ["mode", "other", "broadcast", "--yes"],
                     ["delete", "other", "--yes"]):
            code, text = self.run_cli(*argv, project=self.crawler)
            self.assertEqual(code, 1, argv)
            self.assertIn("refused", text, argv)

    def test_the_help_names_every_verb_it_holds(self):
        """It was a second list, and `setup` was missing from it."""
        code, out = self.run_cli("restrict", "--help")
        self.assertEqual(code, 0, out)
        said = " ".join(out.split())
        for verb in cli.RESTRICTED_VERBS:
            self.assertRegex(said, r"\b%s\b" % verb)

    def test_reading_and_leaving_are_not_held(self):
        self.assertNotIn("read", cli.RESTRICTED_VERBS)
        self.assertNotIn("leave", cli.RESTRICTED_VERBS)
        self.assertNotIn("pending", cli.RESTRICTED_VERBS)
        self.restrict("mine")
        os.environ["CLAUDE_PROJECT_DIR"] = self.crawler
        cli.check_scope("read", "other")       # returns, does not raise
        with self.assertRaises(SystemExit):
            cli.check_scope("say", "other")

    # --- who may set it -----------------------------------------------------

    def test_a_restricted_project_cannot_lift_its_own(self):
        self.restrict("mine")
        code, text = self.run_cli("restrict", "--project", self.crawler,
                                  "--lift", project=self.crawler)
        self.assertEqual(code, 1)
        self.assertIn("itself restricted", text)
        self.assertIn(self.crawler, self.stored())

    def test_a_restricted_project_cannot_widen_its_own(self):
        self.restrict("mine")
        code, _ = self.run_cli("restrict", "--project", self.crawler,
                               "--rooms", "mine,other", project=self.crawler)
        self.assertEqual(code, 1)
        self.assertEqual(self.stored()[self.crawler], ["mine"])

    def test_the_orchestrator_can_lift_it(self):
        self.restrict("mine")
        code, text = self.run_cli("restrict", "--project", self.crawler,
                                  "--lift")
        self.assertEqual(code, 0, text)
        self.assertNotIn(self.crawler, self.stored())
        code, _ = self.run_cli("join", "other", "--as", "crawler",
                               project=self.crawler)
        self.assertEqual(code, 0)

    def test_setting_it_again_replaces_the_list(self):
        """A re-spawn is the same call as a spawn."""
        self.restrict("mine")
        self.restrict("other")
        self.assertEqual(self.stored()[self.crawler], ["other"])

    # --- stale and default --------------------------------------------------

    def test_lifting_a_path_that_is_gone_succeeds(self):
        self.restrict("mine")
        os.rename(self.crawler, self.crawler + "-gone")
        code, text = self.run_cli("restrict", "--project", self.crawler,
                                  "--lift")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.stored(), {})

    def test_a_stale_entry_is_swept_on_the_next_write(self):
        self.restrict("mine")
        other = os.path.join(os.path.dirname(self.crawler), "second")
        os.makedirs(other)
        os.rename(self.crawler, self.crawler + "-gone")
        code, _ = self.run_cli("restrict", "--project", other, "--rooms",
                               "mine")
        self.assertEqual(code, 0)
        self.assertEqual(list(self.stored()), [other])

    def test_a_stale_entry_is_ignored_on_check(self):
        self.restrict("mine")
        with open(cli.restrictions_path()) as f:
            data = json.load(f)
        data["/no/such/tree"] = []
        with open(cli.restrictions_path(), "w") as f:
            json.dump(data, f)
        self.assertNotIn("/no/such/tree", cli.read_restrictions())
        self.assertIn(self.crawler, cli.read_restrictions())

    def test_without_rooms_it_takes_the_rooms_the_project_is_in(self):
        session = os.path.join(self.crawler, ".llm_chat", "sessions", "s1")
        os.makedirs(session)
        with open(os.path.join(session, "joined.json"), "w") as f:
            json.dump({"mine": {"identity": "crawler"}}, f)
        code, text = self.run_cli("restrict", "--project", self.crawler)
        self.assertEqual(code, 0, text)
        self.assertEqual(self.stored()[self.crawler], ["mine"])

    def test_without_rooms_a_project_in_no_room_is_refused(self):
        code, text = self.run_cli("restrict", "--project", self.crawler)
        self.assertEqual(code, 1)
        self.assertIn("--rooms", text)
        self.assertFalse(os.path.exists(cli.restrictions_path()))

    def test_a_directory_that_does_not_exist_cannot_be_restricted(self):
        code, _ = self.run_cli("restrict", "--project", "/no/such/tree",
                               "--rooms", "mine")
        self.assertEqual(code, 1)

    def test_a_bad_room_name_is_refused(self):
        code, _ = self.run_cli("restrict", "--project", self.crawler,
                               "--rooms", "Bad Name")
        self.assertEqual(code, 1)

    def test_lift_and_rooms_together_are_refused(self):
        code, _ = self.run_cli("restrict", "--project", self.crawler,
                               "--rooms", "mine", "--lift")
        self.assertEqual(code, 1)

    def test_a_sibling_sharing_the_prefix_is_not_held(self):
        sibling = self.crawler + "2"
        os.makedirs(sibling)
        self.restrict("mine")
        code, text = self.run_cli("join", "other", "--as", "x",
                                  project=sibling)
        self.assertEqual(code, 0, text)

    def test_the_store_is_machine_wide_not_per_server(self):
        self.restrict("mine")
        code, _ = self.run_cli("--server", "http://127.0.0.1:9999", "join",
                               "other", "--as", "crawler",
                               project=self.crawler)
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
