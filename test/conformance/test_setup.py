"""`setup`: wiring a repo, joining its first room, and what it refuses.

Every run is in the sandbox: the project, HOME (where the skill goes), TMPDIR
(settings backups), and `claude`, which is the sandbox's stub (harness.py).
The server is the case's fake, already running, so no server is started;
test_setup_refused.py judges the setup that would have to start one (SETUP-006b).
"""
import json
import os
import shutil

from .harness import Case, proves

NOTE = "THIS SESSION CANNOT BE WOKEN HERE"


def settings(case, agent="acme"):
    path = os.path.join(case.project(agent), ".claude", "settings.local.json")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


def commands(data, event):
    return [h.get("command") for group in (data or {}).get("hooks", {}).get(event, [])
            for h in group.get("hooks") or [] if h.get("type") == "command"]


def snapshot(root):
    """Every file under `root`, with size and mtime."""
    found = {}
    for where, _, files in os.walk(root):
        for name in files:
            path = os.path.join(where, name)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue        # removed while this walked
            found[path] = (st.st_size, st.st_mtime_ns)
    return found


class SetupTest(Case):
    @proves("SETUP-001", "SETUP-002")
    def test_setup_wires_creates_the_room_and_joins(self):
        room = self.room()
        self.ok("setup", room)
        data = settings(self)
        for event in ("PostToolUse", "SessionStart", "Stop"):
            self.assertTrue(commands(data, event), "no %s hook in %s" % (event, data))
        info = self.room_info(room)
        self.assertEqual(info.get("name"), room)
        self.assertIn(room, self.joined_file() or {}, self.joined_file())
        # a second agent's setup joins the room the first made
        said = self.ok("setup", room, agent="bob")
        self.assertIn("members: acme, bob", said.out)
        self.assertIn(room, self.joined_file("bob") or {})

    @proves("SETUP-002")
    def test_setup_gitignores_the_state_and_the_settings(self):
        self.git("init", "-q", cwd=self.project())
        self.ok("setup", self.room())
        with open(os.path.join(self.project(), ".gitignore")) as f:
            ignored = f.read().split()
        self.assertIn(".llm_chat/", ignored)
        self.assertIn(".claude/settings.local.json", ignored)
        for path in (".llm_chat/joined.json", ".claude/settings.local.json"):
            done = self.git("check-ignore", "-q", path, cwd=self.project(),
                            check=False)
            self.assertEqual(done.returncode, 0, "git does not ignore " + path)

    @proves("SETUP-002")
    def test_install_no_gitignore_wires_and_leaves_gitignore_alone(self):
        project = self.project("bob")
        self.git("init", "-q", cwd=project)
        done = self.run_program([self.checkout_file("install.sh"), project,
                         "--no-gitignore"], agent="bob")
        self.assertEqual(done.code, 0, done)
        self.assertTrue(commands(settings(self, "bob"), "Stop"))
        self.assertFalse(os.path.exists(os.path.join(project, ".gitignore")))


class RegisterTest(Case):
    @proves("SETUP-003", "TOOL-001")
    def test_claude_on_path_registers_the_mcp_server_locally(self):
        self.recording_claude()
        self.ok("setup", self.room())
        added = [c["argv"] for c in self.tool_calls("claude")
                 if c["argv"][:2] == ["mcp", "add"]]
        self.assertEqual(len(added), 1, self.tool_calls("claude"))
        self.assertIn("--scope", added[0])
        self.assertEqual(added[0][added[0].index("--scope") + 1], "local")

    @proves("SETUP-003")
    def test_no_claude_on_path_the_installer_prints_the_command(self):
        no_claude(self)
        done = self.run_program([self.checkout_file("install.sh"), self.project()])
        self.assertEqual(done.code, 0, done)
        self.assertRegex(done.both, r"claude mcp add --scope local \S+")
        self.assertEqual(self.tool_calls("claude"), [])

    @proves("SETUP-003b")
    def test_no_claude_on_path_setup_prints_the_command_too(self):
        no_claude(self)
        said = self.ok("setup", self.room())
        self.assertRegex(said.both, r"claude mcp add --scope local \S+")


def no_claude(case):
    """Take `claude` off the program's PATH. /usr/bin and /bin stay on it, so
    a real `claude` there would be registered with: the case fails instead."""
    case.assertIsNone(shutil.which("claude", path="/usr/bin:/bin"),
                      "a `claude` in /usr/bin or /bin would be registered "
                      "with for real: this case cannot run here")
    os.remove(os.path.join(case.sandbox, "stubs", "claude"))


class OutsideTest(Case):
    """The host lists this session as started in another directory."""

    def started_in(self, where):
        self.session = "acme-session"
        os.makedirs(where, exist_ok=True)
        row = self.live_row(self.session)
        row["cwd"] = where
        self.live_sessions([row])

    @proves("SETUP-005")
    def test_setup_join_and_doctor_say_it_cannot_be_woken(self):
        self.started_in(os.path.join(self.sandbox, "projects", "elsewhere"))
        room = self.room()
        for args in (("setup", room), ("join", room), ("doctor",)):
            said = self.ok(*args)
            self.assertIn(NOTE, said.both, args)

    @proves("SETUP-005")
    def test_started_in_the_project_says_nothing(self):
        self.started_in(self.project())
        room = self.room()
        for args in (("setup", room), ("join", room), ("doctor",)):
            said = self.ok(*args)
            self.assertNotIn(NOTE, said.both, args)


