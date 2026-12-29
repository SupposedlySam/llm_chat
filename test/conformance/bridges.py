"""Running the two bridges from outside: a leash, a copy per case, machines.

THE BRIDGES are the executable's siblings, by the names the README tells people
to run: `llm-chat-slack` and `llm-chat-bridge`, in the same directory, as
`llm-chat-mcp` is for mcp.py. A missing sibling is a failure, never a skip.

A COPY PER CASE. The README puts each bridge's config in the checkout
(`.llm_chat/slack.json`, `.llm_chat/bridge.json`), and the checkout is the
directory above the executable's. So every case here runs its own copy
(harness.copy_program), writes its config there, and runs the CLI and the
bridges from it. A second machine gets a second copy, store and server.

THE LEASH. A bridge runs until it is stopped, so a runner that dies must not
leave one behind. Each bridge is started by a small supervisor (LEASH, below):

  1. it starts the bridge in a session of its own, so the CLI children the
     bridge runs are in the bridge's process group;
  2. it sends the bridge's stdout and stderr to a log file in the sandbox;
  3. it ignores SIGINT and SIGTERM, and blocks reading its stdin, a pipe only
     the runner holds;
  4. on EOF (the runner finished, crashed, was interrupted or SIGKILLed: the
     kernel closes the pipe in every case) it SIGKILLs the bridge's group;
  5. when the bridge exits by itself, it says the exit code and kills what is
     left of the group.

Teardown closes the pipe and waits until no process of the group is left,
failing the case if one is. test_meta.LeashTest proves both ends. THE GAP: a
supervisor SIGKILLed while the runner lives leaves the bridge to teardown's own
killpg of the recorded group; a supervisor and a runner killed at the same
instant is the one case that can leak.

LOAD. A bridge case runs in the suite's pool for waiting cases (parallel.py),
so at most LLM_CHAT_CONFORMANCE_BRIDGES of them run at once. Waits are for a state (a call in a fake's log, a line in a
bridge's log, a group gone), never a fixed sleep, with deadlines a slow
two-core runner meets.
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time

from .fakehub import SECRET, FakeHub
from .fakeslack import CHANNEL, TOKEN, FakeSlack
from .harness import Case, FakeZonai, Result, copy_program

DEADLINE = 25.0

LEASH = r"""
import os, signal, subprocess, sys, threading
signal.signal(signal.SIGINT, signal.SIG_IGN)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
log = open(sys.argv[1], "ab", buffering=0)
def default_signals():
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
child = subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL, stdout=log,
                         stderr=log, start_new_session=True,
                         preexec_fn=default_signals)
sys.stdout.write("%d\n" % child.pid)
sys.stdout.flush()
def kill_group():
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except OSError:
        pass
def watch():
    # NOT sys.stdin.read(). It holds the buffer's lock while it blocks, and
    # when the child exits first Python aborts at shutdown trying to take that
    # lock: a crash dialog on the user's Mac for every bridge that ended.
    while os.read(0, 65536):
        pass
    kill_group()
threading.Thread(target=watch, daemon=True).start()
code = child.wait()
kill_group()
try:
    sys.stdout.write("%d\n" % code)
    sys.stdout.flush()
except OSError:
    pass
"""


# A runner that holds a leash's pipe and then waits to be killed.
RUNNER = r"""
import subprocess, sys, time
p = subprocess.Popen([sys.executable, "-c"] + sys.argv[1:],
                     stdin=subprocess.PIPE, stdout=subprocess.PIPE)
sys.stdout.write(p.stdout.readline().decode())
sys.stdout.flush()
time.sleep(3600)
"""


def wait_until(predicate, deadline=DEADLINE, what="a condition"):
    """The predicate's first truthy value; fails (AssertionError) at the
    deadline. Polls, never sleeps for a fixed time to judge anything."""
    end = time.time() + deadline
    while True:
        found = predicate()
        if found:
            return found
        if time.time() > end:
            raise AssertionError("waited %ss for %s" % (deadline, what))
        time.sleep(0.05)


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class Leash:
    """One bridge under a supervisor. `log` is the bridge's stdout+stderr."""

    def __init__(self, argv, env, cwd, log):
        self.log_path, self.argv = log, argv
        self.supervisor = subprocess.Popen(
            [sys.executable, "-c", LEASH, log] + argv, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
            cwd=cwd, start_new_session=True)
        self.lines = []
        self._got = threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()
        self.pgid = int(self._line(0, "the bridge to start"))

    def _read(self):
        for raw in self.supervisor.stdout:
            with self._got:
                self.lines.append(raw.decode().strip())
                self._got.notify_all()
        with self._got:
            self.lines.append(None)
            self._got.notify_all()

    def _line(self, index, what, deadline=DEADLINE):
        end = time.time() + deadline
        with self._got:
            while len(self.lines) <= index:
                left = end - time.time()
                if left <= 0:
                    raise AssertionError("waited %ss for %s" % (deadline, what))
                self._got.wait(left)
            return self.lines[index]

    def exit_code(self):
        """The bridge's exit code once it has exited by itself, else None."""
        with self._got:
            if len(self.lines) > 1 and self.lines[1] is not None:
                return int(self.lines[1])
        return None

    def wait_exit(self, deadline=DEADLINE):
        line = self._line(1, "the bridge to exit", deadline)
        if line is None:
            raise AssertionError("the supervisor ended without an exit code")
        return int(line)

    def log(self):
        try:
            with open(self.log_path, errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def wait_log(self, text, deadline=DEADLINE, count=1):
        wait_until(lambda: self.log().count(text) >= count, deadline,
                   "%r in the bridge log:\n%s" % (text, self.log()[-3000:]))
        return self.log()

    def kill(self):
        """SIGKILL the bridge's group, as a crash would."""
        try:
            os.killpg(self.pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.supervisor.wait(DEADLINE)
        wait_until(lambda: not group_alive(self.pgid), DEADLINE,
                   "the killed bridge's group to be gone")

    def release(self):
        """Close the leash and wait for the group to be gone. Returns True
        when it went by itself; else kills it and returns False."""
        try:
            self.supervisor.stdin.close()
        except OSError:
            pass
        try:
            self.supervisor.wait(DEADLINE)
            wait_until(lambda: not group_alive(self.pgid), DEADLINE,
                       "the bridge's group to be gone")
            return True
        except (AssertionError, subprocess.TimeoutExpired):
            for pid in (self.pgid,):
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass
            self.supervisor.kill()
            return False
        finally:
            self.supervisor.stdout.close()


class Machine:
    """One machine: a checkout copy, a store, a server, a stubs dir."""

    def __init__(self, case, name, server=None, projects=None):
        self.case, self.name = case, name
        self.root = os.path.join(case.sandbox, "machines", name)
        os.makedirs(os.path.join(self.root, "store"))
        self.projects = projects or os.path.join(self.root, "projects")
        self.program = copy_program(self.root)
        self.checkout = os.path.dirname(os.path.dirname(self.program))
        self.state = os.path.join(self.checkout, ".llm_chat")
        if server is None:
            server = FakeZonai().start()
            case.addCleanup(server.stop)
        self.server, self.url = server, server.url
        self.store = os.path.join(self.root, "store")
        self.bridges = []

    def sibling(self, name):
        path = os.path.join(os.path.dirname(self.program), name)
        if not (os.path.isfile(path) and os.access(path, os.X_OK)):
            self.case.fail("the executable's sibling %s is missing: the README "
                           "tells people to run it from beside llm_chat" % name)
        return path

    def project(self, agent):
        path = os.path.join(self.projects, agent)
        os.makedirs(path, exist_ok=True)
        return path

    def env(self, agent="acme", extra=None):
        env = self.case.env(None, agent)
        env.update({"LLM_CHAT_STORE": self.store,
                    "LLM_CHAT_SERVER": self.url,
                    "CLAUDE_PROJECT_DIR": self.project(agent),
                    # A bridge's log is read while it runs: unbuffered output
                    # for a Python implementation; ignored by any other.
                    "PYTHONUNBUFFERED": "1"})
        env.update(extra or {})
        return {k: v for k, v in env.items() if v is not None}

    def cli(self, *args, agent="acme", stdin=None, timeout=30):
        args = list(args)
        if agent and "--as" not in args and args and args[0] in AS:
            args += ["--as", agent]
        argv = [self.program, "--server", self.url] + args
        try:
            done = subprocess.run(argv, input=stdin, capture_output=True,
                                  text=True, env=self.env(agent or "acme"),
                                  cwd=self.project(agent or "acme"),
                                  timeout=timeout,
                                  stdin=None if stdin is not None
                                  else subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            self.case.fail("timed out after %ss: %s" % (timeout, " ".join(argv)))
        return Result(argv, done.returncode, done.stdout, done.stderr)

    def ok(self, *args, **kw):
        result = self.cli(*args, **kw)
        self.case.assertEqual(result.code, 0, result)
        return result

    def transcript(self, room, agent="acme"):
        result = self.ok("read", room, "--all", "--peek", "--json", agent=agent)
        return result.json or []

    def write_config(self, name, config):
        os.makedirs(self.state, exist_ok=True)
        path = os.path.join(self.state, name)
        with open(path, "w") as f:
            json.dump(config, f)
        return path

    def start(self, name, *args, extra=None, agent="acme"):
        """Start sibling `name` under a leash; its Leash."""
        index = len(self.bridges)
        log = os.path.join(self.root, "%s-%d.log" % (name, index))
        leash = Leash([self.sibling(name)] + list(args),
                      self.env(agent, extra), self.checkout, log)
        self.bridges.append(leash)
        self.case.addCleanup(self._release, leash)
        return leash

    def start_held(self, name, *args, agent="acme"):
        """Start sibling `name` under a leash whose pipe a separate runner
        process holds, standing in for a test runner that dies. Returns
        (runner, the bridge's pgid). Killing the runner is the test."""
        log = os.path.join(self.root, "%s-held.log" % name)
        runner = subprocess.Popen(
            [sys.executable, "-c", RUNNER, LEASH, log, self.sibling(name)]
            + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=self.env(agent), cwd=self.checkout,
            start_new_session=True)
        pgid = int(runner.stdout.readline() or 0)

        def end():
            for kill in (lambda: runner.kill(),
                         lambda: os.killpg(pgid, signal.SIGKILL)):
                try:
                    kill()
                except OSError:
                    pass
            runner.wait(DEADLINE)
            runner.stdout.close()
        self.case.addCleanup(end)
        if not pgid:
            self.case.fail("the held bridge did not start")
        return runner, pgid

    def run(self, name, *args, timeout=30, agent="acme"):
        """Run sibling `name` to completion (for --check); a Result."""
        argv = [self.sibling(name)] + list(args)
        done = subprocess.run(argv, capture_output=True, text=True,
                              env=self.env(agent), cwd=self.checkout,
                              timeout=timeout, stdin=subprocess.DEVNULL)
        return Result(argv, done.returncode, done.stdout, done.stderr)

    def _release(self, leash):
        if not leash.release():
            self.case.fail("a bridge's process group outlived its leash: %s"
                           % leash.argv)


AS = {"open", "join", "setup", "say", "mode", "pending", "read", "leave",
      "close", "owed", "delete", "topic", "briefing"}


class BridgeCase(Case):
    """A case that runs bridges, in the suite's pool for waiting cases."""

    pool = "bridges"

    def setUp(self):
        super().setUp()
        self.a = Machine(self, "a", server=self.server,
                         projects=os.path.join(self.sandbox, "projects"))
        # Every CLI call this case makes goes through machine A's copy, so a
        # config written into A's checkout is the one `say` and `doctor` read.
        self.program = self.a.program
        self.stub_security()

    def env(self, extra=None, agent="acme"):
        env = super().env(extra, agent)
        if getattr(self, "a", None) is not None and "LLM_CHAT_STORE" not in (
                extra or {}):
            env["LLM_CHAT_STORE"] = self.a.store
        return env

    def stub_security(self):
        """`security` on PATH records its argv and prints the fake hub's
        secret, so the README's example config never reaches a Keychain."""
        self.security_log = os.path.join(self.sandbox, "security.log")
        stub = os.path.join(self.sandbox, "stubs", "security")
        with open(stub, "w") as f:
            f.write("#!/bin/sh\necho \"$@\" >> '%s'\necho '%s'\n"
                    % (self.security_log, SECRET))
        os.chmod(stub, 0o755)

    def host_answers(self):
        """`claude agents --json` answers, listing no session, so `who` and
        `say` can tell who is live at all; the sandbox's own stub refuses
        every question, which reads as "cannot ask"."""
        stub = os.path.join(self.sandbox, "stubs", "claude")
        with open(stub, "w") as f:
            f.write('#!/bin/sh\n[ "$1" = agents ] && echo "[]" && exit 0\n'
                    'exit 1\n')

    # ── Slack ────────────────────────────────────────────────────────────────
    def slack(self):
        fake = FakeSlack().start()
        self.addCleanup(fake.stop)
        return fake

    def slack_config(self, fake, room, identity="bob", machine=None, **slack):
        settings = {"bot_token": TOKEN, "channel": CHANNEL, "poll_sec": 1,
                    "api_base": fake.api}
        settings.update(slack)
        return (machine or self.a).write_config(
            "slack.json", {"room": room, "identity": identity,
                           "slack": settings})

    def human_room(self, fake, room="acme_human", identity="bob",
                   members=("acme",)):
        """A room bridged to `fake`: opened, its members and the human's
        identity joined, the config written."""
        self.ok("open", room, agent=members[0])
        for name in members[1:]:
            self.ok("join", room, agent=name)
        self.ok("join", room, agent=identity)
        self.slack_config(fake, room, identity)
        return room

    def logs(self):
        """Every bridge log of this case, for a failure message."""
        parts = []
        for machine in [self.a] + getattr(self, "machines", []):
            for leash in machine.bridges:
                parts.append("--- %s ---\n%s" % (leash.log_path,
                                                  leash.log()[-4000:]))
        return "\n".join(parts)

    def wait(self, predicate, what, deadline=DEADLINE):
        """wait_until, with every bridge log in the failure."""
        try:
            return wait_until(predicate, deadline, what)
        except AssertionError as e:
            raise AssertionError("%s\n%s" % (e, self.logs())) from None

    def start_slack(self, *args, machine=None, identity="bob"):
        # Run from the project that joined the room as the identity, as the
        # README says to (`llm_chat join someone_human --as someone`).
        return (machine or self.a).start("llm-chat-slack", *args,
                                         agent=identity)

    def wait_posts(self, fake, count, deadline=DEADLINE):
        return self.wait(lambda: len(fake.bot_posts()) >= count
                         and fake.bot_posts(),
                         "%d posts in the fake Slack: %r"
                         % (count, fake.texts()), deadline)

    # ── the hub ──────────────────────────────────────────────────────────────
    def hub(self):
        fake = FakeHub().start()
        self.addCleanup(fake.stop)
        return fake

    def hub_config(self, machine, hub, namespace, rooms, name="bridge.json",
                   **more):
        # dict(hub=...): the bare word "hub" as a literal reads as the
        # implementation's directory to the rule check.
        config = dict(hub=hub.url, namespace=namespace, rooms=list(rooms))
        config.update({
            "poll_sec": 0.2,
            "access": {"client_id": "%s.access" % namespace,
                       "client_secret_command": [
                           "security", "find-generic-password", "-s",
                           "llm-chat-hub", "-w"]}})
        config.update(more)
        return machine.write_config(name, config)

    def start_hub(self, machine, *args):
        return machine.start("llm-chat-bridge", *args)

    def machine(self, name):
        machine = Machine(self, name)
        self.machines = getattr(self, "machines", []) + [machine]
        return machine


HUB_ROOM = "acme-desk"


class HubCase(BridgeCase):
    """Helpers for the hub bridge's cases: one room, judged on
    `channels --json` and `read --json` on each machine."""

    def channel(self, machine, room=HUB_ROOM, agent="acme"):
        found = [c for c in machine.ok("channels", "--json", "--all",
                                       agent=agent).json
                 if c["name"] == room]
        return found[0] if found else None

    def wait_member(self, machine, name, agent="acme", room=HUB_ROOM):
        self.wait(lambda: name in ((self.channel(machine, room, agent) or {})
                                   .get("members") or []),
                  "%s in #%s on machine %s" % (name, room, machine.name))

    def said(self, machine, agent="acme", room=HUB_ROOM):
        return [(m["from"], m["text"]) for m in machine.transcript(room, agent)
                if m.get("kind", "say") == "say"]

    def wait_said(self, machine, sender, text, agent="acme", room=HUB_ROOM):
        return self.wait(lambda: (sender, text) in self.said(machine, agent,
                                                             room),
                         "%s's %r in #%s on machine %s"
                         % (sender, text, room, machine.name))

    def bridged(self, hub, machine=None, namespace="acme", rooms=(HUB_ROOM,),
                agent="acme"):
        """The room opened on `machine`, its bridge started and joined."""
        machine = machine or self.a
        machine.ok("open", rooms[0], agent=agent)
        self.hub_config(machine, hub, namespace, rooms)
        leash = self.start_hub(machine)
        self.wait_member(machine, "hub-bridge", agent, rooms[0])
        return leash
