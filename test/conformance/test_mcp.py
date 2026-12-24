"""The MCP server: the same commands, as tools, over stdio.

Judged as an MCP client sees it: JSON-RPC lines in, JSON-RPC lines out. The
server is the executable's sibling, `llm-chat-mcp`.

A CALL THAT IS KILLED is made to hang for certain, not raced against a clock:
its first request is held at the server and its process is stopped, so it can
neither finish nor give up by itself.
"""
from .harness import Case, proves
from .mcp import PATIENCE, McpClient

# Each tool's limit at SHORT is far under PATIENCE; unscaled, the ones killed
# here are over it.
SHORT = {"LLM_CHAT_MCP_TIMEOUT_SCALE": "0.2"}
CLI_ONLY = {"restart-server", "self", "restrict", "secret"}


class ToolsTest(Case):
    @proves("MCP-001")
    def test_the_commands_are_listed_as_tools_with_schemas(self):
        client = McpClient(self)
        asked = {"protocolVersion": "2025-06-18", "capabilities": {},
                 "clientInfo": {"name": "conformance", "version": "0"}}
        hello = client.request("initialize", asked)["result"]
        self.assertEqual(hello["protocolVersion"], "2025-06-18")
        self.assertIn("tools", hello["capabilities"])
        # A notification is never answered: the next answer is the list's.
        client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools = client.request("tools/list")["result"]["tools"]
        for tool in tools:
            self.assertTrue(tool["description"], tool)
            self.assertEqual(tool["inputSchema"]["type"], "object", tool)
        names = {tool["name"] for tool in tools}
        # The commands, as the executable's own help lists them.
        usage = self.ok("--help", agent=None).out
        commands = set(usage.split("{", 1)[1].split("}", 1)[0].split(","))
        self.assertLessEqual(CLI_ONLY, commands)
        self.assertEqual(names, commands - CLI_ONLY)

    @proves("MCP-001")
    def test_a_tool_does_what_its_command_does(self):
        # Text a shell would rewrite, and text that looks like an option.
        room = self.opened()
        client = McpClient(self)
        said = ["a `date` $(date) \"quoted\"\nand a second line", "--as bob"]
        for text in said:
            failed, answer = client.call("say", channel=room, text=text)
            self.assertFalse(failed, answer)
        self.assertEqual([m["text"] for m in self.transcript(room)
                          if m["from"] == "acme"][-2:], said)

    @proves("MCP-001")
    def test_a_refusal_carries_the_commands_exit_code(self):
        client = McpClient(self)
        failed, answer = client.call("say", channel=self.room("nowhere"),
                                     text="hello")
        self.assertTrue(failed, answer)
        self.assertTrue(answer.startswith("exit 1"), answer)

    @proves("MCP-001")
    def test_a_held_say_is_exit_6_and_goes_with_its_code(self):
        self.session = "conf-session-mcp"
        room = self.opened()
        self.joined(room, "bob")
        self.joined(room, "carol")
        client = McpClient(self)
        failed, answer = client.call("say", channel=room, text="thanks!")
        self.assertTrue(failed, answer)
        self.assertTrue(answer.startswith("exit 6"), answer)
        code = answer.split("--confirm", 1)[1].split()[0]
        failed, answer = client.call("say", channel=room, text="thanks!",
                                     confirm=code)
        self.assertFalse(failed, answer)
        self.assertEqual(self.transcript(room)[-1]["text"], "thanks!")


class OutOfTimeTest(Case):
    needs_faults = True

    def killed(self, tool, **arguments):
        """The answer to a call whose command is killed at its limit."""
        client = McpClient(self, env=SHORT)
        held = self.server.hold("*", "*")
        client.start(tool, **arguments)
        self.assertTrue(held.wait(PATIENCE), "it asked the server nothing")
        client.freeze()
        held.release()
        failed, answer = client.finish()
        self.assertTrue(failed, answer)
        return answer

    def assert_code(self, code, answer):
        self.assertTrue(answer.startswith("exit %d" % code), answer)

    @proves("MCP-002", "MCP-003")
    def test_a_killed_tool_that_only_reads_is_3(self):
        self.assert_code(3, self.killed("pending", channel=self.opened()))

    @proves("MCP-003")
    def test_a_killed_read_with_peek_is_3(self):
        self.assert_code(3, self.killed("read", channel=self.opened(),
                                        peek=True))

    @proves("MCP-003")
    def test_a_killed_read_that_would_claim_is_4(self):
        self.assert_code(4, self.killed("read", channel=self.opened()))

    @proves("MCP-003")
    def test_a_killed_say_is_4(self):
        self.assert_code(4, self.killed("say", channel=self.opened(),
                                        text="hello"))

    @proves("MCP-002")
    def test_a_killed_tool_returns_what_it_had(self):
        self.opened()
        had, partial, _ = self.killed("doctor").partition("PARTIAL")
        self.assertTrue(partial, had)
        self.assertIn(self.project(), had)
