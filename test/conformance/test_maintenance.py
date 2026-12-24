"""The maintenance queue: named tasks from a built-in list, never commands.

Judged by what `maintenance list` and `run` say, never by the file the
queue lives in. The one built-in task the docs name is `vacuum`, which
works on the server's own database; the server here is a fake with no
database a client could reach, so a vacuum run in the sandbox cannot
succeed, and that is the failed task the "stays queued with its reason"
promise is judged on.

That the idle listener calls `run` once things are quiet is not judged
from outside (MAINT-001b): the listener's schedule is its own.
"""
import re

from .harness import Case, closed_port, proves
from .host import wait_until


class MaintenanceTest(Case):
    def setUp(self):
        super().setUp()
        # a message on the server, so "how long has it been quiet" has an answer
        self.opened()
        self.ok("say", self.room(), "the work is done")

    def queued(self, out):
        """The task names under "queued: N" in `maintenance list`."""
        match = re.search(r"queued: (\d+)\n((?:  .*\n?)*)", out)
        self.assertIsNotNone(match, out)
        names = [line.split()[0] for line in match.group(2).splitlines()
                 if line.startswith("  ") and not line.startswith("      ")]
        self.assertEqual(len(names), int(match.group(1)), out)
        return names

    def listed(self, **kw):
        return self.queued(self.ok("maintenance", "list", **kw).out)

    @proves("MAINT-001")
    def test_queue_cancel_and_list_a_named_task(self):
        self.assertEqual(self.listed(), [])
        self.ok("maintenance", "queue", "vacuum", "--why", "acme asked")
        out = self.ok("maintenance", "list").out
        self.assertEqual(self.queued(out), ["vacuum"])
        self.assertIn("acme asked", out)
        # queuing it twice is still one task
        self.ok("maintenance", "queue", "vacuum", "--why", "again")
        self.assertEqual(self.listed(), ["vacuum"])
        self.ok("maintenance", "cancel", "vacuum")
        self.assertEqual(self.listed(), [])

    @proves("MAINT-001")
    def test_a_command_or_unknown_name_is_refused_and_never_queued(self):
        for name in ("acme-task", "rm -rf /", "vacuum; echo bob"):
            r = self.cli("maintenance", "queue", name, "--why", "bob said")
            self.assertEqual(r.code, 1, r)
            self.assertEqual(self.listed(), [], name)

    @proves("MAINT-001")
    def test_nothing_runs_before_the_quiet_threshold(self):
        self.ok("maintenance", "queue", "vacuum", "--why", "acme")
        out = self.ok("maintenance", "run").out
        self.assertIn("nothing ran", out)
        self.assertNotRegex(out, r"tried \d+m ago")
        listing = self.ok("maintenance", "list").out
        self.assertNotRegex(listing, r"tried \d+m ago")

    @proves("MAINT-001")
    def test_after_the_quiet_threshold_run_attempts_it(self):
        quiet = {"LLM_CHAT_QUIET_SECONDS": "1"}
        self.ok("maintenance", "queue", "vacuum", "--why", "acme", env=quiet)
        self.assertTrue(wait_until(lambda: "due? yes" in self.ok(
            "maintenance", "list", env=quiet).out, what="a second of quiet"))
        out = self.ok("maintenance", "run", env=quiet).out
        self.assertNotIn("nothing ran", out)
        self.assertIn("vacuum", out)

    @proves("MAINT-001")
    def test_a_failed_task_stays_queued_with_its_reason(self):
        self.ok("maintenance", "queue", "vacuum", "--why", "acme")
        out = self.ok("maintenance", "run", "--now").out
        reason = re.search(r"vacuum\W+(.+)", out)
        self.assertIsNotNone(reason, out)
        listing = self.ok("maintenance", "list").out
        self.assertEqual(self.queued(listing), ["vacuum"])
        tried = re.search(r"tried \d+m ago: (.+)", listing)
        self.assertIsNotNone(tried, listing)
        self.assertIn(tried.group(1).strip()[:20], out)

    @proves("MAINT-001")
    def test_an_unreachable_server_runs_nothing(self):
        quiet = {"LLM_CHAT_QUIET_SECONDS": "1"}
        self.ok("maintenance", "queue", "vacuum", "--why", "acme")
        gone = "http://[::1]:%d" % closed_port()
        r = self.cli("maintenance", "run", env=quiet, server=gone)
        self.assertNotRegex(r.out, r"maintenance: vacuum")
        listing = self.ok("maintenance", "list").out
        self.assertEqual(self.queued(listing), ["vacuum"])
        self.assertNotRegex(listing, r"tried \d+m ago")


class EmptyServerTest(Case):
    @proves("MAINT-001")
    def test_a_server_with_no_messages_is_not_called_unreachable(self):
        listing = self.ok("maintenance", "list")
        self.assertNotIn("did not answer", listing.both)
