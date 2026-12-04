"""A room inherited under another live session's name (#46).

Before sessions had their own record, every session in a checkout wrote the
project's `.llm_chat/joined.json`. A new session still reads that file as a
migration fallback, so it can find itself in a room under a name another
session chose — and is still using. Posting, joining or leaving under that
name speaks for them. A transcript cannot be edited, so this is refused.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import load  # noqa: E402

cli = load("llm_chat")

THEIRS = {"job-runner": [{"sessionId": "04e3eb11-theirs", "cwd": "/x",
                          "pid": 1,
                          "llm_chat_how": ["joined #team-room"]}]}


class InheritedRoomTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env("CLAUDE_PROJECT_DIR", self.tmp.name)
        self.env("CLAUDE_CODE_SESSION_ID", "mine-0001")
        self.env("LLM_CHAT_SERVER", "http://127.0.0.1:1")
        shared = os.path.join(self.tmp.name, ".llm_chat")
        os.makedirs(shared)
        with open(os.path.join(shared, "joined.json"), "w") as f:
            json.dump({"team-room": {"identity": "job-runner",
                                     "server": "http://127.0.0.1:1"},
                       "other": {"identity": "backcompat",
                                 "server": "http://127.0.0.1:1"}}, f)
        self.patch("checkable", lambda s: True)
        self.patch("call", self.no_network)

    def env(self, key, value):
        saved = os.environ.get(key)
        os.environ[key] = value
        self.addCleanup(lambda: os.environ.__setitem__(key, saved)
                        if saved is not None else os.environ.pop(key, None))

    def patch(self, name, value):
        real = getattr(cli, name)
        setattr(cli, name, value)
        self.addCleanup(lambda: setattr(cli, name, real))

    def no_network(self, *a, **k):
        raise AssertionError("reached the server: %r" % (a[:2],))

    def held(self, rows):
        self.patch("live_identities", lambda: rows)

    def run_main(self, *argv):
        saved = sys.argv
        sys.argv = ["llm_chat", *argv]
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(io.StringIO()):
                cli.main()
        finally:
            sys.argv = saved
        return out.getvalue()

    # --- the mark -----------------------------------------------------------

    def test_a_room_read_from_the_PROJECT_file_is_marked_inherited(self):
        self.assertTrue(cli.read_joined()["team-room"].get("inherited"))

    def test_a_room_this_session_JOINED_ITSELF_is_not(self):
        cli.remember("team-room", "me", "http://127.0.0.1:1")
        joined = cli.read_joined()
        self.assertNotIn("inherited", joined["team-room"])
        self.assertTrue(joined["other"].get("inherited"),
                        "the first write copies the rest, and they stay "
                        "inherited — nobody re-chose them")

    def test_with_NO_SESSION_the_project_file_is_its_own(self):
        """A human at a terminal IS the project, so nothing it reads there was
        inherited from anyone."""
        os.environ.pop("CLAUDE_CODE_SESSION_ID")
        self.assertNotIn("inherited", cli.read_joined()["team-room"])

    # --- the refusal --------------------------------------------------------

    def test_an_inherited_name_held_HERE_by_another_session_is_refused(self):
        self.held(THEIRS)
        with self.assertRaises(SystemExit) as caught:
            cli.refuse_inherited_if_held("team-room", "job-runner", "post in")
        said = str(caught.exception)
        self.assertIn("never chose that name", said)
        self.assertIn("04e3eb11", said)
        self.assertIn("join team-room --as <your name>", said)
        self.assertIn("leave team-room --local", said)

    def test_a_name_this_session_RECORDED_ITSELF_is_left_to_the_note(self):
        """Deliberate is possible there, so it stays a note (the auditor
        reasoning in warn_if_another_session_holds)."""
        cli.remember("team-room", "job-runner", "http://127.0.0.1:1")
        self.held(THEIRS)
        cli.refuse_inherited_if_held("team-room", "job-runner", "post in")

    def test_an_inherited_name_NOBODY_ELSE_HOLDS_here_is_fine(self):
        self.held({"job-runner": [{"sessionId": "04e3eb11-theirs",
                                   "llm_chat_how": ["joined #elsewhere"]}]})
        cli.refuse_inherited_if_held("team-room", "job-runner", "post in")

    def test_an_UNASKABLE_HOST_refuses_nothing(self):
        self.held(None)
        cli.refuse_inherited_if_held("team-room", "job-runner", "post in")

    # --- wired into the verbs -----------------------------------------------

    def test_SAY_without_as_is_refused_before_anything_is_sent(self):
        self.held(THEIRS)
        with self.assertRaises(SystemExit) as caught:
            self.run_main("say", "team-room", "hello")
        self.assertIn("refusing to post in #team-room", str(caught.exception))

    def test_JOIN_without_as_is_refused_and_the_mark_survives(self):
        self.held(THEIRS)
        with self.assertRaises(SystemExit) as caught:
            self.run_main("join", "team-room")
        self.assertIn("refusing to join #team-room", str(caught.exception))
        self.assertTrue(cli.read_joined()["team-room"].get("inherited"))

    def test_LEAVE_without_as_is_refused(self):
        """It would post "job-runner is done here" and end THEIR membership."""
        self.held(THEIRS)
        with self.assertRaises(SystemExit) as caught:
            self.run_main("leave", "team-room")
        self.assertIn("refusing to leave #team-room", str(caught.exception))

    def test_LEAVE_LOCAL_drops_only_this_sessions_record(self):
        """The remedy the refusal names: no post, no server call (call is
        stubbed to fail), and the other inherited room stays."""
        self.held(THEIRS)
        said = self.run_main("leave", "team-room", "--local")
        self.assertIn("nothing posted", said)
        joined = cli.read_joined()
        self.assertNotIn("team-room", joined)
        self.assertIn("other", joined)
        with open(os.path.join(self.tmp.name, ".llm_chat",
                               "joined.json")) as f:
            self.assertIn("team-room", json.load(f),
                          "the shared file is other sessions' fallback too")

    def test_LEAVE_LOCAL_on_a_room_not_held_says_so(self):
        said = self.run_main("leave", "nowhere", "--local")
        self.assertIn("nothing to forget", said)


if __name__ == "__main__":
    unittest.main()
