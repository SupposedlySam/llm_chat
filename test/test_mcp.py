"""The MCP server: JSON-RPC framing over stdio, and the tool table it exposes.

Shells out to the CLI through one seam, `run_cli`, exactly as bin/llm_chat
shells out to zonai through one seam, `call` — so a test replaces that single
function instead of the shared `subprocess` module, and never risks leaking a
stub into a test file that runs after it.
"""
import argparse
import io
import json
import os
import subprocess as real_subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import load  # noqa: E402


class RunCli:
    """Stands in for run_cli(argv, timeout, stdin_text=None) -> (code, text).

    THE SIGNATURE HAS TO TRACK THE SEAM. When `run_cli` grew `stdin_text`,
    this did not, and every one of the 58 tests that route through it failed
    with `IndexError: list index out of range` — the TypeError was raised
    inside `dispatch`, turned into a JSON-RPC error response, and `calls`
    stayed empty. Fifty-eight identical index errors and not one of them
    named an argument, which is the cost of a double that can go out of date
    silently: the failure is loud but says nothing about its cause.
    """

    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.calls = []

    def __call__(self, argv, timeout, stdin_text=None):
        self.calls.append((argv, timeout, stdin_text))
        if self.outputs:
            return self.outputs.pop(0)
        return 0, ""


class McpTestCase(unittest.TestCase):
    def setUp(self):
        self.mod = load("llm-chat-mcp")

    def dispatch(self, message):
        return self.mod.dispatch(message)

    def call(self, name, arguments):
        """Dispatch a tools/call and return the argv the (faked) CLI saw."""
        return self.call_fully(name, arguments)[0]

    def call_fully(self, name, arguments):
        """(argv, stdin_text) — for the verbs that carry prose on stdin."""
        fake = RunCli((0, "ok"))
        self.mod.run_cli = fake
        self.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": name, "arguments": arguments}})
        argv, _timeout, stdin_text = fake.calls[0]
        return argv, stdin_text

    def run_main(self, *messages):
        payload = "".join(json.dumps(m) + "\n" for m in messages)
        out = io.StringIO()
        stdin = sys.stdin
        sys.stdin = io.StringIO(payload)
        try:
            with redirect_stdout(out):
                code = self.mod.main()
        finally:
            sys.stdin = stdin
        lines = [ln for ln in out.getvalue().splitlines() if ln.strip()]
        return code, [json.loads(ln) for ln in lines]


class InitializeTest(McpTestCase):
    def test_echoes_the_requested_protocol_version(self):
        resp = self.dispatch({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                              "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(resp["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(resp["result"]["serverInfo"]["name"], "llm_chat")
        self.assertEqual(resp["result"]["capabilities"], {"tools": {}})

    def test_falls_back_to_a_default_version_when_none_is_given(self):
        resp = self.dispatch({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                              "params": {}})
        self.assertEqual(resp["result"]["protocolVersion"],
                         self.mod.DEFAULT_PROTOCOL_VERSION)

    def test_never_claims_a_version_it_does_not_speak(self):
        """The server echoed ANY requested version, so a client asking for
        the handshake-free 2026-07-28 revision was told yes by a server that
        speaks only the handshake era. It must answer its own latest."""
        for asked in ("2026-07-28", "1999-01-01", "", None, 7):
            with self.subTest(asked=asked):
                resp = self.dispatch({"jsonrpc": "2.0", "id": 1,
                                      "method": "initialize",
                                      "params": {"protocolVersion": asked}})
                self.assertEqual(resp["result"]["protocolVersion"], "2025-11-25")

    def test_answers_every_supported_version_as_asked(self):
        for asked in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
            with self.subTest(asked=asked):
                resp = self.dispatch({"jsonrpc": "2.0", "id": 1,
                                      "method": "initialize",
                                      "params": {"protocolVersion": asked}})
                self.assertEqual(resp["result"]["protocolVersion"], asked)

    def test_a_discover_probe_reads_as_legacy(self):
        """A 2026-07-28 client probes stdio with server/discover and falls
        back to initialize on any error that is not a modern one. This
        server must keep giving it that error until it implements the
        revision; a -32022 here would tell the client NOT to fall back."""
        resp = self.dispatch({"jsonrpc": "2.0", "id": 9,
                              "method": "server/discover", "params": {}})
        self.assertEqual(resp["error"]["code"], -32601)


class PingTest(McpTestCase):
    def test_replies_with_an_empty_result(self):
        resp = self.dispatch({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(resp["result"], {})


class ToolsListTest(McpTestCase):
    def test_lists_the_expected_tool_set(self):
        """A fixture of the PUBLISHED surface — adding or removing a tool is a
        change to what clients see, so it should not be silent. It is not a
        check that the CLI and the tool table agree; that is
        CliCorrespondenceTest below, which asks the real parser."""
        resp = self.dispatch({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        names = {t["name"] for t in resp["result"]["tools"]}
        self.assertEqual(names, {
            "open", "join", "setup", "say", "sync", "mode", "pending", "read",
            "leave", "owed", "delete", "close", "reopen", "invite", "channels",
            "briefing", "topic", "identify", "doctor", "who", "fingerprint",
            "version", "reload", "maintenance",
        })

    def test_every_tool_carries_a_description_and_object_schema(self):
        resp = self.dispatch({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        for tool in resp["result"]["tools"]:
            self.assertTrue(tool["description"])
            self.assertEqual(tool["inputSchema"]["type"], "object")


class DispatchTest(McpTestCase):
    def test_a_notification_gets_no_response_even_for_a_known_method(self):
        self.assertIsNone(self.dispatch({"jsonrpc": "2.0", "method": "ping"}))

    def test_a_notification_for_an_unknown_method_still_gets_no_response(self):
        self.assertIsNone(self.dispatch({"jsonrpc": "2.0", "method": "nope"}))

    def test_an_unknown_method_on_a_request_is_a_protocol_error(self):
        resp = self.dispatch({"jsonrpc": "2.0", "id": 9, "method": "nope"})
        self.assertEqual(resp["error"]["code"], -32601)

    def test_a_malformed_call_is_an_internal_error_not_a_crash(self):
        resp = self.dispatch({"jsonrpc": "2.0", "id": 10, "method": "tools/call",
                              "params": {"name": "say", "arguments": "oops"}})
        self.assertEqual(resp["error"]["code"], -32603)


class ToolsCallTest(McpTestCase):
    def test_unknown_tool_name_is_a_protocol_error(self):
        resp = self.dispatch({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                              "params": {"name": "nope", "arguments": {}}})
        self.assertEqual(resp["error"]["code"], -32602)

    def test_a_missing_required_argument_is_a_protocol_error(self):
        resp = self.dispatch({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                              "params": {"name": "say",
                                        "arguments": {"text": "hi"}}})
        self.assertEqual(resp["error"]["code"], -32602)
        self.assertIn("channel", resp["error"]["message"])

    def test_a_successful_call_is_not_flagged_as_an_error(self):
        fake = RunCli((0, "sent #1 to room as me"))
        self.mod.run_cli = fake
        resp = self.dispatch({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                              "params": {"name": "say",
                                        "arguments": {"channel": "room",
                                                      "text": "hi",
                                                      "identity": "me"}}})
        self.assertFalse(resp["result"]["isError"])
        self.assertIn("sent #1", resp["result"]["content"][0]["text"])
        self.assertEqual(fake.calls[0][0],
                         ["say", "room", "--file", "-", "--as", "me"])

    def test_a_nonzero_exit_is_flagged_as_an_error(self):
        self.mod.run_cli = RunCli((1, "room is closed"))
        resp = self.dispatch({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                              "params": {"name": "say",
                                        "arguments": {"channel": "room",
                                                      "text": "hi"}}})
        self.assertTrue(resp["result"]["isError"])

    def test_WHICH_failure_it_was_survives_the_boolean(self):
        """showrunner's defect, one layer out from where they reported it.

        The protocol's only status is `isError`, so every exit code collapsed
        into a boolean here: 1 (something owed), 2 (COULD NOT LOOK), 3
        (throttled) and 5 (unreachable) were ONE value. Those call for
        opposite responses — stop, look again, wait, go start the server —
        and the whole exit-code contract exists to keep them apart.

        A gate that cannot tell "you owe nothing" from "I could not look"
        fails open in silence, which is issue #1 in this repo.
        """
        for code, expected in ((2, "COULD NOT LOOK"),
                               (3, "THROTTLED"),
                               (5, "UNREACHABLE"),
                               (1, "REFUSED")):
            with self.subTest(exit=code):
                self.mod.run_cli = RunCli((code, "the payload"))
                resp = self.dispatch({"jsonrpc": "2.0", "id": 70 + code,
                                      "method": "tools/call",
                                      "params": {"name": "owed",
                                                 "arguments": {}}})
                text = resp["result"]["content"][0]["text"]
                self.assertTrue(resp["result"]["isError"])
                self.assertIn("exit %d" % code, text)
                self.assertIn(expected, text)
                self.assertIn("the payload", text,
                              "the outcome must not replace the answer")

    def test_a_code_with_no_written_meaning_still_carries_the_NUMBER(self):
        """A missing entry degrades to the bare number, which is still more
        than a boolean. The table is a convenience, not the mechanism."""
        self.mod.run_cli = RunCli((42, "something"))
        resp = self.dispatch({"jsonrpc": "2.0", "id": 79, "method": "tools/call",
                              "params": {"name": "owed", "arguments": {}}})
        self.assertIn("exit 42", resp["result"]["content"][0]["text"])

    def test_a_SUCCESSFUL_call_says_nothing_extra(self):
        """Paired, and the reason this is not just noise on every call: a
        line printed every time is a line nobody reads, which is how a signal
        stops being one."""
        self.mod.run_cli = RunCli((0, "nothing owed"))
        resp = self.dispatch({"jsonrpc": "2.0", "id": 80, "method": "tools/call",
                              "params": {"name": "owed", "arguments": {}}})
        self.assertEqual(resp["result"]["content"][0]["text"], "nothing owed")

    def test_empty_output_still_produces_content(self):
        self.mod.run_cli = RunCli((0, "   "))
        resp = self.dispatch({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                              "params": {"name": "channels", "arguments": {}}})
        self.assertEqual(resp["result"]["content"][0]["text"], "(no output)")

    def test_the_server_flag_is_threaded_before_the_subcommand(self):
        fake = RunCli((0, "ok"))
        self.mod.run_cli = fake
        self.dispatch({"jsonrpc": "2.0", "id": 11, "method": "tools/call",
                       "params": {"name": "channels",
                                 "arguments": {"server": "http://x:1"}}})
        self.assertEqual(fake.calls[0][0], ["--server", "http://x:1", "channels"])
        self.assertEqual(fake.calls[0][1], self.mod.TOOLS_BY_NAME["channels"]["timeout"])


class ArgvBuildersTest(McpTestCase):
    """Every optional flag, at least once, so its branch is exercised and not
    just present."""

    def test_open_with_every_optional_field(self):
        argv = self.call("open", {"channel": "c", "identity": "me",
                                  "broadcast": True, "topic": "t",
                                  "briefing": "rules", "max_messages": 50})
        self.assertEqual(argv, ["open", "c", "--as", "me", "--broadcast",
                                "--topic", "t", "--briefing", "rules",
                                "--max-messages", "50"])

    def test_open_bare(self):
        self.assertEqual(self.call("open", {"channel": "c"}), ["open", "c"])

    def test_join_with_every_optional_field(self):
        argv = self.call("join", {"channel": "c", "identity": "me",
                                  "topic": "t", "max_messages": 50})
        self.assertEqual(argv, ["join", "c", "--as", "me", "--topic", "t",
                                "--max-messages", "50"])

    def test_setup_with_every_optional_field(self):
        argv = self.call("setup", {"channel": "c", "identity": "me",
                                   "topic": "t", "max_messages": 50,
                                   "in_checkout": True})
        self.assertEqual(argv, ["setup", "c", "--as", "me", "--topic", "t",
                                "--max-messages", "50", "--in-checkout"])

    def test_say_with_text_only(self):
        """The text goes on STDIN, not in argv — see ProseReachesTheCliAsData.
        Asserted here too because this is where somebody reads the argv shape
        of every verb, and a reader who found `hi` in this list would
        reasonably conclude prose still travels that way."""
        argv, stdin = self.call_fully("say", {"channel": "c", "text": "hi"})
        self.assertEqual(argv, ["say", "c", "--file", "-"])
        self.assertEqual(stdin, "hi")

    def test_say_with_file_instead_of_text(self):
        argv, stdin = self.call_fully("say", {"channel": "c",
                                              "file": "/tmp/msg.txt"})
        self.assertEqual(argv, ["say", "c", "--file", "/tmp/msg.txt"])
        self.assertIsNone(stdin)

    def test_say_addressed_to_specific_identities(self):
        argv, stdin = self.call_fully("say", {"channel": "c", "text": "hi",
                                              "to": "a,b"})
        self.assertEqual(argv, ["say", "c", "--file", "-", "--to", "a,b"])
        self.assertEqual(stdin, "hi")

    def test_say_to_all(self):
        argv = self.call("say", {"channel": "c", "text": "hi", "to_all": True})
        self.assertEqual(argv, ["say", "c", "--file", "-", "--to-all"])

    def test_say_to_none(self):
        argv = self.call("say", {"channel": "c", "text": "hi", "to_none": True})
        self.assertEqual(argv, ["say", "c", "--file", "-", "--to-none"])

    def test_sync_takes_no_arguments(self):
        self.assertEqual(self.call("sync", {}), ["sync"])

    def test_mode_with_yes_and_identity(self):
        argv = self.call("mode", {"channel": "c", "mode": "broadcast",
                                  "identity": "me", "yes": True})
        self.assertEqual(argv, ["mode", "c", "broadcast", "--as", "me", "--yes"])

    def test_mode_bare(self):
        argv = self.call("mode", {"channel": "c", "mode": "ordinary"})
        self.assertEqual(argv, ["mode", "c", "ordinary"])

    def test_pending(self):
        argv = self.call("pending", {"channel": "c", "identity": "me"})
        self.assertEqual(argv, ["pending", "c", "--as", "me"])

    def test_read_with_peek_all_and_json(self):
        argv = self.call("read", {"channel": "c", "identity": "me",
                                  "peek": True, "all": True, "json": True})
        self.assertEqual(argv, ["read", "c", "--as", "me", "--peek", "--all",
                                "--json"])

    def test_read_bare(self):
        self.assertEqual(self.call("read", {"channel": "c"}), ["read", "c"])

    def test_leave_without_identity(self):
        self.assertEqual(self.call("leave", {"channel": "c"}), ["leave", "c"])

    def test_leave_with_identity(self):
        argv = self.call("leave", {"channel": "c", "identity": "me"})
        self.assertEqual(argv, ["leave", "c", "--as", "me"])

    def test_leave_with_ask(self):
        argv = self.call("leave", {"channel": "c", "ask": True})
        self.assertEqual(argv, ["leave", "c", "--ask"])

    def test_reopen_without_max_messages(self):
        self.assertEqual(self.call("reopen", {"channel": "c"}),
                         ["reopen", "c"])

    def test_reopen_with_max_messages(self):
        argv = self.call("reopen", {"channel": "c", "max_messages": 300})
        self.assertEqual(argv, ["reopen", "c", "--max-messages", "300"])

    def test_invite(self):
        self.assertEqual(self.call("invite", {"channel": "c"}), ["invite", "c"])

    def test_channels_with_json_and_all(self):
        argv = self.call("channels", {"json": True, "all": True})
        self.assertEqual(argv, ["channels", "--json", "--all"])

    def test_channels_bare(self):
        self.assertEqual(self.call("channels", {}), ["channels"])

    def test_briefing_with_text(self):
        argv, stdin = self.call_fully("briefing", {"channel": "c",
                                                   "text": "be nice",
                                                   "identity": "me"})
        self.assertEqual(argv, ["briefing", "c", "--file", "-", "--as", "me"])
        self.assertEqual(stdin, "be nice")

    def test_briefing_with_file(self):
        argv = self.call("briefing", {"channel": "c", "file": "/tmp/rules.md"})
        self.assertEqual(argv, ["briefing", "c", "--file", "/tmp/rules.md"])

    def test_identify(self):
        self.assertEqual(self.call("identify", {"identity": "me"}),
                         ["identify", "me"])

    def test_doctor(self):
        self.assertEqual(self.call("doctor", {}), ["doctor"])

    def test_close(self):
        self.assertEqual(
            self.call("close", {"channel": "room", "reason": "it is done"}),
            ["close", "room", "--reason", "it is done"])

    def test_close_carries_the_identity(self):
        self.assertEqual(
            self.call("close", {"channel": "room", "reason": "done",
                                "identity": "me"}),
            ["close", "room", "--reason", "done", "--as", "me"])

    def test_close_without_a_reason_is_refused_before_the_CLI(self):
        """The CLI would refuse it too, but a tool call that reaches argv and
        comes back an argparse error tells the model it called the CLI wrong
        rather than that it omitted a required field — which is #26's failure
        mode one layer up."""
        with self.assertRaises(Exception):
            self.call("close", {"channel": "room"})

    def test_who(self):
        self.assertEqual(self.call("who", {}), ["who"])

    def test_who_json(self):
        self.assertEqual(self.call("who", {"as_json": True}),
                         ["who", "--json"])

    def test_version(self):
        self.assertEqual(self.call("version", {}), ["version"])

    def test_version_json(self):
        self.assertEqual(self.call("version", {"as_json": True}),
                         ["version", "--json"])

    def test_fingerprint_of_a_specific_tree(self):
        argv = self.call("fingerprint", {"of": "/some/checkout"})
        self.assertEqual(argv, ["fingerprint", "--of", "/some/checkout"])

    def test_fingerprint_bare(self):
        self.assertEqual(self.call("fingerprint", {}), ["fingerprint"])

    def test_reload_bare(self):
        self.assertEqual(self.call("reload", {}), ["reload"])

    def test_reload_with_force_and_i_know(self):
        argv = self.call("reload", {"force": True, "i_know": True})
        self.assertEqual(argv, ["reload", "--force", "--i-know"])


class RunCliTest(McpTestCase):
    """run_cli's own internals — the only tests here that touch `subprocess`,
    and only as an attribute on THIS loaded module, never the shared one."""

    def test_stdin_is_devnull_so_a_file_dash_cannot_hang_or_race(self):
        """`say --file -` and `briefing --file -` read the CLI's stdin. Left
        unset, that is inherited from THIS server's own stdin — the same pipe
        `main()` reads JSON-RPC frames from — so a client passing file: "-"
        would race this process's read loop against the child's on the same
        fd. DEVNULL turns that into a harmless immediate EOF instead."""
        captured = {}

        def fake_run(cmd, **kwargs):
            captured.update(kwargs)

            class FakeResult:
                stdout, stderr, returncode = "ok", "", 0
            return FakeResult()

        self.mod.subprocess = type("Sub", (), {
            "run": staticmethod(fake_run),
            "DEVNULL": real_subprocess.DEVNULL,
            "TimeoutExpired": real_subprocess.TimeoutExpired,
        })
        self.mod.run_cli(["channels"], 5)
        self.assertEqual(captured.get("stdin"), real_subprocess.DEVNULL)

    def test_a_timeout_is_reported_rather_than_raised(self):
        def explode(*a, **kw):
            raise real_subprocess.TimeoutExpired(cmd="x", timeout=1)

        self.mod.subprocess = type("Sub", (), {
            "run": staticmethod(explode),
            "DEVNULL": real_subprocess.DEVNULL,
            "TimeoutExpired": real_subprocess.TimeoutExpired,
        })
        code, text = self.mod.run_cli(["channels"], 1)
        # None, not 1: a killed child said nothing, and 1 is REFUSED. Which
        # code the caller sees is the tool's call (test_budget.McpKillTest).
        self.assertIsNone(code)
        self.assertIn("timed out", text)

    def test_stdout_and_stderr_are_combined_in_order(self):
        class FakeResult:
            stdout = "out\n"
            stderr = "err\n"
            returncode = 3

        self.mod.subprocess = type("Sub", (), {
            "run": staticmethod(lambda *a, **kw: FakeResult()),
            "DEVNULL": real_subprocess.DEVNULL,
        })
        code, text = self.mod.run_cli(["channels"], 5)
        self.assertEqual(code, 3)
        self.assertEqual(text, "out\nerr\n")


class MainLoopTest(McpTestCase):
    def test_reads_one_message_per_line_and_replies_per_request(self):
        code, responses = self.run_main(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["id"], 1)

    def test_blank_lines_between_messages_are_skipped(self):
        out = io.StringIO()
        stdin = sys.stdin
        sys.stdin = io.StringIO(
            "\n\n" + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n")
        try:
            with redirect_stdout(out):
                code = self.mod.main()
        finally:
            sys.stdin = stdin
        self.assertEqual(code, 0)
        self.assertEqual(len(out.getvalue().strip().splitlines()), 1)

    def test_unparseable_json_is_ignored_not_fatal(self):
        out = io.StringIO()
        stdin = sys.stdin
        sys.stdin = io.StringIO(
            "not json\n" + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n")
        try:
            with redirect_stdout(out):
                code = self.mod.main()
        finally:
            sys.stdin = stdin
        self.assertEqual(code, 0)
        self.assertEqual(len(out.getvalue().strip().splitlines()), 1)

    def test_a_json_scalar_line_is_ignored(self):
        out = io.StringIO()
        stdin = sys.stdin
        sys.stdin = io.StringIO(
            "42\n" + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n")
        try:
            with redirect_stdout(out):
                code = self.mod.main()
        finally:
            sys.stdin = stdin
        self.assertEqual(code, 0)
        self.assertEqual(len(out.getvalue().strip().splitlines()), 1)


class CliCorrespondenceTest(McpTestCase):
    """The MCP server and the CLI, checked against each other rather than
    against each other's descriptions.

    Every other test in this file replaces `run_cli` and asserts the argv a
    builder produced against a fixture written beside it. Both come from the
    same belief about what bin/llm_chat accepts, so they agree with each other
    no matter what the CLI actually does: rename a flag there and all of them
    stay green while every real MCP call fails. The two tests here are the
    only ones that consult the real parser, so they are the only ones that can
    notice the two halves drifting apart.
    """

    # Verbs deliberately not exposed over MCP. Empty, and an entry here should
    # have to be argued for — the reason to leave one out is that it cannot
    # work over MCP, not that nobody got to it.
    # restart-server stops the server every agent on the machine is using.
    # A typed command, deliberately, not a tool a model reaches for mid-turn.
    # restrict confines ANOTHER project, and is called by an orchestrator's
    # program at spawn and gc. A tool every model sees mid-turn is the wrong
    # shape for a verb whose whole point is limiting what models may do.
    # secret moves secret material, and a tool call's arguments and result
    # are the model's context and transcript: the one place it must not go.
    # It reads from a hidden prompt or a pipe, which only a shell has.
    # self moves the clone, and so the code every agent wired to it runs
    # (#52). It is for a host app installing a tested version, run as a
    # command, not something a model reaches for mid-turn.
    NOT_EXPOSED = {"restart-server", "restrict", "secret", "self"}

    def setUp(self):
        super().setUp()
        self.parser = load("llm_chat").build_parser()

    def maximal(self, tool, skip=()):
        """Every property in a tool's OWN schema, valued by its declared type.

        This was a hand-written dict, which made the tests below only as
        complete as a fixture somebody remembered to update. `leave` gained an
        `ask` property and the dict did not, so the flag it emits was never
        emitted here and the check silently stopped covering it — the same
        fixture-written-from-the-same-belief failure this whole class exists to
        catch, one level up, in the thing doing the catching.

        Read off the schema, a property is exercised the moment it is
        declared. Values need only be well-formed: combinations the CLI refuses
        for other reasons (to with to_all) still PARSE, and that exclusivity is
        enforced after parsing and covered where it lives.

        THE ONE EXCEPTION IS `EXCLUSIVE`, and it is read from the module
        rather than restated here. `say`/`briefing` route `text` through
        stdin as `--file -`, so text-with-file is refused at BUILD time now
        instead of by the parser — a fixture that set both would raise before
        producing any argv. Keeping the pair list in bin/llm-chat-mcp means
        this cannot drift from what is enforced, which is precisely the
        failure this class exists to catch: a belief written down twice, of
        which only one copy gets updated.
        """
        args = {}
        for name, spec in tool["schema"]["properties"].items():
            if name in skip:
                continue
            if "enum" in spec:
                args[name] = spec["enum"][0]
            elif spec.get("type") == "boolean":
                args[name] = True
            elif spec.get("type") == "integer":
                args[name] = 5
            else:
                args[name] = "x"
        # Keep the FIRST of any mutually exclusive group that survived `skip`,
        # so the fixture still exercises one of them rather than dropping both.
        for group in (self.mod.EXCLUSIVE.get(tool["name"]) or (),):
            present = [p for p in group if p in args]
            for extra in present[1:]:
                del args[extra]
        return args

    def argv_for(self, tool, skip=()):
        args = self.maximal(tool, skip)
        return self.mod._server_argv(args) + tool["build"](args)

    def cli_verbs(self):
        for action in self.parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                return set(action.choices)
        self.fail("the CLI parser has no subcommands")

    def test_every_cli_verb_is_exposed_as_a_tool(self):
        """Named for what it checks. The tool list this replaces was a set
        literal copied by hand, so a verb added to the CLI left it green and
        the MCP silently short of a tool."""
        self.assertEqual(self.cli_verbs() - self.NOT_EXPOSED,
                         set(self.mod.TOOLS_BY_NAME))

    def test_every_built_argv_is_accepted_by_the_real_parser(self):
        """argparse rejects an unknown or misspelled flag before any handler
        runs, so this fails on exactly the drift the argv fixtures cannot
        see."""
        for tool in self.mod.TOOLS:
            argv = self.argv_for(tool)
            with self.subTest(tool=tool["name"], argv=argv):
                try:
                    with redirect_stderr(io.StringIO()):
                        self.parser.parse_args(argv)
                except SystemExit:
                    self.fail("the CLI rejects the argv the %s tool builds: %s"
                              % (tool["name"], " ".join(argv)))

    def test_every_DECLARED_property_actually_reaches_the_argv(self):
        """A property in the schema that no builder reads is worse than a
        missing one.

        The schema is what the model sees, so a declared-but-ignored field is
        an instruction to pass something that then does nothing — silently.
        `say --to-none` arriving as a no-op does not fail, it just wakes
        everybody, and neither end can tell it was dropped. Nothing else here
        would notice: the argv fixtures only assert what the builder DOES
        emit, never that everything offered was.
        """
        for tool in self.mod.TOOLS:
            required = set(tool["schema"].get("required") or ())
            group = self.mod.EXCLUSIVE.get(tool["name"]) or ()
            for name in tool["schema"]["properties"]:
                if name in required:
                    continue      # its absence is refused, which is different
                with self.subTest(tool=tool["name"], property=name):
                    if name in group:
                        # WITH-vs-WITHOUT CANNOT WORK HERE, and the check was
                        # right to say so: the fixture keeps one member of an
                        # exclusive pair, so removing `file` leaves `text`,
                        # which builds the identical argv. That is not `file`
                        # being ignored — it is `text` standing in for it.
                        #
                        # The question that still has an answer is whether the
                        # builder DISTINGUISHES them, so each is given alone
                        # and the two argvs must differ.
                        others = [p for p in group if p != name]
                        mine = self.argv_for(tool, skip=tuple(others))
                        theirs = self.argv_for(tool, skip=(name,))
                        self.assertNotEqual(
                            mine, theirs,
                            "the %s tool builds the same argv for %r as for "
                            "%s, so one of them is not read"
                            % (tool["name"], name, " or ".join(map(repr,
                                                                   others))))
                        continue
                    self.assertNotEqual(
                        self.argv_for(tool), self.argv_for(tool, skip=(name,)),
                        "the %s tool declares %r and builds the same argv "
                        "with or without it" % (tool["name"], name))


class ExpiryReturnsWhatItHad(McpTestCase):
    """A diagnostic that only completes when nothing is wrong.

    Reported against `doctor`: it expired at the wrapper's 15s where the CLI
    answered in 2.4s, and the caller got one sentence about a deadline in
    place of the diagnosis that had already been printed. These tests drive
    the REAL `run_cli` against a real child process, because the whole defect
    lives in the two lines where `subprocess` hands back partial output and
    the wrapper drops it — a faked `run_cli` cannot see it at all.
    """

    def child(self, code):
        """Run real `run_cli` against a python child, via the CLI seam."""
        self.mod.CLI = "-c"
        # argv[0] becomes the -c program; `sys.executable -c <program>`.
        return self.mod.run_cli([code], timeout=2)

    def test_partial_output_SURVIVES_the_deadline(self):
        code, text = self.child(
            "import time\nfor i in range(3): print('finding %d' % i)\n"
            "time.sleep(30)\n")
        self.assertIsNone(code)       # killed: the tool decides 3 or 4
        for i in range(3):
            self.assertIn("finding %d" % i, text,
                          "the child printed it before the deadline and the "
                          "wrapper threw it away:\n%s" % text)

    def test_the_partial_output_comes_BEFORE_the_excuse(self):
        """A client that truncates must keep the answer, not the apology."""
        _, text = self.child(
            "import time\nprint('THE DIAGNOSIS')\ntime.sleep(30)\n")
        self.assertLess(text.index("THE DIAGNOSIS"), text.index("timed out"),
                        "the deadline notice was rendered first:\n%s" % text)

    def test_it_is_MARKED_partial_and_not_passed_off_as_complete(self):
        _, text = self.child(
            "import time\nprint('half an answer')\ntime.sleep(30)\n")
        self.assertIn("PARTIAL", text)

    def test_producing_NOTHING_says_so_rather_than_reading_as_no_output(self):
        _, text = self.child("import time\ntime.sleep(30)\n")
        self.assertIn("timed out", text)
        self.assertIn("no output at all", text)

    def test_BYTES_from_the_expiry_do_not_raise(self):
        """`text=True` is not honoured on the timeout path.

        `subprocess.run` decodes on the normal return only; on expiry it
        attaches the drained pipes RAW, so `expiry.stdout` is `bytes` even
        with `text=True` set. The obvious one-line rescue concatenates that
        with a str notice and raises TypeError — inside the handler for a
        call that was already failing. Guarded here because the failure is
        invisible until the day a tool actually expires.
        """
        self.assertEqual(self.mod._decode(b"bytes in"), "bytes in")
        self.assertEqual(self.mod._decode("str in"), "str in")
        self.assertEqual(self.mod._decode(None), "")
        self.assertEqual(self.mod._decode(b"\xff bad utf8"), "� bad utf8")

    def test_the_rescue_CAN_FIRE_because_the_child_is_unbuffered(self):
        """The guard that could not fire.

        Python block-buffers stdout when it is a pipe, and `capture_output`
        makes it one — so without PYTHONUNBUFFERED a killed child has written
        NOTHING to the pipe however much it printed, and every assertion
        above would pass vacuously against an empty string. Measured both
        ways when this was written:

            inherited            TimeoutExpired.stdout is None
            PYTHONUNBUFFERED=1   TimeoutExpired.stdout is b'line 0\\n...'

        This asserts the cause rather than the symptom, so that deleting the
        `env=` from run_cli fails HERE, naming the reason, instead of failing
        four tests above with an empty diff.
        """
        seen = {}
        real_run = real_subprocess.run

        def spy(argv, **kw):
            seen.update(kw.get("env") or {})
            return real_run(argv, **kw)

        self.mod.subprocess.run = spy
        try:
            self.child("import time\nprint('x')\ntime.sleep(30)\n")
        finally:
            self.mod.subprocess.run = real_run
        self.assertEqual(seen.get("PYTHONUNBUFFERED"), "1",
                         "the child inherits block-buffered stdout, so the "
                         "partial-output rescue above can never fire")


class ProseReachesTheCliAsData(McpTestCase):
    """The documented safe path was the refused one.

    llms.txt tells an agent to pass `text` to this tool rather than
    `file: "-"`, precisely because a tool call is a list of arguments and
    never meets a shell. The CLI then refused it: its prose guard fires on
    length-or-newline, and its stated premise is that "prose passed on a
    command line has already been through a SHELL before this program
    starts" — which is false for `subprocess.run([...])`.

    So the guard was right about the hazard, wrong about this caller, and the
    consumer who reported it (balooga-owner) had to write a temp file to say
    something ordinary. The fix routes `text` through stdin so the premise is
    SATISFIED rather than exempted: the prose genuinely never appears in argv.
    """

    LONG = ("line one with prose in it\n" * 40)[:1001]

    def test_the_prose_is_NOT_in_argv(self):
        """The property the whole fix rests on. If the text is in argv, the
        guard is right to refuse it and no amount of trusting a flag would
        make it safe."""
        argv = self.mod._build_say({"channel": "room", "text": self.LONG})
        self.assertNotIn(self.LONG, argv)
        self.assertFalse([a for a in argv if "line one with prose" in a],
                         "the message body is still on the command line")
        self.assertEqual(argv, ["say", "room", "--file", "-"])

    def test_the_prose_goes_to_STDIN_instead(self):
        self.assertEqual(
            self.mod._prose_stdin({"channel": "room", "text": self.LONG}),
            self.LONG)

    def test_a_named_FILE_still_goes_as_a_path_with_no_stdin(self):
        """`file:` names something the CLI opens itself; feeding stdin as
        well would be a second message nobody asked for."""
        argv = self.mod._build_say({"channel": "room", "file": "/tmp/msg"})
        self.assertEqual(argv, ["say", "room", "--file", "/tmp/msg"])
        self.assertIsNone(
            self.mod._prose_stdin({"channel": "room", "file": "/tmp/msg"}))

    def test_BOTH_text_and_file_is_refused_as_a_call_shape_error(self):
        """Previously the CLI caught this. Now the text becomes `--file -`,
        so both would emit two `--file` flags — refused, but for a reason
        that describes the argv rather than the call."""
        for verb in ("say", "briefing"):
            with self.subTest(tool=verb):
                with self.assertRaises(self.mod.ToolError) as caught:
                    self.mod.TOOLS_BY_NAME[verb]["build"](
                        {"channel": "room", "text": "a", "file": "/tmp/b"})
                self.assertIn("not both", str(caught.exception))

    def test_briefing_carries_prose_the_same_way(self):
        argv = self.mod._build_briefing({"channel": "room",
                                         "text": self.LONG})
        self.assertEqual(argv[:4], ["briefing", "room", "--file", "-"])
        self.assertNotIn(self.LONG, argv)

    def test_both_prose_tools_DECLARE_a_stdin_feeder(self):
        """A builder that emits `--file -` while its tool declares no stdin
        sends an EMPTY message and reports success — the exact silent-success
        shape this repo keeps removing."""
        for verb in ("say", "briefing"):
            with self.subTest(tool=verb):
                self.assertIs(self.mod.TOOLS_BY_NAME[verb].get("stdin"),
                              self.mod._prose_stdin)

    def test_NO_OTHER_TOOL_feeds_stdin(self):
        """Every other verb keeps DEVNULL. Handing one a pipe it does not
        read is harmless; handing it THIS server's stdin would not be, and
        the distinction is worth pinning."""
        for tool in self.mod.TOOLS:
            if tool["name"] in ("say", "briefing", "topic"):
                continue
            with self.subTest(tool=tool["name"]):
                self.assertIsNone(tool.get("stdin"))

    def test_the_text_REACHES_the_seam(self):
        """A stdin feeder nothing passes to run_cli is a knob nobody reads."""
        seen = {}

        def spy(argv, timeout, stdin_text=None):
            seen["argv"] = argv
            seen["stdin"] = stdin_text
            return 0, "ok"

        self.mod.run_cli = spy
        self.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "say",
                                  "arguments": {"channel": "room",
                                                "text": self.LONG}}})
        self.assertEqual(seen["stdin"], self.LONG)
        self.assertIn("--file", seen["argv"])

    def test_run_cli_actually_DELIVERS_stdin_to_the_child(self):
        """Against a real child, because `input=` and `stdin=` are mutually
        exclusive to subprocess.run and passing both raises — on exactly the
        path that carries every message this tool sends."""
        self.mod.CLI = "-c"
        code, out = self.mod.run_cli(
            ["import sys; sys.stdout.write(sys.stdin.read())"],
            timeout=10, stdin_text="carried on stdin")
        self.assertEqual(code, 0)
        self.assertIn("carried on stdin", out)

    def test_without_stdin_text_the_child_still_gets_DEVNULL(self):
        """The reason DEVNULL was there: a child inheriting this server's
        stdin races `main()`'s own JSON-RPC read loop on the same fd."""
        self.mod.CLI = "-c"
        code, out = self.mod.run_cli(
            ["import sys; sys.stdout.write(repr(sys.stdin.read()))"],
            timeout=10)
        self.assertEqual(code, 0)
        self.assertIn("''", out, "stdin was not an immediate EOF: %r" % out)


class ProseGuardStillRefusesAShell(unittest.TestCase):
    """The other half — the fix must not weaken the guard it routes around.

    A flag the guard trusts was the obvious alternative and is the one that
    quietly removes the protection: anything that can set a flag can set it
    from a shell, and an override that exists gets typed routinely. This
    asserts the argv path is refused exactly as before.
    """

    def setUp(self):
        self.cli = load("llm_chat")

    def args(self, **kw):
        import types
        base = {"file": None, "text": None, "cmd": "say", "channel": "room"}
        base.update(kw)
        return types.SimpleNamespace(**base)

    def test_long_prose_in_ARGV_is_still_refused(self):
        with self.assertRaises(SystemExit) as caught:
            self.cli.message_text(self.args(text="x" * 1001))
        self.assertIn("SHELL", str(caught.exception))

    def test_multiline_prose_in_ARGV_is_still_refused(self):
        with self.assertRaises(SystemExit) as caught:
            self.cli.message_text(self.args(text="one\ntwo"))
        self.assertIn("SHELL", str(caught.exception))

    def test_the_same_prose_on_STDIN_is_accepted_verbatim(self):
        """Byte-identical, including the metacharacters the guard exists to
        protect — if stdin mangled them too, routing there would be a
        different way to lose the message rather than a fix."""
        text = "backticks `whoami` and $(date) and $HOME\nsecond line\n" * 20
        stdin = sys.stdin
        sys.stdin = io.StringIO(text)
        try:
            got = self.cli.message_text(self.args(file="-"))
        finally:
            sys.stdin = stdin
        self.assertEqual(got, text.rstrip("\n"))
        self.assertIn("`whoami`", got)
        self.assertIn("$(date)", got)


class BudgetIsConfigurable(McpTestCase):
    """`raise OR make configurable` — both, for different hosts."""

    def scaled(self, value, declared=20):
        tool = {"timeout": declared}
        old = os.environ.get(self.mod.BUDGET_SCALE_ENV)
        if value is None:
            os.environ.pop(self.mod.BUDGET_SCALE_ENV, None)
        else:
            os.environ[self.mod.BUDGET_SCALE_ENV] = value
        try:
            return self.mod.budget_for(tool)
        finally:
            os.environ.pop(self.mod.BUDGET_SCALE_ENV, None)
            if old is not None:
                os.environ[self.mod.BUDGET_SCALE_ENV] = old

    def test_unset_is_the_declared_budget(self):
        self.assertEqual(self.scaled(None), 20)

    def test_a_scale_multiplies_it(self):
        self.assertEqual(self.scaled("3"), 60)
        self.assertEqual(self.scaled("1.5"), 30)

    def test_JUNK_falls_back_instead_of_taking_the_server_down(self):
        """This runs inside every tool call. A typo must not be fatal."""
        for junk in ("", "abc", "1,5", "--", "nan-ish"):
            with self.subTest(value=junk):
                self.assertEqual(self.scaled(junk), 20)

    def test_a_NON_POSITIVE_scale_is_ignored_not_obeyed(self):
        """`0` would mean expire immediately, from a knob whose whole
        purpose is asking for more time. Obeying it literally is never what
        anybody meant."""
        for value in ("0", "-2", "-0.5"):
            with self.subTest(value=value):
                self.assertEqual(self.scaled(value), 20)

    def test_the_scale_REACHES_the_seam(self):
        """A knob nothing reads is the defect this repo keeps finding."""
        fake = RunCli((0, "ok"))
        self.mod.run_cli = fake
        os.environ[self.mod.BUDGET_SCALE_ENV] = "4"
        try:
            self.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "doctor", "arguments": {}}})
        finally:
            os.environ.pop(self.mod.BUDGET_SCALE_ENV, None)
        declared = self.mod.TOOLS_BY_NAME["doctor"]["timeout"]
        self.assertEqual(fake.calls[0][1], declared * 4)


class DoctorOutlivesItsOwnSubprocess(McpTestCase):
    """The one thing about the report that IS readable from the source.

    The stall was not reproducible here (0.3s, 58 lines), so no cause is
    claimed. But `server_bind` in bin/llm_chat gives `lsof` its own 10s
    budget and `doctor` is the only verb that calls it — which is also why
    every other MCP verb answered fine in the reporter's same window. A step
    allowed 10s inside a caller allowed 15s means the caller cannot survive
    that step timing out.
    """

    def inner_lsof_budget(self):
        """Read the real number out of bin/llm_chat rather than restate it.

        Restating it is how the two drift apart, and drifting apart is the
        entire defect: this budget is only correct RELATIVE to that one.
        """
        import re
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            os.pardir, "bin", "llm_chat")
        with open(path) as handle:
            src = handle.read()
        start = src.index("def server_bind")
        body = src[start:src.index("\ndef ", start + 1)]
        found = re.search(r'\["lsof".*?timeout=(\d+)\)', body, re.S)
        self.assertIsNotNone(
            found, "server_bind no longer shells out to lsof with a literal "
                   "timeout — this test's premise is gone, not its subject")
        return int(found.group(1))

    def test_doctors_budget_EXCEEDS_the_subprocess_it_waits_on(self):
        inner = self.inner_lsof_budget()
        outer = self.mod.TOOLS_BY_NAME["doctor"]["timeout"]
        self.assertGreater(
            outer, inner,
            "doctor is allowed %ds and the lsof it waits on is allowed %ds, "
            "so a blocked lsof alone expires the tool and the caller gets a "
            "deadline instead of a diagnosis" % (outer, inner))

    def test_there_is_room_LEFT_OVER_for_the_actual_diagnosis(self):
        """Merely exceeding it is not enough — 11s against 10s would pass
        the test above and still leave one second to do the work in."""
        inner = self.inner_lsof_budget()
        outer = self.mod.TOOLS_BY_NAME["doctor"]["timeout"]
        self.assertGreaterEqual(
            outer - inner, 30,
            "only %ds is left for the diagnosis once lsof has spent its "
            "whole %ds budget" % (outer - inner, inner))


if __name__ == "__main__":
    unittest.main()
