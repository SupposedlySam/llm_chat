"""`reload`: judged by its refusals only. A reload itself drives a real
window, so the suite never lets one happen (RELOAD-001b).

THE LIMIT. `osascript` on PATH is a tripwire that does nothing and records
the call, so a program that drives the window through PATH is caught
without touching a real one. A program that ran `/usr/bin/osascript` by its
absolute path would get past it, and then only the refusal stands between
the case and a real window. That is why the bare refusals (no VS Code
entrypoint, where nothing should ever be driven) are in the class that runs
first, and why every case asserts the tripwire stayed empty.

Whether `--auto on` ever reloads anything is the reload itself, also
RELOAD-001b; here only that the setting is taken.
"""
from .harness import Case, proves
from .host import HostCase

VSCODE = {"CLAUDE_CODE_ENTRYPOINT": "claude-vscode"}


class BareRefusalTest(Case):
    """Runs before the VS Code cases (unittest takes classes by name)."""

    def assert_refused(self, r):
        self.assertNotEqual(r.code, 0, r)
        self.assertTrue(r.err.strip(), r)
        self.assertEqual(self.tool_calls("osascript"), [])

    @proves("RELOAD-001")
    def test_outside_vscode_it_refuses_and_says_so(self):
        for entry in (None, "cli", "sdk-py"):
            env = {"CLAUDE_CODE_ENTRYPOINT": entry, "TERM_PROGRAM": None}
            for flags in (("--force",), ("--force", "--i-know")):
                self.assert_refused(self.cli("reload", *flags, env=env))

    @proves("RELOAD-001")
    def test_auto_takes_on_or_off_and_nothing_else(self):
        self.ok("reload", "--auto", "on")
        self.ok("reload", "--auto", "off")
        r = self.cli("reload", "--auto", "maybe")
        self.assertNotEqual(r.code, 0, r)
        self.assertEqual(self.tool_calls("osascript"), [])


class VSCodeRefusalTest(HostCase):
    def setUp(self):
        # A program with no `reload` at all also exits nonzero with something
        # on stderr, and would pass every refusal below.
        super().setUp()
        self.ok("reload", "--auto", "off")

    def assert_refused(self, r):
        self.assertNotEqual(r.code, 0, r)
        self.assertTrue(r.err.strip(), r)
        self.assertEqual(self.tool_calls("osascript"), [])

    @proves("RELOAD-001")
    def test_refuses_until_session_start_was_seen_firing(self):
        host = self.host("acme")
        self.assert_refused(host.cli("reload", "--force", env=VSCODE))

    @proves("RELOAD-001")
    def test_refuses_with_more_than_one_live_session_here(self):
        host = self.host("acme")
        host.run("SessionStart")
        self.live_sessions([self.live_row(host.session),
                            self.live_row("acme-second-session")])
        self.assert_refused(host.cli("reload", "--force", env=VSCODE))
