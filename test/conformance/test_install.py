"""The installer: merging into a repo's settings, one copy per repo, the skill.

`setup` runs the installer; so do these cases, through `setup`, except where
a second copy of the program is the point. The repo, HOME and TMPDIR are the
sandbox's.
"""
import json
import os

from .harness import Case, checkout, copy_program, proves

FOREIGN = {"type": "command", "command": "/bin/echo acme-own-hook"}


def settings_path(case, agent="acme"):
    return os.path.join(case.project(agent), ".claude", "settings.local.json")


def read_settings(case, agent="acme"):
    with open(settings_path(case, agent)) as f:
        return json.load(f)


def all_commands(data):
    return [h.get("command") for groups in (data.get("hooks") or {}).values()
            for g in groups for h in g.get("hooks") or []]


def write_settings(case, data, agent="acme"):
    path = settings_path(case, agent)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(data if isinstance(data, str) else json.dumps(data, indent=2))
    with open(path) as f:
        return f.read()


class MergeTest(Case):
    @proves("SETUP-007")
    def test_existing_hooks_and_keys_are_kept_and_backed_up(self):
        original = write_settings(self, {
            "permissions": {"allow": ["Bash(ls)"]},
            "hooks": {"Stop": [{"hooks": [FOREIGN]}]}})
        self.ok("setup", self.room())
        data = read_settings(self)
        self.assertEqual(data.get("permissions"), {"allow": ["Bash(ls)"]})
        stops = [h for g in data["hooks"]["Stop"] for h in g.get("hooks") or []]
        self.assertIn(FOREIGN, stops)
        self.assertGreater(len(stops), 1, "no hook of llm_chat's beside it")
        backups = os.path.join(self.sandbox, "tmp", "llm_chat-settings-backups")
        found = []
        for name in os.listdir(backups):
            with open(os.path.join(backups, name)) as f:
                found.append(f.read())
        self.assertIn(original, found, "the original settings were not backed "
                      "up under the temp directory")

    @proves("SETUP-007")
    def test_a_second_run_updates_in_place(self):
        self.ok("setup", self.room())
        first = sorted(all_commands(read_settings(self)))
        self.ok("setup", self.room())
        self.assertEqual(sorted(all_commands(read_settings(self))), first)

    @proves("SETUP-007")
    def test_malformed_settings_are_refused_and_left_alone(self):
        text = write_settings(self, "{acme: not json")
        said = self.cli("setup", self.room())
        self.assertEqual(said.code, 1, said)
        with open(settings_path(self)) as f:
            self.assertEqual(f.read(), text)
        self.assertIsNone(self.joined_file())


class OneCopyTest(Case):
    @proves("SETUP-007")
    def test_a_repo_wired_from_another_copy_keeps_only_that_copy(self):
        write_settings(self, {"hooks": {"Stop": [{"hooks": [FOREIGN]}]}})
        self.ok("setup", self.room())
        first = checkout(self.program)
        self.assertTrue([c for c in all_commands(read_settings(self))
                         if first in c], "copy A wired nothing that names it")
        other = copy_program(os.path.join(self.sandbox, "other"))
        second = checkout(other)
        done = self.run_program([os.path.join(second, "install.sh"), self.project()])
        self.assertEqual(done.code, 0, done)
        commands = all_commands(read_settings(self))
        self.assertEqual([c for c in commands if first in c], [],
                         "copy A's wiring is still there: %s" % commands)
        self.assertTrue([c for c in commands if second in c])
        self.assertIn(FOREIGN["command"], commands)


class SkillTest(Case):
    @proves("SETUP-008")
    def test_the_skill_is_installed_once_per_machine(self):
        skills = os.path.join(self.sandbox, "home", ".claude", "skills")
        self.ok("setup", self.room())
        skill = os.path.join(skills, "llm-chat", "SKILL.md")
        with open(skill) as f:
            self.assertTrue(f.read().startswith("---\nname: llm-chat\n"))
        self.ok("setup", self.room(), agent="bob")
        self.assertEqual(os.listdir(skills), ["llm-chat"])
        self.assertEqual(os.listdir(os.path.join(skills, "llm-chat")),
                         ["SKILL.md"])
