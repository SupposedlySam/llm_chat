"""The variables Claude Code sets, as llm_chat reads them (ENV-001).

Judged by their effect: where setup wires (the project directory, else the
current one), who a session posts as (the session id), which refusal
`reload` gives (the entrypoint), and whether a wake reaches the inbox the
socket and token name.

Not judged (ENV-001b): `DART_SDK`, read only when building a server, which
the suite never does; and that the variables llm_chat's own hooks and
bridge set are never set by a user, which is a rule for people, not a
behavior a program shows.
"""
import json
import os

from .harness import Case, proves
from .host import HostCase


def wired(path):
    return os.path.isfile(os.path.join(path, ".claude", "settings.local.json"))


class ProjectDirTest(Case):
    @proves("ENV-001")
    def test_a_join_is_recorded_in_the_project(self):
        # Beside the setup cases below: this one judges a program that cannot
        # wire hooks yet.
        room = self.opened()
        join = [self.program, "--server", self.url, "join", room, "--as", "bob"]
        r = self.run_program(join, agent="carol",
                             env={"CLAUDE_PROJECT_DIR": None})
        self.assertEqual(r.code, 0, r)
        self.assertIn(room, self.joined_file("carol") or {})
        self.assertIsNone(self.joined_file("bob"))
        r = self.run_program(join, agent="carol",
                             env={"CLAUDE_PROJECT_DIR": self.project("bob")})
        self.assertEqual(r.code, 0, r)
        self.assertIn(room, self.joined_file("bob") or {})

    @proves("ENV-001")
    def test_unset_the_current_directory_is_the_project(self):
        r = self.run_program([self.program, "--server", self.url, "setup",
                              self.room(), "--as", "acme"],
                             env={"CLAUDE_PROJECT_DIR": None})
        self.assertEqual(r.code, 0, r)
        self.assertTrue(wired(self.project("acme")))

    @proves("ENV-001")
    def test_set_it_is_the_project_wherever_the_command_runs(self):
        elsewhere = self.project("bob")
        r = self.run_program([self.program, "--server", self.url, "setup",
                              self.room(), "--as", "acme"],
                             env={"CLAUDE_PROJECT_DIR": elsewhere})
        self.assertEqual(r.code, 0, r)
        self.assertTrue(wired(elsewhere))
        self.assertFalse(wired(self.project("acme")))


class SessionTest(Case):
    @proves("ENV-001")
    def test_each_session_posts_as_its_own_name(self):
        room = self.opened()
        first = {"CLAUDE_CODE_SESSION_ID": "acme-session-one"}
        second = {"CLAUDE_CODE_SESSION_ID": "acme-session-two"}
        self.ok("join", room, "--as", "acme", env=first, agent=None)
        self.ok("join", room, "--as", "bob", env=second, agent=None)
        self.ok("say", room, "from the first", env=first, agent=None)
        self.ok("say", room, "from the second", env=second, agent=None)
        said = {m.get("body") or m.get("text"): m for m in self.transcript(room)}
        flat = json.dumps(said["from the first"])
        self.assertIn('"acme"', flat)
        self.assertNotIn('"bob"', flat)
        flat = json.dumps(said["from the second"])
        self.assertIn('"bob"', flat)


class EntrypointTest(Case):
    @proves("ENV-001")
    def test_reload_refuses_differently_in_vscode_and_a_terminal(self):
        self.ok("setup", self.room())
        cli = self.cli("reload", "--force",
                       env={"CLAUDE_CODE_ENTRYPOINT": "cli"})
        vscode = self.cli("reload", "--force",
                          env={"CLAUDE_CODE_ENTRYPOINT": "claude-vscode"})
        self.assertNotEqual(cli.code, 0, cli)
        self.assertNotEqual(vscode.code, 0, vscode)
        self.assertNotEqual(cli.err, vscode.err)
        self.assertEqual(self.tool_calls("osascript"), [])


class InboxTest(HostCase):
    @proves("ENV-001")
    def test_a_wake_goes_to_the_socket_with_the_token(self):
        room = self.opened()
        bob = self.host("bob", room)
        bob.armed()
        self.say(room, "acme needs bob", "--to", "bob")
        self.assertIn("acme needs bob", self.wake_of(bob))
