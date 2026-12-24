"""A fake Claude Code host: it runs the hooks `setup` wires and owns the inbox.

THE SEAM. For delivery, the program a host runs is whatever `setup` writes into
the project's `.claude/settings.local.json`. So a case runs
`<LLM_CHAT_CONFORMANCE_EXE> setup <room> --as <name>`, reads the hooks it
registered BY EVENT (never by file name: test_meta refuses a test file that
names a hook script), and runs each `command` the way the host does:
`/bin/sh -c <command>`, cwd = the project, the hook JSON on stdin. What it
judges is the hook's stdout (`hookSpecificOutput.additionalContext`), its
stderr and exit code, what reaches the inbox socket, and documented files.

WHAT IS FAKED, AND WHERE ITS SHAPE WAS SEEN. Each part says whether the real
host was measured. docs/delivery-model.md flags every rule that rests on a
part marked UNOBSERVED.

  hook registration   settings.local.json + settings.json, `type: command`.
                      Documented (Claude Code hooks reference); not measured.
  hook invocation     `/bin/sh -c`, stdin JSON, cwd = project, killed at the
                      entry's `timeout`. Documented; not measured.
  stdin JSON          session_id, hook_event_name, cwd, transcript_path;
                      `source` on SessionStart (MEASURED by the product's own
                      authors, per the waker's comment); tool_* on PostToolUse
                      (documented).
  hook env            CLAUDE_PROJECT_DIR, CLAUDE_CODE_SESSION_ID,
                      CLAUDE_CODE_MESSAGING_SOCKET, CLAUDE_CODE_MESSAGING_TOKEN.
                      UNOBSERVED in a hook's own env: the names were seen in a
                      session's Bash tool env (2026-12-23), and that a hook
                      gets the socket and token is inferred from an end-to-end
                      wake measured 2026-10-07.
  additionalContext   injected from a hook's stdout JSON. Observed in use.
  inbox line format   `{"type":"auth","token":..}\\n{"type":"user","message":
                      {"role":"user","content":..}}\\n`. MEASURED 2026-10-07
                      (a child's post started a turn). UNOBSERVED: what the
                      real inbox does with an empty connection, how it acks,
                      whether it reads before closing, a bad token. The fake
                      records a token mismatch; it never claims the host
                      refuses one.
  transcript          `transcript_path` in the stdin JSON names a JSONL file.
                      A post the host lets in is written to it, its text
                      whole; one it holds, or closes unread, leaves nothing.
                      MEASURED 2026-12-24 over this machine's transcripts:
                      4,904 arrived wakes, their text present, and held posts
                      with no line at all.
  a turn              NOT modelled. A case that wants one calls `turn()`,
                      which fires PostToolUse then Stop, the hooks a real turn
                      fires. Inferred.
  asyncRewake         the Stop hook runs in the background; exit 2 means wake
                      with stderr. Documented; NOT measured here.

ISOLATION. A hook's env is built from Case.env()'s allowlist plus the variables
this fake owns, never from os.environ: no inherited CLAUDE_* or LLM_CHAT_*
reaches a hook, TMPDIR (where doorbells live) is the sandbox's, and
LLM_CHAT_SERVER names the case's own server, so no fallback can reach port
7717. test_wake.IsolationTest proves it with a hostile inherited env.

HOW A REAL `claude` IS KEPT OUT. `setup` runs `claude mcp add` when `claude` is
on PATH, and the CLI asks `claude agents --json` which sessions are live. The
sandbox PATH is `<sandbox>/stubs:/usr/bin:/bin`, and `<sandbox>/stubs/claude`
is a stub that exits 1, so the first `claude` found is always the stub; a real
install lives elsewhere (npm, Homebrew, ~/.local). `assert_claude_is_the_stub`
checks that on every host case, through the same PATH the hooks get.

MANAGED SETTINGS. The waker also reads `crossSessionInbound` from two machine
paths no sandbox can redirect. If either exists, an inbox case would run the
fallback path and pass on the wrong mechanism, so it SKIPS, naming the file
and the rows not judged on this run. A skip shows in the suite summary.

CLEANUP NEVER SIGNALS A STRANGER. A listener is detached, so a case ends it by
pid. Before any signal the pid is checked: its command line must contain a hook
command from THIS sandbox's settings, its environment must name THIS sandbox's
store (a fresh random path no older than the case), and it must have started
after the case did. A recycled pid fails all three and is left alone.
"""
import json
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

from .harness import AS_COMMANDS, Case

# What a hook may keep from the environment this suite was started in. A real
# host passes its own env to a hook, so the runner starts from the inherited
# one, as the host does, and keeps only these: never a CLAUDE_*, LLM_CHAT_*,
# TMPDIR, PATH or HOME, which the sandbox sets for itself.
INHERITED_KEPT = ("USER", "LOGNAME")


def scrubbed(inherited):
    return {k: v for k, v in inherited.items() if k in INHERITED_KEPT}

MANAGED_SETTINGS = (
    "/Library/Application Support/ClaudeCode/managed-settings.json",
    "/etc/claude-code/managed-settings.json",
)

# A wake that a doorbell carries arrives in well under a second; the deadline
# only bounds a broken run. The heartbeat is set far above it, so a wake inside
# the deadline is the doorbell's doing, not the heartbeat's.
DEADLINE = 8.0
HEARTBEAT_FOR_CASES = "120"
POLL = 0.02


def cursor_update(request):
    """For FakeZonai.hold: a memberships update that moves a read cursor
    (`seen_seq`), which `read` sends last, after it has printed."""
    return any("seen_seq" in (u.get("object") or {})
               for u in request.get("updates") or [])


def wait_until(predicate, deadline=DEADLINE, what="a condition"):
    """Poll `predicate` every 20 ms until it is truthy; its value, or None."""
    end = time.monotonic() + deadline
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= end:
            return None
        time.sleep(POLL)


# ── the inbox ───────────────────────────────────────────────────────────────

def peer_pid(conn):
    """The pid of the process at the other end of a Unix socket, or None.

    What a host asks of a post it holds for approval: the poster must still
    be running when it looks. LOCAL_PEERPID on macOS, SO_PEERCRED on Linux.
    """
    try:
        if sys.platform == "darwin":
            # SOL_LOCAL is 0 and LOCAL_PEERPID 2 in <sys/un.h>.
            raw = conn.getsockopt(0, 2, struct.calcsize("i"))
            return struct.unpack("i", raw)[0] or None
        if hasattr(socket, "SO_PEERCRED"):
            raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                  struct.calcsize("3i"))
            return struct.unpack("3i", raw)[0] or None
    except OSError:
        pass
    return None


class FakeInbox:
    """The session's inbox socket, at a path short enough for sun_path.

    modes:
      "read"   read each connection to EOF, record it, let it in (write it
               to the transcript), close.
      "hold"   as "read", but HELD FOR AN APPROVAL nobody has given: nothing
               is written to the transcript until the case calls `approve()`.
      "peek"   ACCEPT AND CLOSE UNREAD: wait until the bytes of a post are in
               the socket buffer (MSG_PEEK, which consumes nothing), then
               close without reading them. The client's sendall has returned
               by then. What the real host does here is unobserved; this is
               the case "the socket accepts and then closes".
      "stall"  ACCEPT AND HOLD: as "peek", then keep the connection open, unread,
               until the case calls `unstall()` (or 10 s pass), then close.
               A listener posting into it is stuck inside its post, which is
               where a case kills it: after the hand-over began, before it
               was confirmed.
    """

    def __init__(self, token, mode="read", transcript=None):
        self.token, self.mode = token, mode
        self.transcript = transcript
        self.dir = tempfile.mkdtemp(dir="/tmp", prefix="lci")
        self.path = os.path.join(self.dir, "inbox.sock")
        self.posts = []        # {"auth", "user", "token_ok", "pid", "at"}
        self.dropped = []      # raw bytes a "peek" inbox closed on unread
        self.probes = 0        # connections that sent nothing
        self.unstalled = threading.Event()
        self.cond = threading.Condition()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.path)
        self._sock.listen(16)
        self._open = True
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while self._open:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,),
                             daemon=True).start()

    def _serve(self, conn):
        conn.settimeout(5)
        pid = peer_pid(conn)
        try:
            if self.mode in ("peek", "stall"):
                self._peek(conn)
                if self.mode == "stall":
                    self.unstalled.wait(10)
                return
            raw = b""
            while True:
                try:
                    chunk = conn.recv(65536)
                except OSError:
                    break
                if not chunk:
                    break
                raw += chunk
            self._record(raw, pid)
        finally:
            conn.close()

    def _peek(self, conn):
        raw = b""
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                raw = conn.recv(65536, socket.MSG_PEEK)
            except OSError:
                break
            if not raw or raw.count(b"\n") >= 2:
                break
            time.sleep(POLL)
        with self.cond:
            if raw:
                self.dropped.append(raw)
            else:
                self.probes += 1
            self.cond.notify_all()

    def _record(self, raw, pid=None):
        with self.cond:
            if not raw.strip():
                self.probes += 1
            else:
                lines = [json.loads(ln) for ln in raw.decode().splitlines()
                         if ln.strip()]
                auth = next((ln for ln in lines if ln.get("type") == "auth"), {})
                user = next((ln for ln in lines if ln.get("type") == "user"), {})
                if self.mode == "read":
                    self._let_in(user)
                self.posts.append({"auth": auth, "user": user,
                                   "token_ok": auth.get("token") == self.token,
                                   "pid": pid, "at": time.monotonic()})
            self.cond.notify_all()

    def _let_in(self, user):
        """The session receives a post: it shows in the transcript."""
        if self.transcript:
            with open(self.transcript, "a") as f:
                f.write(json.dumps({"type": "queue-operation",
                                    "operation": "enqueue",
                                    "content": (user.get("message") or {})
                                    .get("content")}) + "\n")

    def approve(self):
        """Somebody approves what a "hold" inbox holds: all of it goes in."""
        with self.cond:
            for post in self.posts:
                self._let_in(post["user"])

    def texts(self):
        with self.cond:
            return [((p["user"].get("message") or {}).get("content") or "")
                    for p in self.posts]

    def wait_posts(self, count=1, deadline=DEADLINE):
        """The posts so far once there are `count`, or whatever came by the
        deadline."""
        end = time.monotonic() + deadline
        with self.cond:
            while len(self.posts) < count:
                left = end - time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(left)
            return list(self.posts)

    def wait_dropped(self, deadline=DEADLINE):
        end = time.monotonic() + deadline
        with self.cond:
            while not self.dropped:
                left = end - time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(left)
            return list(self.dropped)

    def unstall(self):
        """A "stall" inbox lets go of the connections it holds."""
        self.unstalled.set()

    def close(self):
        """The session is gone: nothing answers at the path any more."""
        self.unstalled.set()
        if self._open:
            self._open = False
            self._sock.close()
            try:
                os.unlink(self.path)
            except OSError:
                pass

    def remove(self):
        self.close()
        shutil.rmtree(self.dir, True)


# ── one hook invocation ─────────────────────────────────────────────────────

class HookRun:
    """One running hook command. `finish()` waits, within its timeout."""

    def __init__(self, event, entry, process):
        self.event, self.entry, self.process = event, entry, process
        self.code = self.out = self.err = None

    @property
    def is_async(self):
        return bool(self.entry.get("asyncRewake"))

    def finish(self, deadline=None):
        limit = float(self.entry.get("timeout") or 60)
        if deadline is not None:
            limit = min(limit, deadline)
        try:
            out, err = self.process.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            self.process.kill()
            out, err = self.process.communicate()
            self.code = "killed"
        else:
            self.code = self.process.returncode
        self.out, self.err = out, err
        return self

    def context(self):
        """additionalContext from the hook's stdout JSON, or "". A hook
        killed at its timeout gives none: the host discards what it printed."""
        if self.code == "killed":
            return ""
        try:
            data = json.loads(self.out or "")
        except ValueError:
            return ""
        return ((data or {}).get("hookSpecificOutput") or {}).get(
            "additionalContext") or ""

    def __repr__(self):
        return ("<hook %s %r exit %s>\n--- stdout\n%s--- stderr\n%s"
                % (self.event, self.entry.get("command"), self.code,
                   self.out, self.err))


# ── the host ────────────────────────────────────────────────────────────────

class FakeHost:
    """Claude Code for one session of one agent's project."""

    def __init__(self, case, agent, session=None, inbox=True,
                 inbox_mode="read", env=None, name=None, inherited=None,
                 transcript=True):
        """`agent` names the project (each agent is its own project); `name`
        is who the session speaks as, the project's name unless given, so two
        sessions can share one project. `inherited` is the environment the
        host itself was started with: this process's, unless a case hands it
        a hostile one. `transcript=False` is a host whose transcript cannot
        be read."""
        self.case, self.agent, self.name = case, agent, name or agent
        self.session = session or "%s-%s" % (self.name, secrets.token_hex(4))
        self.token = secrets.token_hex(16)
        self.extra = dict(env or {})
        self.inherited = os.environ if inherited is None else inherited
        self.transcript = os.path.join(case.project(agent),
                                       self.session + ".jsonl")
        if transcript:
            with open(self.transcript, "a") as f:
                f.write('{"type":"user"}\n')
        self.inbox = (FakeInbox(self.token, inbox_mode,
                                transcript and self.transcript)
                      if inbox else None)
        if self.inbox:
            case.addCleanup(self.inbox.remove)

    # what setup registered
    def settings(self):
        merged = {}
        base = os.path.join(self.case.project(self.agent), ".claude")
        for name in ("settings.json", "settings.local.json"):
            path = os.path.join(base, name)
            if not os.path.exists(path):
                continue
            with open(path) as f:
                data = json.load(f)
            for event, groups in (data.get("hooks") or {}).items():
                merged.setdefault(event, []).extend(groups)
        return merged

    def entries(self, event, tool="Bash"):
        """Every command hook registered for `event`, in order."""
        found = []
        for group in self.settings().get(event, []):
            matcher = group.get("matcher")
            if matcher and event == "PostToolUse" \
                    and not re.fullmatch(matcher, tool):
                continue
            for hook in group.get("hooks") or []:
                if hook.get("type") == "command":
                    found.append(hook)
        return found

    def commands(self):
        return {h["command"] for groups in self.settings().values()
                for g in groups for h in g.get("hooks") or []
                if h.get("type") == "command"}

    # the env a hook gets
    def env(self, extra=None):
        env = scrubbed(self.inherited)
        env.update(self.case.env(agent=self.agent))
        env.update({
            "CLAUDE_CODE_SESSION_ID": self.session,
            "LLM_CHAT_SERVER": self.case.url,
            "LLM_CHAT_HEARTBEAT_SEC": HEARTBEAT_FOR_CASES,
        })
        if self.inbox:
            env["CLAUDE_CODE_MESSAGING_SOCKET"] = self.inbox.path
            env["CLAUDE_CODE_MESSAGING_TOKEN"] = self.token
        env.update(self.extra)
        env.update(extra or {})
        return {k: v for k, v in env.items() if v is not None}

    def payload(self, event, **more):
        project = self.case.project(self.agent)
        data = {"session_id": self.session, "hook_event_name": event,
                "cwd": project,
                "transcript_path": self.transcript}
        if event == "SessionStart":
            data["source"] = "startup"
        if event == "PostToolUse":
            data.update({"tool_name": "Bash",
                         "tool_input": {"command": "true"},
                         "tool_response": {"stdout": ""}})
        data.update(more)
        return data

    def cli(self, *args, env=None, **kw):
        """The executable as this session's name, from its project."""
        extra = {"CLAUDE_CODE_SESSION_ID": self.session}
        extra.update(env or {})
        args = list(args)
        if args and args[0] in AS_COMMANDS and "--as" not in args:
            args += ["--as", self.name]
        return self.case.cli(*args, agent=self.agent, env=extra, **kw)

    def ok(self, *args, **kw):
        result = self.cli(*args, **kw)
        self.case.assertEqual(result.code, 0, result)
        return result

    # running hooks
    def start(self, event, env=None, **payload):
        """Start every hook for `event`; the runs, unfinished."""
        runs = []
        for entry in self.entries(event):
            process = subprocess.Popen(
                ["/bin/sh", "-c", entry["command"]],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
                cwd=self.case.project(self.agent), env=self.env(env))
            process.stdin.write(json.dumps(self.payload(event, **payload)))
            process.stdin.close()
            process.stdin = None      # communicate() must not flush it again
            self.case.addCleanup(
                lambda p=process: p.poll() is None and p.kill())
            runs.append(HookRun(event, entry, process))
        return runs

    def run_command(self, command, deadline=DEADLINE):
        """Any command, run exactly as a hook is: same shell, cwd and env."""
        entry = {"type": "command", "command": command, "timeout": deadline}
        process = subprocess.Popen(
            ["/bin/sh", "-c", command], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            cwd=self.case.project(self.agent), env=self.env())
        return HookRun("probe", entry, process).finish(deadline)

    def run(self, event, env=None, deadline=None, **payload):
        """Run the hooks for `event` to the end; the finished runs."""
        return [r.finish(deadline) for r in self.start(event, env, **payload)]

    def tool_call(self, env=None):
        """One tool call's PostToolUse; the context it injected."""
        return "".join(r.context() for r in self.run("PostToolUse", env))

    def stop(self, env=None):
        """A turn ends: the Stop hooks. With an inbox they hand off and return."""
        return self.run("Stop", env, deadline=DEADLINE)

    def turn(self):
        """What a turn the inbox started would fire: a tool call, then Stop."""
        context = self.tool_call()
        self.stop()
        return context

    # the listener, from its documented records (WAKE-005)
    def state_dir(self):
        return os.path.join(self.case.project(self.agent), ".llm_chat",
                            "sessions", self.session)

    def record(self, name):
        path = os.path.join(self.state_dir(), name)
        try:
            with open(path) as f:
                return f.read()
        except OSError:
            return None

    def listener_pid(self):
        text = (self.record("wake.pid") or "").strip()
        return int(text) if text.isdigit() else None

    def alive_mark(self):
        """wake.alive's identity: it is replaced whole on each write, so a
        new (inode, mtime) is a new write. None while it does not exist."""
        try:
            st = os.stat(os.path.join(self.state_dir(), "wake.alive"))
        except OSError:
            return None
        return st.st_ino, st.st_mtime_ns

    def armed(self):
        """Stop, then wait for the listener to finish its first passes and
        start waiting. Its pid."""
        before = self.alive_mark()
        self.stop()
        return self.settled(before)

    def settled(self, before=None, deadline=DEADLINE):
        """Wait until a listener has written wake.alive twice since `before`
        (the mark seen before it was started): the first write is on arming,
        the second after both of its opening passes, right before it waits on
        its doorbells. Its pid, or None.

        Measured on the reference executable, 2026-12-23. Where a listener
        does not write wake.alive this way, settled() times out and the case
        fails loudly rather than racing."""
        seen = [before]

        def twice():
            now = self.alive_mark()
            if now is not None and now != seen[-1]:
                seen.append(now)
            return len(seen) >= 3
        if not wait_until(twice, deadline):
            return None
        return self.listener_pid()

    def gone(self, pid, deadline=DEADLINE):
        return wait_until(lambda: not self.running(pid), deadline)

    @staticmethod
    def running(pid):
        if not pid:
            return False
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        # a zombie is not running; only our own children could be one
        state = _ps(pid, "stat")
        return bool(state) and not state.startswith("Z")

    # cleanup
    def ours(self, pid):
        """Is `pid` a process this case started? Three checks, all needed."""
        command = _ps(pid, "command")
        if not command or not any(c in command for c in self.commands()):
            return False
        marker = "LLM_CHAT_STORE=" + os.path.join(self.case.sandbox, "store")
        if marker not in _environment(pid):
            return False
        age = _elapsed(pid)
        return age is not None and age <= time.time() - self.case.started_at + 1

    def signal_if_ours(self, pid, sig=signal.SIGTERM):
        if pid and self.ours(pid):
            try:
                os.kill(pid, sig)
                return True
            except OSError:
                return False
        return False

    def watchers(self):
        """The missed-wake watchers (`llm-chat-wake --watch AT`) running for
        this case, by pid: each one passes `ours` too."""
        listing = subprocess.run(["ps", "-ax", "-ww", "-o", "pid=,command="],
                                 capture_output=True, text=True).stdout
        found = []
        for line in listing.splitlines():
            pid, _, command = line.strip().partition(" ")
            if pid.isdigit() and "llm-chat-wake" in command \
                    and " --watch " in command and self.ours(int(pid)):
                found.append(int(pid))
        return found

    def reap(self):
        """End every process this case's hooks left behind, and nothing else."""
        candidates = set()
        listing = subprocess.run(["ps", "-ax", "-o", "pid=,command="],
                                 capture_output=True, text=True).stdout
        commands = self.commands()
        for line in listing.splitlines():
            pid, _, command = line.strip().partition(" ")
            if pid.isdigit() and any(c in command for c in commands):
                candidates.add(int(pid))
        for pid in candidates:
            self.signal_if_ours(pid, signal.SIGKILL)


def _ps(pid, field):
    done = subprocess.run(["ps", "-ww", "-o", field + "=", "-p", str(pid)],
                          capture_output=True, text=True)
    return done.stdout.strip()


def _environment(pid):
    """The environment `pid` was started with, as text, or ""."""
    try:
        with open("/proc/%d/environ" % pid, "rb") as f:
            return f.read().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        pass
    return _ps_env(pid)


def _ps_env(pid):
    done = subprocess.run(["ps", "-E", "-ww", "-o", "command=", "-p", str(pid)],
                          capture_output=True, text=True)
    return done.stdout


def _elapsed(pid):
    """Seconds since `pid` started, from ps's [[dd-]hh:]mm:ss, or None."""
    text = _ps(pid, "etime")
    if not text:
        return None
    days, _, clock = text.rpartition("-")
    parts = [int(p) for p in clock.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return (int(days or 0) * 86400 + parts[0] * 3600 + parts[1] * 60
            + parts[2])


# ── the base case for delivery and waking ───────────────────────────────────

class HostCase(Case):
    """A Case whose sandbox path is short enough for the doorbell sockets.

    Doorbells live under TMPDIR, and macOS caps a socket path at 104 bytes. A
    sandbox under the default macOS temp dir is long enough that even the
    hashed doorbell name does not fit, so these cases put theirs under /tmp.
    """

    sandbox_parent = "/tmp"
    needs_faults = True        # the hooks run against the fake server

    def setUp(self):
        self.started_at = time.time()
        super().setUp()
        for path in MANAGED_SETTINGS:
            if os.path.exists(path):
                self.skipTest(
                    "NOT JUDGED ON THIS RUN: %s exists, and the hooks read "
                    "crossSessionInbound from it, so the inbox cases would run "
                    "the fallback path. Rows %s are not covered by this run."
                    % (path, ", ".join(getattr(self, "rows_judged", ()))
                       or "of this case"))

    def host(self, agent, room=None, setup=True, **kw):
        """`setup <room> --as <agent>` in a session, then its fake host."""
        host = FakeHost(self, agent, **kw)
        self.addCleanup(host.reap)
        if setup:
            host.ok("setup", room or self.room())
        self.assert_claude_is_the_stub(host)
        return host

    def assert_claude_is_the_stub(self, host):
        found = shutil.which("claude", path=host.env()["PATH"])
        self.assertEqual(found, os.path.join(self.sandbox, "stubs", "claude"),
                         "a real `claude` is reachable from the hooks' PATH")

    def say(self, room, text, *flags, agent="acme"):
        return self.ok("say", room, text, *flags, agent=agent)

    def wake_of(self, host, count=1):
        """The text of the `count`th post into `host`'s inbox; fails if it
        never comes."""
        posts = host.inbox.wait_posts(count)
        self.assertGreaterEqual(len(posts), count,
                                "no wake was posted within %ss; exits: %s"
                                % (DEADLINE, host.record("wake.exit")))
        self.assertTrue(posts[count - 1]["token_ok"], posts[count - 1])
        return host.inbox.texts()[count - 1]

    def assert_rang(self, said, *names):
        """`say` reported ringing exactly `names` (none: no rang line)."""
        lines = [ln.strip() for ln in said.out.splitlines()
                 if ln.strip().startswith("rang ")]
        if not names:
            self.assertEqual(lines, [], said)
            return
        self.assertEqual(lines, ["rang %d listening now: %s"
                                 % (len(names), ", ".join(names))], said)

    @staticmethod
    def passive_part(text):
        """What follows the first "not addressed to you" pointer line."""
        _, _, rest = text.partition("not addressed to you")
        return rest

    @staticmethod
    def full_part(text):
        """What comes before it: the messages delivered in full."""
        return text.partition("not addressed to you")[0]
