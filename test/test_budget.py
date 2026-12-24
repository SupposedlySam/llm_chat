"""One owner for the time a command may take: the caller (the timeouts leaf).

A caller that kills the CLI at its own deadline gets nothing back: no exit 3,
no exit 4, no word of what landed. So the caller hands its deadline to the
command as LLM_CHAT_BUDGET, and the command stops in time to say what it
knows. The kill stays, as a backstop a second later.

Also here: the room's message_count only ever moves forward. A count update
that lands late, after a later send moved the count on, used to set it back.
"""
import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import FakeServer, load  # noqa: E402

cli = load("llm_chat")
claim = load("bin/llm_chat_claim.py", "llm_chat_claim_for_budget")

SERVER = "http://127.0.0.1:1"


class Budgeted(unittest.TestCase):
    """Each test sets its own budget and leaves none behind."""

    def setUp(self):
        self.saved_env = os.environ.pop(cli.BUDGET_ENV, None)
        cli.BUDGET_DEADLINE = None

    def tearDown(self):
        cli.BUDGET_DEADLINE = None
        os.environ.pop(cli.BUDGET_ENV, None)
        if self.saved_env is not None:
            os.environ[cli.BUDGET_ENV] = self.saved_env

    def budget(self, seconds):
        """A budget of `seconds`, counted from now."""
        cli.take_budget({cli.BUDGET_ENV: str(seconds)},
                        started=time.monotonic())


class Answer:
    """What urlopen hands back: a context manager with read()."""

    def __init__(self, body=b'{"data": {}}'):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body


def throttled():
    return urllib.error.HTTPError("http://x", 429, "Too Many Requests",
                                  {"Retry-After": "0"}, io.BytesIO(b"slow"))


# ── taking the budget ───────────────────────────────────────────────────────
class TakeBudgetTest(Budgeted):
    def test_no_budget_means_none_is_left_to_count(self):
        cli.take_budget({}, started=time.monotonic())
        self.assertIsNone(cli.budget_left())

    def test_a_budget_counts_down_from_the_start_less_the_exit_reserve(self):
        self.budget(5)
        left = cli.budget_left()
        self.assertGreater(left, 5 - cli.EXIT_RESERVE_SEC - 0.2)
        self.assertLessEqual(left, 5 - cli.EXIT_RESERVE_SEC)

    def test_counted_from_when_the_command_started_not_when_it_was_taken(self):
        cli.take_budget({cli.BUDGET_ENV: "5"}, started=time.monotonic() - 3)
        self.assertLess(cli.budget_left(), 2.1)

    def test_junk_is_ignored_rather_than_refused(self):
        for junk in ("abc", "-1", "inf", "nan", ""):
            cli.take_budget({cli.BUDGET_ENV: junk}, started=time.monotonic())
            self.assertIsNone(cli.budget_left(), junk)

    def test_zero_is_a_budget_already_spent_not_no_budget(self):
        # A caller with no time left must not get an unbounded command.
        cli.take_budget({cli.BUDGET_ENV: "0"}, started=time.monotonic())
        self.assertLessEqual(cli.budget_left(), 0)

    def test_it_is_taken_out_of_the_environment(self):
        # Condition 1: the budget is this process's alone. A server, a
        # listener or a build step it starts must not inherit it.
        env = {cli.BUDGET_ENV: "5", "OTHER": "kept"}
        cli.take_budget(env, started=time.monotonic())
        self.assertEqual(env, {"OTHER": "kept"})

    def test_run_takes_it_before_any_verb_runs(self):
        os.environ[cli.BUDGET_ENV] = "30"
        seen = {}

        def verb():
            seen["env"] = os.environ.get(cli.BUDGET_ENV)
            seen["left"] = cli.budget_left()
            return 0
        with mock.patch.object(cli, "main", verb):
            self.assertEqual(cli.run(), 0)
        self.assertIsNone(seen["env"], "a child would inherit the budget")
        self.assertIsNotNone(seen["left"])

    def test_a_server_started_by_the_command_does_not_inherit_it(self):
        # End to end on the one child that outlives the command: setup's
        # server. Its environment is built from os.environ after run().
        os.environ[cli.BUDGET_ENV] = "30"
        started = {}

        def verb():
            started["env"] = dict(os.environ)
            return 0
        with mock.patch.object(cli, "main", verb):
            cli.run()
        self.assertNotIn(cli.BUDGET_ENV, started["env"])


# ── call(): every request fits in what is left ───────────────────────────────
class CallBudgetTest(Budgeted):
    def sent(self, method="GET", answers=None):
        """call() with urlopen recorded: (result, [timeout of each send])."""
        timeouts = []
        answers = list(answers or [Answer()])

        def urlopen(req, timeout=None):
            timeouts.append(timeout)
            got = answers.pop(0)
            if isinstance(got, Exception):
                raise got
            return got
        body = None if method == "GET" else {"table": "messages",
                                             "object": {}}
        query = {"table": "messages"} if method == "GET" else None
        with mock.patch.object(cli.urllib.request, "urlopen", urlopen), \
                mock.patch.object(cli.time, "sleep", lambda s: None):
            res = cli.call(SERVER, method, "/db/list" if method == "GET"
                           else "/db", body=body, query=query)
        return res, timeouts

    def test_no_budget_leaves_the_request_timeout_alone(self):
        _, timeouts = self.sent()
        self.assertEqual(timeouts, [cli.http_timeout()])

    def test_a_request_never_outlasts_the_budget(self):
        self.budget(3)
        _, timeouts = self.sent()
        self.assertLessEqual(timeouts[0], 3 - cli.EXIT_RESERVE_SEC)
        self.assertGreater(timeouts[0], 2)

    def test_a_read_with_too_little_left_is_not_sent(self):
        self.budget(cli.EXIT_RESERVE_SEC + cli.READ_MIN_SEC / 2)
        res, timeouts = self.sent("GET")
        self.assertEqual(timeouts, [])
        self.assertTrue(res.get("out_of_budget"))
        self.assertIs(res.get("landed"), False)

    def test_a_write_needs_more_left_than_a_read(self):
        # Condition 2: a write begun with too little time left turns "NOT
        # sent, exit 3" into "unknown, exit 4". Between the two minimums a
        # read goes and a write does not.
        between = (cli.READ_MIN_SEC + cli.WRITE_MIN_SEC) / 2
        self.assertGreater(cli.WRITE_MIN_SEC, cli.READ_MIN_SEC)
        self.budget(cli.EXIT_RESERVE_SEC + between)
        _, read = self.sent("GET")
        self.assertEqual(len(read), 1)
        self.budget(cli.EXIT_RESERVE_SEC + between)
        res, write = self.sent("POST")
        self.assertEqual(write, [])
        self.assertTrue(res.get("out_of_budget"))
        self.assertIs(res.get("landed"), False,
                      "a write never sent cannot have landed")

    def test_a_write_that_is_sent_still_gets_only_what_is_left(self):
        self.budget(cli.EXIT_RESERVE_SEC + cli.WRITE_MIN_SEC + 0.5)
        _, write = self.sent("POST")
        self.assertEqual(len(write), 1)
        self.assertLessEqual(write[0], cli.WRITE_MIN_SEC + 0.5)

    def test_a_retry_after_429_happens_only_if_it_fits(self):
        # First answer 429; the wait plus a read's minimum does not fit in
        # what is left, so it returns the throttle instead of retrying.
        self.budget(cli.EXIT_RESERVE_SEC + 0.25)
        res, timeouts = self.sent("GET", [throttled(), Answer()])
        self.assertEqual(len(timeouts), 1)
        self.assertTrue(res.get("rate_limited"))

    def test_a_retry_that_fits_is_still_made(self):
        self.budget(5)
        res, timeouts = self.sent("GET", [throttled(), Answer()])
        self.assertEqual(len(timeouts), 2)
        self.assertNotIn("error", res)

    def test_out_of_budget_exits_3_and_says_nothing_was_sent(self):
        self.budget(0)
        res, _ = self.sent("POST")
        with self.assertRaises(cli.Throttled) as caught:
            cli.refuse(res, "create")
        self.assertNotIsInstance(caught.exception, cli.Indeterminate)
        text = str(caught.exception)
        self.assertIn("NOT sent", text)
        self.assertIn(cli.BUDGET_ENV, text)

    def test_a_read_out_of_budget_does_not_claim_a_write(self):
        self.budget(0)
        res, _ = self.sent("GET")
        with self.assertRaises(cli.Throttled) as caught:
            cli.refuse(res)
        self.assertIn("not asked", str(caught.exception))


# ── the whole command, through run(): an honest exit code ───────────────────
class CommandBudgetTest(Budgeted):
    def setUp(self):
        super().setUp()
        self.fake = FakeServer()
        self.real_call = cli.call
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["CLAUDE_PROJECT_DIR"] = self.tmp.name

    def tearDown(self):
        cli.call = self.real_call
        os.environ.pop("CLAUDE_PROJECT_DIR", None)
        self.tmp.cleanup()
        super().tearDown()

    def test_a_say_whose_budget_runs_out_before_the_store_exits_3(self):
        # Every read goes through, then the create finds too little left.
        self.fake.channel("room")
        self.fake.membership("room", "me")

        def call(server, method, path, body=None, query=None, timeout=None):
            if method == "POST" and body["table"] == "messages":
                self.budget(cli.EXIT_RESERVE_SEC + cli.READ_MIN_SEC)
                return self.real_call(server, method, path, body, query,
                                      timeout)
            return self.fake.call(server, method, path, body, query)
        cli.call = call
        with self.assertRaises(cli.Throttled) as caught, \
                redirect_stdout(io.StringIO()), \
                redirect_stderr(io.StringIO()):
            cli.do_say(SERVER, "room", "me", "hello")
        self.assertNotIsInstance(caught.exception, cli.Indeterminate)
        self.assertEqual(self.fake.tables.get("messages", []), [])

    def test_housekeeping_after_the_store_never_changes_the_exit(self):
        # Condition 2: the count update after a stored message runs out of
        # budget. The send already happened: exit 0, and a note.
        self.fake.channel("room")
        self.fake.membership("room", "me")

        def call(server, method, path, body=None, query=None, timeout=None):
            if method == "PATCH" and body["table"] == "channels":
                self.budget(0)
                return self.real_call(server, method, path, body, query,
                                      timeout)
            return self.fake.call(server, method, path, body, query)
        cli.call = call
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            cli.do_say(SERVER, "room", "me", "hello")
        self.assertEqual(len(self.fake.tables["messages"]), 1)
        self.assertIn("NOTE", err.getvalue())


# ── waits that are on purpose ───────────────────────────────────────────────
class LockBudgetTest(Budgeted):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.home = mock.patch.dict(os.environ, {
            "HOME": self.tmp.name,
            "LLM_CHAT_STORE": os.path.join(self.tmp.name, "store")})
        self.home.start()

    def tearDown(self):
        self.home.stop()
        self.tmp.cleanup()
        super().tearDown()

    def test_waiting_for_a_held_lock_stops_with_the_budget(self):
        path = cli.room_lock_path(SERVER, "room")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        holder = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(holder, fcntl.LOCK_EX)
        try:
            self.budget(cli.EXIT_RESERVE_SEC + 0.6)
            began = time.monotonic()
            with self.assertRaises(cli.Throttled) as caught:
                with cli.room_lock(SERVER, "room"):
                    self.fail("the lock is held by someone else")
            took = time.monotonic() - began
        finally:
            os.close(holder)
        self.assertLess(took, 1.5, "it waited out the full lock timeout")
        self.assertIn("Nothing was written", str(caught.exception))
        self.assertIn(cli.BUDGET_ENV, str(caught.exception))

    def test_a_spent_budget_does_not_wait_at_all(self):
        self.budget(0)
        began = time.monotonic()
        with self.assertRaises(cli.Throttled):
            with cli.room_lock(SERVER, "room"):
                self.fail("no time was left to take it")
        self.assertLess(time.monotonic() - began, 0.5)


class ServerWaitBudgetTest(Budgeted):
    """Condition 6. The CLI has no `pending --wait`. The commands that wait
    on purpose are setup's and reload's: start a server and wait for it,
    stop one and wait for its port, run a build step."""

    def test_a_server_that_has_not_answered_when_the_budget_ends_exits_4(self):
        # It was started, so "nothing happened" would be false: 4.
        self.budget(cli.EXIT_RESERVE_SEC + 0.6)
        unreachable = {"error": "no llm_chat server at x", "unreachable": True}
        began = time.monotonic()
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(cli, "ROOT", root), \
                mock.patch.object(cli.subprocess, "Popen", mock.Mock()), \
                mock.patch.object(cli, "call", lambda *a, **k: unreachable):
            with self.assertRaises(cli.Indeterminate) as caught, \
                    redirect_stdout(io.StringIO()):
                cli.launch_server("http://localhost:7999", {})
        self.assertLess(time.monotonic() - began, 3)
        self.assertIn("may still come up", str(caught.exception))

    def test_server_up_never_takes_an_unasked_question_for_yes(self):
        # server_up asks through call(). Out of budget, call() asks nothing,
        # and "no answer that says nobody is there" must not read as up.
        self.budget(0)
        with self.assertRaises(cli.Throttled):
            cli.server_up("http://localhost:7999")

    def test_a_stop_that_outlasts_the_budget_says_it_was_asked(self):
        self.budget(cli.EXIT_RESERVE_SEC + 0.4)
        began = time.monotonic()
        with mock.patch.object(cli.os, "kill", lambda pid, sig: None), \
                mock.patch.object(cli, "server_up", lambda s: True):
            with self.assertRaises(cli.Indeterminate) as caught:
                cli.stop_listener(4242, "http://localhost:7999")
        self.assertLess(time.monotonic() - began, 2)
        self.assertIn("4242", str(caught.exception))

    def test_a_build_step_killed_by_the_budget_exits_4_not_a_traceback(self):
        self.budget(cli.EXIT_RESERVE_SEC + 0.5)
        step = [sys.executable, "-c", "import time; time.sleep(30)"]
        began = time.monotonic()
        with self.assertRaises(cli.Indeterminate) as caught, \
                redirect_stdout(io.StringIO()):
            cli.run_steps([step], dict(os.environ))
        self.assertLess(time.monotonic() - began, 3)
        self.assertIn("budget", str(caught.exception))


class ListenerBudgetTest(Budgeted):
    def test_listeners_are_not_probed_past_the_budget(self):
        self.budget(0)
        probed = []
        with mock.patch.object(cli, "bell_answers",
                               lambda *a: probed.append(a) or True):
            heard = cli.room_listeners("room", ["a", "b"], SERVER)
        self.assertEqual(probed, [])
        self.assertEqual(set(heard), set())

    def test_a_bell_waits_no_longer_than_the_budget(self):
        self.budget(cli.EXIT_RESERVE_SEC + 0.3)
        seen = []

        class Sock:
            def settimeout(self, t):
                seen.append(t)

            def connect(self, path):
                raise OSError("nobody home")

            def close(self):
                pass
        with mock.patch.object(cli.socket, "socket", lambda *a: Sock()):
            cli.ring_bell("room", "me", SERVER, b"1")
        self.assertLessEqual(seen[0], 0.3)


# ── message_count only moves forward ────────────────────────────────────────
class CountForwardTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeServer()
        self.real_call = cli.call
        cli.call = self.fake.call
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["CLAUDE_PROJECT_DIR"] = self.tmp.name

    def tearDown(self):
        cli.call = self.real_call
        os.environ.pop("CLAUDE_PROJECT_DIR", None)
        self.tmp.cleanup()

    def say(self, text="hello"):
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            cli.do_say(SERVER, "room", "me", text)
        return err.getvalue()

    def test_a_late_count_update_never_sets_the_count_back(self):
        # Between storing #1 and moving the count, another sender stored #2
        # and #3 and moved the count to 3. Ours then lands, saying 1.
        chan = self.fake.channel("room")
        self.fake.membership("room", "me")
        real = self.fake.call

        def racing(server, method, path, body=None, query=None, timeout=10):
            if method == "PATCH" and body["table"] == "channels":
                chan["message_count"] = 3
            return real(server, method, path, body, query, timeout)
        cli.call = racing
        err = self.say()
        self.assertEqual(chan["message_count"], 3)
        self.assertNotIn("NOTE", err,
                         "a count already past this one is not a failure")

    def test_a_new_room_still_moves_from_0_to_1(self):
        chan = self.fake.channel("room", message_count=0)
        self.fake.membership("room", "me")
        self.say()
        self.assertEqual(chan["message_count"], 1)

    def test_the_update_only_matches_a_count_below_its_own(self):
        chan = self.fake.channel("room", message_count=0)
        self.fake.membership("room", "me")
        self.say()
        patch = [c for c in self.fake.calls if c[0] == "PATCH"
                 and c[2]["table"] == "channels"][-1]
        where = json.dumps(patch[2]["where"])
        self.assertIn('"lt"', where)
        self.assertIn('"message_count"', where)
        self.assertEqual(chan["message_count"], 1)

    def test_a_count_update_that_really_failed_still_says_so(self):
        self.fake.channel("room")
        self.fake.membership("room", "me")
        real = self.fake.call

        def refused(server, method, path, body=None, query=None, timeout=10):
            if method == "PATCH" and body["table"] == "channels":
                return {"error": "HTTP 500", "body": "boom", "landed": False}
            return real(server, method, path, body, query, timeout)
        cli.call = refused
        err = self.say()
        self.assertIn("count was not moved", err)


# ── the relays hand their deadline over ─────────────────────────────────────
class ChildEnvTest(unittest.TestCase):
    def test_the_child_gets_the_kill_less_the_grace(self):
        env = claim.budgeted(8, {})
        self.assertAlmostEqual(float(env[claim.BUDGET_ENV]),
                               8 - claim.KILL_GRACE_SEC)

    def test_an_inherited_budget_is_replaced_not_passed_on(self):
        env = claim.budgeted(8, {claim.BUDGET_ENV: "999", "KEEP": "1"})
        self.assertEqual(env["KEEP"], "1")
        self.assertAlmostEqual(float(env[claim.BUDGET_ENV]),
                               8 - claim.KILL_GRACE_SEC)

    def test_a_kill_inside_the_grace_hands_over_nothing_left(self):
        env = claim.budgeted(0.5, {})
        self.assertEqual(float(env[claim.BUDGET_ENV]), 0)

    def test_no_kill_means_no_budget_and_none_inherited(self):
        env = claim.budgeted(None, {claim.BUDGET_ENV: "999"})
        self.assertNotIn(claim.BUDGET_ENV, env)

    def test_the_name_is_the_one_the_cli_reads(self):
        self.assertEqual(claim.BUDGET_ENV, cli.BUDGET_ENV)


class Spy:
    """subprocess.run, recording each call's timeout and environment."""

    def __init__(self, code=0, out=""):
        self.calls = []
        self.code, self.out = code, out

    def __call__(self, argv, **kwargs):
        self.calls.append(kwargs)
        code, out = self.code, self.out

        class Done:
            returncode, stdout, stderr = code, out, ""
        return Done()

    def budget(self, i=-1):
        env = self.calls[i].get("env") or {}
        return env.get(claim.BUDGET_ENV)


class FakeSubprocess:
    """The module under test's `subprocess`, never the shared one."""

    TimeoutExpired = subprocess.TimeoutExpired
    DEVNULL = subprocess.DEVNULL

    def __init__(self, run):
        self.run = run


class RelayBudgetTest(unittest.TestCase):
    def check(self, script, call):
        mod = load(script)
        spy = Spy()
        mod.subprocess = FakeSubprocess(spy)
        call(mod)
        self.assertTrue(spy.calls, script)
        for kwargs in spy.calls:
            budget = (kwargs.get("env") or {}).get(claim.BUDGET_ENV)
            self.assertIsNotNone(budget, "%s handed no budget" % script)
            self.assertLess(float(budget), kwargs["timeout"])

    def test_the_delivery_hook(self):
        self.check("llm-chat-deliver", lambda m: m.run(["read", "x"], 5))

    def test_the_waker(self):
        self.check("llm-chat-wake", lambda m: m.run(["read", "x"], 5))

    def test_slack_reads(self):
        self.check("llm-chat-slack", lambda m: m.run_cli(["read", "x"]))

    def test_slack_say(self):
        def say(m):
            with tempfile.TemporaryDirectory() as state:
                m.STATE = state
                with redirect_stderr(io.StringIO()):
                    m.say("room", "me", "hi", key="k")
        self.check("llm-chat-slack", say)

    def test_slack_say_still_speaks_as_a_human(self):
        mod = load("llm-chat-slack")
        spy = Spy()
        mod.subprocess = FakeSubprocess(spy)
        with tempfile.TemporaryDirectory() as state:
            mod.STATE = state
            mod.say("room", "me", "hi")
        self.assertEqual(spy.calls[0]["env"]["LLM_CHAT_SENDER"], "human")

    def test_the_bridge(self):
        def run(m):
            with tempfile.TemporaryDirectory() as project:
                m.run_cli(["read", "x"], project=project)
        self.check("llm-chat-bridge", run)

    def test_the_mcp_server(self):
        self.check("llm-chat-mcp", lambda m: m.run_cli(["pending", "x"], 30))


class HookOwnEnvTest(unittest.TestCase):
    """Condition 1 for a hook: a budget in the hook's own environment was
    meant for something else, and every child it starts would inherit it."""

    def check(self, script):
        with tempfile.TemporaryDirectory() as project, \
                mock.patch.dict(os.environ, {claim.BUDGET_ENV: "0.1",
                                             "CLAUDE_PROJECT_DIR": project}):
            # Loaded HERE: the hook fixes its project dir at import, and one
            # loaded outside would write its marks into this repo.
            mod = load(script)
            seen = []
            real = mod.main

            stdin = sys.stdin
            sys.stdin = io.StringIO("{}")
            try:
                with redirect_stdout(io.StringIO()), \
                        redirect_stderr(io.StringIO()):
                    try:
                        real()
                    except SystemExit:
                        pass
                seen.append(os.environ.get(claim.BUDGET_ENV))
            finally:
                sys.stdin = stdin
        self.assertEqual(seen, [None], script)

    def test_the_delivery_hook_drops_one_it_inherited(self):
        self.check("llm-chat-deliver")


# ── MCP: a killed child is never "REFUSED" ──────────────────────────────────
class McpKillTest(unittest.TestCase):
    def setUp(self):
        self.mod = load("llm-chat-mcp")

    def killed(self, argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"),
                                        output=b"partial", stderr=b"")

    def call(self, name, arguments):
        self.mod.subprocess = FakeSubprocess(self.killed)
        reply = self.mod.dispatch({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}})
        return reply["result"]["content"][0]["text"]

    def test_a_tool_that_can_write_says_it_may_have_landed(self):
        text = self.call("say", {"channel": "room", "text": "hi"})
        self.assertTrue(text.startswith("exit 4:"), text)

    def test_a_tool_that_only_reads_says_retry(self):
        # Condition 4: "it may have written" is false for a read.
        text = self.call("pending", {"channel": "room"})
        self.assertTrue(text.startswith("exit 3:"), text)

    def test_a_peek_only_reads_and_a_read_moves_a_cursor(self):
        self.assertTrue(self.call("read", {"channel": "room", "peek": True})
                        .startswith("exit 3:"))
        self.assertTrue(self.call("read", {"channel": "room"})
                        .startswith("exit 4:"))

    def test_the_partial_output_is_still_returned(self):
        self.assertIn("partial", self.call("pending", {"channel": "room"}))

    def test_read_only_is_declared_in_the_tool_table_itself(self):
        # One list, in the table that already declares each tool's timeout.
        declared = {t["name"] for t in self.mod.TOOLS
                    if t.get("read_only") is True}
        self.assertEqual(declared, {"pending", "owed", "channels", "invite",
                                    "who", "fingerprint", "version"})

    def test_the_declaration_is_not_sent_to_clients(self):
        listed = self.mod.dispatch({"jsonrpc": "2.0", "id": 1,
                                    "method": "tools/list"})
        for tool in listed["result"]["tools"]:
            self.assertNotIn("read_only", tool)


if __name__ == "__main__":
    unittest.main()
