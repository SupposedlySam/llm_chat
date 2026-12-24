"""An MCP client: what a program that uses the tools sees, and no more.

The server it runs is the executable's sibling, `llm-chat-mcp`, in the copy the
case runs.
"""
import json
import os
import signal
import subprocess
import threading

# How long to wait for one answer. Only a server that never gives one, or
# ignores a scaled limit, meets it.
PATIENCE = 25


class McpClient:
    """One MCP client's connection: a running server and its two pipes."""

    def __init__(self, case, agent="acme", env=None):
        self.case, self.last_id = case, 0
        self.process = subprocess.Popen(
            [os.path.join(os.path.dirname(case.program), "llm-chat-mcp")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True,
            cwd=case.project(agent),
            env=case.env(dict({"LLM_CHAT_SERVER": case.url}, **(env or {})),
                         agent))
        case.addCleanup(self.close)

    def close(self):
        self.process.kill()
        self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()

    def freeze(self):
        """Stop the command it is running, so only a kill can end the call."""
        listing = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], text=True,
                                 capture_output=True).stdout.split("\n")
        pairs = [line.split() for line in listing if line.strip()]
        running = [int(pid) for pid, parent in pairs
                   if int(parent) == self.process.pid]
        self.case.assertTrue(running, "it is running no command")
        for pid in running:
            os.kill(pid, signal.SIGSTOP)

    def send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def receive(self):
        late = threading.Timer(PATIENCE, self.process.kill)
        late.start()
        line = self.process.stdout.readline()
        late.cancel()
        self.case.assertTrue(line, "no answer within %d s" % PATIENCE)
        return json.loads(line)

    def ask(self, method, params=None):
        self.last_id += 1
        self.send({"jsonrpc": "2.0", "id": self.last_id, "method": method,
                   "params": params or {}})

    def answer(self):
        answer = self.receive()
        self.case.assertEqual(answer.get("id"), self.last_id, answer)
        return answer

    def request(self, method, params=None):
        self.ask(method, params)
        return self.answer()

    def call(self, tool, **arguments):
        """(is it an error, its text) for one tool call."""
        self.start(tool, **arguments)
        return self.finish()

    def start(self, tool, **arguments):
        self.ask("tools/call", {"name": tool, "arguments": arguments})

    def finish(self):
        result = self.answer()["result"]
        return result["isError"], "".join(
            part["text"] for part in result["content"])
