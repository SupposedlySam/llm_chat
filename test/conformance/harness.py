"""The conformance harness: drive an llm_chat executable from the outside.

THE RULE. Nothing here imports, loads or patches anything from `bin/`,
`triggers/` or `hub/`. The executable under test is a path, run as a child
process; everything a case knows about it comes from argv, stdin, env,
stdout/stderr, the exit code, `--json` output, documented files on disk and the
HTTP wire. test_meta.py enforces that for every file in this package.

THE ONE SETTING. `LLM_CHAT_CONFORMANCE_EXE` names the executable to judge. Its
default is this repo's own CLI. Point it at another implementation, or at a
deliberately broken wrapper, and the same cases judge that instead.

THE SERVER. `FakeZonai` is a real HTTP server on a free port speaking the
zonai wire: `GET /db/list?body=`, `POST /db`, `PATCH /db`, `DELETE /db`, with
`eq`/`gt`/`lt`/`and`/`or` where-clauses, the `{"data": ...}` envelope, and at
most 500 rows in one list (listing.py). It is strict
about columns: a column the Dart schema (lib/src/schemas/*.dart, the server's
published schema) does not declare is a 500, as an unknown column is against
the real server. It takes faults (throttle, fail, delay, reset, cut) so exit
codes 3 and 4 can be produced on demand, which a real server cannot do.

`LLM_CHAT_CONFORMANCE_SERVER=<url>` runs the non-fault cases against a real
server instead. Port 7717 is refused, so the live server is never touched.

THE COPY. A program may keep state beside itself (this one keeps it in its
checkout's `.llm_chat/`). So the executable is never run where it lies: each
test process runs a copy of it, and a case that runs a long-lived bridge runs
its own copy. What is copied is the executable's directory whole, and beside it
the small, visible files and folders of the directory above (an install script,
templates), never hidden ones, so nothing the real checkout keeps is read or
written. A directory too big to be a program's own is refused, by name.
"""
import atexit
import functools
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import listing

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))

# The one setting. The default is the only place this package names the CLI's
# location, and test_meta.py allows exactly this one literal.
EXE_SETTING = "LLM_CHAT_CONFORMANCE_EXE"
DEFAULT_EXE = os.path.join(ROOT, "bin", "llm_chat")
SERVER_SETTING = "LLM_CHAT_CONFORMANCE_SERVER"
LIVE_PORT = 7717

# The commands that take `--as`, per their documented usage.
AS_COMMANDS = {"open", "join", "setup", "say", "mode", "pending", "read",
               "leave", "close", "owed", "delete", "topic", "briefing"}


def exe():
    """The executable under judgement, from the one setting."""
    return os.environ.get(EXE_SETTING) or DEFAULT_EXE


# What a program's own directory may hold before copying it is refused, and the
# most a file or folder beside it may hold and still be copied with it.
COPY_MAX_FILES = 400
COPY_MAX_BYTES = 16 * 2 ** 20
SIBLING_MAX_BYTES = 2 ** 20
_SKIP = shutil.ignore_patterns("__pycache__")
_copies = {}
_copy_lock = threading.Lock()


class CopyRefused(Exception):
    pass


def _size(path, max_files, max_bytes):
    """(files, bytes) under `path`, or None once either passes its limit."""
    files = total = 0
    for top, dirs, names in os.walk(path):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in names:
            full = os.path.join(top, name)
            if os.path.islink(full):
                continue
            files += 1
            total += os.path.getsize(full)
            if files > max_files or total > max_bytes:
                return None
    return files, total


def copy_program(into, name="checkout"):
    """Copy the executable under judgement into `into/name`; the copy's path.

    The executable's directory is copied whole; of the directory above, each
    visible file or folder under SIBLING_MAX_BYTES comes too. Raises
    CopyRefused, naming the fix, for a directory too big to be its own."""
    source = os.path.abspath(exe())
    home = os.path.dirname(source)
    if _size(home, COPY_MAX_FILES, COPY_MAX_BYTES) is None:
        raise CopyRefused(
            "refusing to copy %s to run %s: it holds more than %d files or "
            "%d MB, so it is not the program's own directory. Every case runs "
            "a copy, so the program's state never lands beside the real one. "
            "Point %s at an executable in a directory of its own (a wrapper "
            "script alone in an empty directory will do)."
            % (home, os.path.basename(source), COPY_MAX_FILES,
               COPY_MAX_BYTES // 2 ** 20, EXE_SETTING))
    above = os.path.dirname(home)
    root = os.path.join(into, name)
    os.makedirs(root)
    for name in sorted(os.listdir(above)):
        path = os.path.join(above, name)
        if name.startswith(".") or path == home or os.path.islink(path):
            continue
        if os.path.isfile(path):
            if os.path.getsize(path) <= SIBLING_MAX_BYTES:
                shutil.copy2(path, os.path.join(root, name))
        elif os.path.isdir(path):
            if _size(path, COPY_MAX_FILES, SIBLING_MAX_BYTES) is not None:
                shutil.copytree(path, os.path.join(root, name), ignore=_SKIP)
    target = os.path.join(root, os.path.basename(home))
    shutil.copytree(home, target, ignore=_SKIP)
    made = os.path.join(target, os.path.basename(source))
    _roots[made] = root
    return made


# The root each copy was made in, by the copy's executable: where the
# documented files beside the program (install.sh, game_loop.offer.json) are.
_roots = {}


def checkout(program_copy):
    """The root copy_program made for `program_copy`."""
    return _roots[program_copy]


def program():
    """This test process's copy of the executable, made on first use."""
    with _copy_lock:
        made = _copies.get(os.getpid())
        if made is None:
            into = tempfile.mkdtemp(prefix="llm_chat-program-")
            atexit.register(shutil.rmtree, into, True)
            made = _copies[os.getpid()] = copy_program(into)
        return made


def parsed(text):
    """stdout as JSON, or None. A value, never an exception."""
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


# ── behavior IDs ────────────────────────────────────────────────────────────

def proves(*ids):
    """Name the behavior IDs (docs/behaviors.md) a test method proves."""
    def mark(fn):
        fn.proves = tuple(ids)
        return fn
    return mark


# ── the schema the fake enforces ────────────────────────────────────────────

_COLUMN = re.compile(r"\$\.\w+\(\s*['\"]([a-z_][a-z0-9_]*)['\"]")
_TABLE = re.compile(r"\btable\(\s*['\"]([a-z_][a-z0-9_]*)['\"]")


@functools.lru_cache(maxsize=1)
def schema():
    """{table: {column}} as the server publishes it in lib/src/schemas."""
    found = {}
    directory = os.path.join(ROOT, "lib", "src", "schemas")
    for name in sorted(os.listdir(directory)):
        if name.endswith(".dart"):
            with open(os.path.join(directory, name)) as f:
                source = f.read()
            tables = _TABLE.findall(source)
            if tables:
                found[tables[0]] = frozenset(_COLUMN.findall(source))
    return found


def _where_columns(where):
    if not where:
        return set()
    if where.get("type") in ("and", "or"):
        out = set()
        for clause in where.get("conditions", []):
            out |= _where_columns(clause)
        return out
    return {where.get("column")}


# ── the fake server, on the real wire ───────────────────────────────────────

# The server stamps created_at itself. Its clock is kept apart from the
# client's here: on one machine both can land in the same millisecond, and a
# client that compares the two would then pass by luck.
SERVER_CLOCK_AHEAD_MS = 25


class Fault(Exception):
    def __init__(self, status, body, headers=None):
        self.status, self.body, self.headers = status, body, headers or {}


class Dropped(Exception):
    """The connection is torn down instead of answered.

    `cut` sends the headers and only part of the body, so the client sees a
    short answer; otherwise the socket is reset with no answer at all."""

    def __init__(self, payload=None, cut=False, status=200):
        self.payload, self.cut, self.status = payload, cut, status


class FakeZonai:
    """An in-memory zonai behind a real socket. One per case."""

    def __init__(self):
        self.tables = {name: [] for name in schema()}
        self.wire = []              # (method, table, op, payload) per request
        self.faults = []            # [table, op, remaining, kind, arg]
        self.holds = []             # Hold, each used once
        self.unknown = []           # columns the client named that do not exist
        self._lock = threading.RLock()
        self._next_id = 0
        self._server = None
        self.url = None

    # lifecycle
    def start(self, port=0):
        """Listen on a free port, or on `port` again after stop(): the same
        server, store and all, come back where its clients look for it."""
        handler = _handler_for(self)
        try:
            server = _V6Server(("::1", port), handler)
            host = "localhost"
        except OSError:
            server = ThreadingHTTPServer(("127.0.0.1", port), handler)
            host = "127.0.0.1"
        server.daemon_threads = True
        self._server = server
        self.url = "http://%s:%d" % (host, server.server_address[1])
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return self

    def stop(self):
        for hold in self.holds:
            hold.release("stop")
        if self._server:
            self._server.shutdown()
            self._server.server_close()

    # faults
    def throttle(self, table, op, times=99):
        """429, as zonai 0.9.1 sends it: JSON body, Retry-After, X-RateLimit-*."""
        self.faults.append([table, op, times, "throttle", None])

    def fail(self, table, op, status=500, times=1):
        self.faults.append([table, op, times, "fail", status])

    def delay(self, table, op, seconds, times=99):
        self.faults.append([table, op, times, "delay", seconds])

    def reset(self, table, op, apply=True, times=1):
        """Reset the connection with no answer, after applying the request
        (apply=True: it landed) or before (apply=False: it did not)."""
        self.faults.append([table, op, times, "reset", apply])

    def cut(self, table, op, times=1):
        """Apply the request, then send an answer shorter than it says."""
        self.faults.append([table, op, times, "cut", None])

    def fail_cut(self, table, op, status, times=1):
        """Refuse with `status`, sending only part of the error's body."""
        self.faults.append([table, op, times, "fail_cut", status])

    def hold(self, table, op, match=None, after_apply=False, until=None,
             limit=20.0):
        """Hold the first matching request at the server: a barrier, not a
        delay. `after_apply`: the change lands first and only the answer is
        held. `until(method, table, op, request)` releases it when another
        request that it accepts arrives while it is held; the case can also
        release it. "*" is any table, or any op, as in a fault. It is never held past `limit` seconds."""
        hold = Hold(table, op, match, after_apply, until, limit)
        with self._lock:
            self.holds.append(hold)
        return hold

    def _take_hold(self, table, op, request):
        with self._lock:
            for hold in self.holds:
                if hold.claim(table, op, request):
                    return hold
        return None

    def _fault(self, table, op):
        with self._lock:
            for fault in self.faults:
                if fault[0] in (table, "*") and fault[1] in (op, "*") \
                        and fault[2] > 0:
                    fault[2] -= 1
                    return fault
        return None

    # arranging and inspecting state
    def rows(self, table, **eq):
        with self._lock:
            return [dict(r) for r in self.tables.get(table, [])
                    if all(r.get(k) == v for k, v in eq.items())]

    def channel(self, name):
        found = self.rows("channels", name=name)
        return found[0] if found else None

    def wrote(self, table, op=None):
        return [w for w in self.wire if w[1] == table and w[2] != "list"
                and (op is None or w[2] == op)]

    # the endpoints
    def handle(self, method, path, query, body):
        if method == "GET" and path == "/db/list":
            request = parsed(query.get("body", [""])[0]) or {}
            table, op = request.get("table"), "list"
        else:
            request = parsed(body) or {}
            table = request.get("table")
            op = {"POST": "create", "PATCH": "update",
                  "DELETE": "delete"}.get(method)
            if path != "/db" or op is None:
                raise Fault(404, {"error": "no route %s %s" % (method, path)})
        self.wire.append((method, table, op, request))
        if table not in self.tables:
            raise Fault(404, {"error": "unknown collection %r" % table})
        for held in list(self.holds):
            held.saw(method, table, op, request)
        hold = self._take_hold(table, op, request)
        if hold and not hold.after_apply:
            hold.block()
        fault = self._fault(table, op)
        if fault:
            kind = fault[3]
            if kind == "throttle":
                raise Fault(429, {"collection": table, "operation": op},
                            {"Retry-After": "0", "X-RateLimit-Limit": "60",
                             "X-RateLimit-Reset": "0"})
            if kind == "fail":
                raise Fault(fault[4], {"error": "injected"})
            if kind == "fail_cut":
                raise Dropped({"error": "injected"}, cut=True, status=fault[4])
            if kind == "delay":
                time.sleep(fault[4])
            if kind == "reset" and not fault[4]:
                raise Dropped()
        columns = schema()[table]
        named = _where_columns(request.get("where"))
        named |= {term.get("column") for term in request.get("order_by") or []}
        if op == "create":
            named |= set(request.get("object") or {})
        if op == "update":
            for update in request.get("updates") or []:
                named |= set(update.get("object") or {})
        bad = sorted(c for c in named if c not in columns)
        if bad:
            self.unknown.append((table, bad))
            raise Fault(500, {"error": "no such column: %s" % ", ".join(bad)})
        try:
            with self._lock:
                answer = self._apply(table, op, request)
        except listing.Unsupported as problem:
            raise Fault(400, {"error": str(problem)}) from None
        finally:
            if hold:
                hold.judged.set()
        if hold and hold.after_apply:
            hold.block()
        if fault and fault[3] in ("reset", "cut"):
            raise Dropped(answer, cut=fault[3] == "cut")
        return answer

    def _apply(self, table, op, request):
        rows = self.tables[table]
        where = request.get("where")
        if op == "list":
            return {"data": listing.answer(rows, request)}
        if op == "create":
            self._next_id += 1
            now = int(time.time() * 1000) + SERVER_CLOCK_AHEAD_MS
            row = {c: None for c in schema()[table]}
            row.update(request.get("object") or {})
            # AFTER the client's fields: the real server ignores the
            # created_at it is sent and stamps its own (measured on 0.9.1).
            row.update({"id": "%s-%d" % (table, self._next_id),
                        "created_at": now})
            if "updated_at" in row:
                row["updated_at"] = now
            rows.append(row)
            return {"data": dict(row)}
        if op == "update":
            fields = {}
            for update in request.get("updates") or []:
                fields.update(update.get("object") or {})
            hit = 0
            for row in rows:
                if listing.matches(row, where):
                    row.update(fields)
                    hit += 1
            if not hit:
                # zonai 0.9.1, measured: an update that matches no row is a
                # 404, for a gone id and for a filter that leaves it out alike.
                raise Fault(404, {"error": "Record not found (table: %s)"
                                  % table})
            return {"data": {"updated": hit}}
        keep = [r for r in rows if not listing.matches(r, where)]
        gone = len(rows) - len(keep)
        rows[:] = keep
        return {"data": {"deleted": gone}}


class Hold:
    """One request held at the fake server until something releases it.

    `reached` is set once the request is held (after its change was applied,
    for an after-apply hold). `released_by` says what let it go: "until" (the
    request it was waiting for arrived while it was held), "case", or
    "limit". `judged` is set once the server has applied or refused it.
    `seen` lists the requests that arrived while it was held, so a
    case can prove two things overlapped instead of assuming it."""

    def __init__(self, table, op, match, after_apply, until, limit):
        self.table, self.op, self.match = table, op, match
        self.after_apply, self.until, self.limit = after_apply, until, limit
        self.reached = threading.Event()
        self.judged = threading.Event()
        self._released = threading.Event()
        self.released_by = None
        self.seen = []
        self._used = False

    def claim(self, table, op, request):
        if self._used or self.table not in (table, "*") \
                or self.op not in (op, "*"):
            return False
        if self.match and not self.match(request):
            return False
        self._used = True
        return True

    def holding(self):
        return self.reached.is_set() and not self._released.is_set()

    def saw(self, method, table, op, request):
        if not self.holding():
            return
        self.seen.append((method, table, op, request))
        if self.until and self.until(method, table, op, request):
            self.release("until")

    def block(self):
        self.reached.set()
        if not self._released.wait(self.limit):
            self.release("limit")

    def release(self, by="case"):
        if not self._released.is_set():
            self.released_by = by
            self._released.set()

    def wait(self, deadline=10.0):
        return self.reached.wait(deadline)


class _V6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def _handler_for(fake):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _serve(self):
            split = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(split.query)
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8") if length else ""
            try:
                status, payload, headers = 200, fake.handle(
                    self.command, split.path, query, body), {}
            except Fault as fault:
                status, payload, headers = fault.status, fault.body, fault.headers
            except Dropped as drop:
                self._drop(drop)
                return
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def _drop(self, drop):
            self.close_connection = True
            if drop.cut:
                data = json.dumps(drop.payload).encode("utf-8")
                self.send_response(drop.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data[:len(data) // 2])
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            # SO_LINGER 0: close() sends RST, not FIN.
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                       struct.pack("ii", 1, 0))
            self.connection.close()

        do_GET = do_POST = do_PATCH = do_DELETE = _serve
    return Handler


def closed_port():
    """A port on localhost with nothing listening: the unreachable server."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


# ── one invocation's result ─────────────────────────────────────────────────

class Result:
    def __init__(self, argv, code, out, err):
        self.argv, self.code, self.out, self.err = argv, code, out, err
        self.json = parsed(out)

    @property
    def both(self):
        return self.out + self.err

    def __repr__(self):
        return ("<exit %s for %s>\n--- stdout\n%s--- stderr\n%s"
                % (self.code, " ".join(self.argv[1:]), self.out, self.err))


# ── the tools a program runs by name, replaced in every sandbox ─────────────
#
# THE DANGER IS THE REAL MACHINE. `setup` registers with `claude`, secrets go
# to the login Keychain through `security` and are locked with `age`, `reload`
# drives a VS Code window with `osascript`, `self` fetches with `git`. HOME
# does not fence any of that: `security` writes the login Keychain whatever
# HOME says. So every sandbox puts its own of each first on PATH:
#
#   security     a Keychain in <sandbox>/keychain.json: find-generic-password
#                -s ITEM [-w], add-generic-password, and `-i` reading
#                add-generic-password [-U] -a ACCT -s ITEM -X HEX from stdin
#   age,         toy age with real age's argv (age-keygen; age-keygen -y FILE;
#   age-keygen   age --armor -r PUB...; age -d -i FILE). TOY: the armor is
#                base64, not encryption. A wrong identity fails as age does.
#   osascript    a tripwire: records the call and fails, so no window moves
#   git          passes through to the system git, but refuses any argv
#                naming a remote URL (`://`, `user@host:`), so nothing here
#                reaches a network
#
# Each records its argv as a JSON line in <sandbox>/tools.log (tool_calls()).
# `security -i`'s stdin is recorded without the `-X` value.
#
# THE LIMIT. These replace only what a program finds on PATH, which
# behaviors.md promises (TOOL-001) and the logs prove. A program that called
# /usr/bin/security or the Keychain API directly would reach the real
# Keychain, and one with an age library built in would meet none of this.
# So every secret case runs `secret key` first and fails at once unless the
# fake `security` saw it; but that one `secret key` could still reach the real
# Keychain in such a program. Likewise `reload`: its cases rely on the program
# refusing, and on the tripwire only for a program that finds osascript on
# PATH.

TOOLS_LOG = "tools.log"
_STUB_HEAD = "#!%s -IS\n" % sys.executable

_STUB_LOG = r'''
import json, os, sys
LOG = @LOG@
def record(tool, argv, **more):
    entry = dict(tool=tool, argv=argv, **more)
    with open(LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")
'''

_SECURITY = r'''
STORE = @STORE@
def load():
    try:
        with open(STORE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}
def save(items):
    with open(STORE + ".new", "w") as f:
        json.dump(items, f)
    os.replace(STORE + ".new", STORE)
def flag(args, name):
    i = args.index(name) + 1 if name in args else len(args)
    return args[i] if i < len(args) else None
def find(args):
    item, items = flag(args, "-s"), load()
    if item not in items:
        sys.stderr.write("security: The specified item could not be found "
                         "in the keychain.\n")
        return 44
    value = bytes.fromhex(items[item]["hex"])
    if "-w" in args:
        try:
            text = value.decode("utf-8")
            shown = text if text.isprintable() else value.hex()
        except UnicodeDecodeError:
            shown = value.hex()
        sys.stdout.write(shown + "\n")
    else:
        sys.stdout.write('keychain: "sandbox"\n    "svce"<blob>="%s"\n' % item)
    return 0
def add(args):
    item, account, value = flag(args, "-s"), flag(args, "-a"), flag(args, "-X")
    if value is None and flag(args, "-w") is not None:
        value = flag(args, "-w").encode().hex()
    if not item or value is None:
        return 1
    items = load()
    if item in items and "-U" not in args:
        sys.stderr.write("security: The specified item already exists in "
                         "the keychain.\n")
        return 45
    items[item] = {"account": account, "hex": value}
    save(items)
    return 0
args = sys.argv[1:]
if args == ["-i"]:
    code = 0
    for line in sys.stdin.read().splitlines():
        words = line.split()
        shown = [("<hidden>" if i and words[i - 1] == "-X" else w)
                 for i, w in enumerate(words)]
        record("security", args, stdin=shown)
        if words[:1] == ["add-generic-password"]:
            code = add(words) or code
        elif words:
            code = 1
    sys.exit(code)
record("security", args)
if args[:1] == ["find-generic-password"]:
    sys.exit(find(args))
if args[:1] == ["add-generic-password"]:
    sys.exit(add(args))
sys.exit(1)
'''

_AGE = r'''
import base64, hashlib, re
BECH = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
PUBLIC = re.compile(r"age1[02-9ac-hj-np-z]{58}")
BEGIN, END = ("-----BEGIN AGE ENCRYPTED FILE-----",
              "-----END AGE ENCRYPTED FILE-----")
def public_of(identity):
    digest = hashlib.sha512(identity.strip().encode()).digest()
    return "age1" + "".join(BECH[b % 32] for b in digest[:58])
def identity_in(path):
    with open(path) as f:
        for line in f:
            if line.startswith("AGE-SECRET-KEY-"):
                return line.strip()
    return None
def fail(why):
    sys.stderr.write("age: error: %s\n" % why)
    sys.exit(1)
tool, args = os.path.basename(sys.argv[0]), sys.argv[1:]
record(tool, args)
out = sys.stdout.buffer
if tool == "age-keygen":
    if args[:1] == ["-y"] and len(args) == 2:
        identity = identity_in(args[1])
        if not identity:
            fail("no identity in %s" % args[1])
        out.write((public_of(identity) + "\n").encode())
        sys.exit(0)
    if args:
        fail("unknown arguments")
    identity = "AGE-SECRET-KEY-1" + "".join(
        BECH[b % 32] for b in os.urandom(58)).upper()
    out.write(("# created: sandbox\n# public key: %s\n%s\n"
               % (public_of(identity), identity)).encode())
    sys.exit(0)
if args[:1] == ["-d"]:
    if len(args) != 3 or args[1] != "-i":
        fail("usage: age -d -i FILE")
    identity = identity_in(args[2])
    text = sys.stdin.read()
    if BEGIN not in text or END not in text:
        fail("not an armored age file")
    body = text.split(BEGIN, 1)[1].split(END, 1)[0]
    sealed = json.loads(base64.b64decode("".join(body.split())))
    if not identity or public_of(identity) not in sealed["to"]:
        fail("no identity matched any of the recipients")
    out.write(base64.b64decode(sealed["data"]))
    sys.exit(0)
if args[:1] != ["--armor"]:
    fail("usage: age --armor -r RECIPIENT...")
to = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "-r"]
if not to or any(not PUBLIC.fullmatch(r) for r in to):
    fail("malformed recipient")
data = base64.b64encode(sys.stdin.buffer.read()).decode()
sealed = base64.b64encode(json.dumps({"to": to, "data": data}).encode())
lines = [sealed[i:i + 64].decode() for i in range(0, len(sealed), 64)]
out.write(("\n".join([BEGIN] + lines + [END]) + "\n").encode())
'''

_TRIPWIRE = r'''
record(os.path.basename(sys.argv[0]), sys.argv[1:])
sys.stderr.write("the sandbox refuses %s\n" % os.path.basename(sys.argv[0]))
sys.exit(1)
'''

_GIT_GUARD = r'''
import re
REAL = @REAL@
args = sys.argv[1:]
remote = [a for a in args if "://" in a or re.match(r"^[\w.-]+@[\w.-]+:", a)]
record("git", args, refused=bool(remote))
if remote:
    sys.stderr.write("the sandbox refuses git naming a remote: %s\n" % remote)
    sys.exit(97)
if not REAL:
    sys.exit(127)
os.execv(REAL, ["git"] + args)
'''

_CLAUDE_RECORDING = r'''
LISTING = @LISTING@
args = sys.argv[1:]
record("claude", args)
if args[:2] == ["agents", "--json"] and os.path.exists(LISTING):
    with open(LISTING) as f:
        sys.stdout.write(f.read())
    sys.exit(0)
sys.exit(0 if args[:1] == ["mcp"] else 1)
'''


def _write_stub(path, body, **values):
    text = _STUB_HEAD + _STUB_LOG + body
    for name, value in values.items():
        text = text.replace("@%s@" % name, repr(value))
    with open(path + ".new", "w") as f:
        f.write(text)
    os.chmod(path + ".new", 0o755)
    os.replace(path + ".new", path)


def system_git():
    """The system's git, which the guard passes through to; None if none."""
    return shutil.which("git", path="/usr/bin:/bin")


# The identity of every commit a case makes: the sandbox's, never the
# machine's, and a generic name.
GIT_IDENTITY = {"GIT_AUTHOR_NAME": "acme", "GIT_AUTHOR_EMAIL": "acme@example.invalid",
                "GIT_COMMITTER_NAME": "acme",
                "GIT_COMMITTER_EMAIL": "acme@example.invalid",
                "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


# ── the base case: a sandbox, a server, and a way to run the executable ─────

class Case(unittest.TestCase):
    """Each test gets its own home, project, store, temp dir and server."""

    needs_faults = False       # a case that injects faults skips on a real server
    sandbox_parent = None      # where the sandbox goes; None is the temp dir
    maxDiff = None

    def setUp(self):
        path = exe()
        if not (os.path.isfile(path) and os.access(path, os.X_OK)):
            self.fail("%s=%s is not an executable file" % (EXE_SETTING, path))
        try:
            self.program = program()
        except CopyRefused as e:
            self.fail(str(e))
        self.sandbox = tempfile.mkdtemp(prefix="llm_chat-conf-",
                                        dir=self.sandbox_parent)
        self.addCleanup(shutil.rmtree, self.sandbox, True)
        for part in ("home", "projects", "store", "tmp", "stubs"):
            os.makedirs(os.path.join(self.sandbox, part))
        # `claude` on PATH is a stub that fails, so asking the host which
        # sessions are live finds none and can never reach a real one.
        stub = os.path.join(self.sandbox, "stubs", "claude")
        with open(stub, "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(stub, 0o755)
        # `python3` on PATH is the interpreter running this suite, so an
        # executable that starts with `#!/usr/bin/env python3` is judged on the
        # Python CI chose, not on whatever /usr/bin happens to hold.
        os.symlink(sys.executable, os.path.join(self.sandbox, "stubs", "python3"))
        # The real machine's other tools, replaced: see "the tools a program
        # runs by name" above.
        self.install_security()
        stubs = os.path.join(self.sandbox, "stubs")
        _write_stub(os.path.join(stubs, "age"), _AGE, LOG=self.tools_log)
        os.symlink("age", os.path.join(stubs, "age-keygen"))
        _write_stub(os.path.join(stubs, "osascript"), _TRIPWIRE, LOG=self.tools_log)
        _write_stub(os.path.join(stubs, "git"), _GIT_GUARD, LOG=self.tools_log,
                    REAL=system_git())
        real = os.environ.get(SERVER_SETTING)
        if real:
            if self.needs_faults:
                self.skipTest("injects faults; %s names a real server" % SERVER_SETTING)
            port = urllib.parse.urlsplit(real).port
            if port == LIVE_PORT:
                self.fail("refusing %s=%s: port %d is the live server"
                          % (SERVER_SETTING, real, LIVE_PORT))
            self.server, self.url = None, real.rstrip("/")
        else:
            self.server = FakeZonai().start()
            self.addCleanup(self.server.stop)
            self.url = self.server.url
        self.session = None
        # Fresh room names on a shared real server; plain ones on the fake.
        self.suffix = "" if self.server else "-" + secrets.token_hex(3)

    def room(self, name="acme"):
        return name + self.suffix

    def project(self, agent="acme"):
        """Each agent is its own project, as two agents in two repos are."""
        path = os.path.join(self.sandbox, "projects", agent)
        os.makedirs(path, exist_ok=True)
        return path

    def env(self, extra=None, agent="acme"):
        """An allowlist, not a copy of os.environ: nothing real leaks in."""
        env = {
            "PATH": os.path.join(self.sandbox, "stubs") + ":/usr/bin:/bin",
            "HOME": os.path.join(self.sandbox, "home"),
            "TMPDIR": os.path.join(self.sandbox, "tmp"),
            "XDG_CONFIG_HOME": os.path.join(self.sandbox, "home", ".config"),
            "CLAUDE_PROJECT_DIR": self.project(agent),
            "LLM_CHAT_STORE": os.path.join(self.sandbox, "store"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if self.session:
            env["CLAUDE_CODE_SESSION_ID"] = self.session
        env.update(extra or {})
        return {k: v for k, v in env.items() if v is not None}

    def cli(self, *args, agent="acme", stdin=None, env=None, server=None,
            timeout=30):
        """Run the executable as `agent`, from that agent's own project.

        `--as <agent>` is appended to a command that takes it unless the args
        already carry `--as`, so a case reads as what it does:
        `self.cli("say", room, "hi", agent="bob")`. agent=None adds nothing.
        """
        argv = self.argv(args, agent, server)
        try:
            done = subprocess.run(
                argv, input=stdin, capture_output=True, text=True,
                env=self.env(env, agent or "acme"),
                cwd=self.project(agent or "acme"), timeout=timeout,
                stdin=None if stdin is not None else subprocess.DEVNULL)
        except subprocess.TimeoutExpired as e:
            self.fail("timed out after %ss: %s" % (timeout, " ".join(argv)))
            raise e
        return Result(argv, done.returncode, done.stdout, done.stderr)

    def argv(self, args, agent="acme", server=None):
        args = list(args)
        if agent and "--as" not in args and args and args[0] in AS_COMMANDS:
            args += ["--as", agent]
        return [self.program, "--server", server or self.url] + args

    def started(self, *args, agent="acme", env=None, piped=False):
        """The executable as a running process, for a case that kills it or
        holds its pipes. The caller waits for it; cleanup kills a straggler.

        `piped`: stdout and stderr are text pipes the case reads or closes;
        otherwise both go to /dev/null."""
        out = subprocess.PIPE if piped else subprocess.DEVNULL
        process = subprocess.Popen(
            self.argv(args, agent), env=self.env(env, agent or "acme"),
            cwd=self.project(agent or "acme"), stdin=subprocess.DEVNULL,
            stdout=out, stderr=out, text=True)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        return process

    def cli_without_server_flag(self, *args, env, agent="acme"):
        """Run with no `--server`, so the environment names the server. The
        env must name one that is not the live port: the default is never
        reached."""
        named = urllib.parse.urlsplit(env.get("LLM_CHAT_SERVER") or "")
        if not named.port or named.port == LIVE_PORT:
            self.fail("refusing to run without --server: LLM_CHAT_SERVER=%r"
                      % env.get("LLM_CHAT_SERVER"))
        argv = self.argv(args, agent)
        del argv[1:3]
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=30,
            env=self.env(env, agent or "acme"),
            cwd=self.project(agent or "acme"), stdin=subprocess.DEVNULL)
        return Result(argv, done.returncode, done.stdout, done.stderr)

    # helpers that state the common arrangements
    def ok(self, *args, **kw):
        result = self.cli(*args, **kw)
        self.assertEqual(result.code, 0, result)
        return result

    def opened(self, *extra, room=None, agent="acme"):
        room = room or self.room()
        self.ok("open", room, *extra, agent=agent)
        return room

    def joined(self, room, agent):
        return self.ok("join", room, agent=agent)

    # OBSERVING THROUGH THE EXECUTABLE, so a case reads the same against the
    # fake and against a real server: the transcript and the room listing are
    # both documented `--json` outputs.
    def transcript(self, room, agent="acme"):
        """Every message in the room, via `read --all --peek --json`."""
        result = self.ok("read", room, "--all", "--peek", "--json", agent=agent)
        self.assertIsInstance(result.json, list, result)
        return result.json

    def room_info(self, room):
        """The room's record from `channels --json` (closed ones included)."""
        result = self.ok("channels", "--json", agent=None)
        found = [r for r in (result.json or []) if r.get("name") == room]
        self.assertEqual(len(found), 1, result)
        return found[0]

    def assert_no_write(self, table):
        """Nothing was written to `table`. Wire-level, so the fake only."""
        if self.server:
            self.assertEqual(self.server.wrote(table, "create"), [],
                             "the executable wrote to %s" % table)

    # WHICH SESSIONS THE HOST SAYS ARE LIVE. The program asks
    # `claude agents --json`; the sandbox's `claude` stub fails, which reads as
    # "the host cannot be asked". live_sessions() makes the stub answer that one
    # question with a list, and fail every other one as before (so `setup`'s
    # `claude mcp add` still finds no Claude Code).
    #
    # THE SHAPE, AS SEEN on 2026-12-24 (key names and types only, no values
    # kept): a JSON list whose every row has `pid` (int), `cwd`, `kind`
    # (`interactive`), `sessionId`, `name`, `startedAt` (int ms) and `status`.
    # None of the 17 rows seen lacked a pid. A row with `"pid": null` stands for
    # a host listing with no process behind it; that shape is the documented
    # case (`NO PID`, `CANNOT TELL`), NOT an observed one.
    #
    # Only liveness is faked. Which name a session holds is never written here:
    # the session records it through the program's own commands.
    def live_sessions(self, rows):
        """Make the host list `rows` (from live_row) as running; None puts
        back the stub that cannot be asked."""
        stubs = os.path.join(self.sandbox, "stubs")
        if rows is None:
            body = "#!/bin/sh\nexit 1\n"
        else:
            listing = os.path.join(stubs, "agents.json")
            with open(listing + ".new", "w") as f:
                json.dump(list(rows), f)
            os.replace(listing + ".new", listing)
            body = ('#!/bin/sh\nif [ "$1" = agents ] && [ "$2" = --json ]; '
                    'then\n  exec /bin/cat \'%s\'\nfi\nexit 1\n' % listing)
        stub = os.path.join(stubs, "claude")
        with open(stub + ".new", "w") as f:
            f.write(body)
        os.chmod(stub + ".new", 0o755)
        os.replace(stub + ".new", stub)

    def live_row(self, session, agent="acme", pid=None, no_process=False):
        """One live session as the host lists it: running in `agent`'s project.
        Its pid is this test process's (a process that is really running),
        unless given; `no_process` lists it with no pid at all."""
        return {"pid": None if no_process else (pid or os.getpid()),
                "cwd": self.project(agent), "kind": "interactive",
                "sessionId": session, "name": agent,
                "startedAt": int(time.time() * 1000), "status": "idle"}

    def assert_host_is_the_stub(self, env=None):
        """The `claude` the program finds is the sandbox's stub, never a real
        install, so the host it asks is the one this case wrote."""
        path = (env or self.env())["PATH"]
        self.assertEqual(shutil.which("claude", path=path),
                         os.path.join(self.sandbox, "stubs", "claude"),
                         "a real `claude` is reachable from the program's PATH")

    # THE REPLACED TOOLS, as the cases see them.
    @property
    def tools_log(self):
        return os.path.join(self.sandbox, TOOLS_LOG)

    @property
    def keychain_file(self):
        return os.path.join(self.sandbox, "keychain.json")

    def install_security(self, seed=None):
        """Put the sandbox's `security` first on PATH, its Keychain holding
        `seed` ({item: text}) and nothing else."""
        items = {item: {"account": "sandbox", "hex": text.encode().hex()}
                 for item, text in (seed or {}).items()}
        with open(self.keychain_file, "w") as f:
            json.dump(items, f)
        _write_stub(os.path.join(self.sandbox, "stubs", "security"), _SECURITY,
                    LOG=self.tools_log, STORE=self.keychain_file)

    def keychain(self):
        """The sandbox Keychain: {item: bytes}."""
        with open(self.keychain_file) as f:
            return {k: bytes.fromhex(v["hex"]) for k, v in json.load(f).items()}

    def tool_calls(self, tool=None):
        """Each call a replaced tool saw, oldest first: {tool, argv, ...}."""
        try:
            with open(self.tools_log) as f:
                calls = [json.loads(line) for line in f if line.strip()]
        except FileNotFoundError:
            calls = []
        return [c for c in calls if tool is None or c["tool"] == tool]

    def machine_key(self, *flags, cli=None):
        """`secret key`, run FIRST in every secret case: it must reach the
        sandbox's `security`, or the case stops here and runs nothing more
        (see THE LIMIT above). Returns the public key it printed."""
        before = len(self.tool_calls("security"))
        said = (cli or self.cli)("secret", "key", *flags, agent=None)
        if len(self.tool_calls("security")) == before:
            self.fail("`secret key` never ran the sandbox's `security`: this "
                      "program reaches a Keychain some other way, so no "
                      "secret case may run against it.\n%r" % (said,))
        self.assertEqual(said.code, 0, said)
        found = re.findall(r"\bage1[02-9ac-hj-np-z]{58}\b", said.out)
        self.assertTrue(found, said)
        return found[0]

    def recording_claude(self, listing=None):
        """Make `claude` record each call, succeed at `claude mcp ...` (so
        setup can register), and answer `agents --json` with `listing`."""
        path = os.path.join(self.sandbox, "stubs", "agents.json")
        if listing is not None:
            with open(path, "w") as f:
                json.dump(list(listing), f)
        _write_stub(os.path.join(self.sandbox, "stubs", "claude"),
                    _CLAUDE_RECORDING, LOG=self.tools_log, LISTING=path)

    def checkout_file(self, name):
        """A documented file beside the program: install.sh, or
        game_loop.offer.json. A program without it fails here, by name."""
        path = os.path.join(checkout(self.program), name)
        if not os.path.isfile(path):
            self.fail("the documented file %s is not beside the program "
                      "(looked in %s)" % (name, checkout(self.program)))
        return path

    def run_program(self, argv, agent="acme", stdin=None, env=None, timeout=30):
        """Any program under test that is not the executable itself (the
        documented install.sh, a second copy's executable), in the sandbox
        env, from `agent`'s project."""
        done = subprocess.run(
            list(argv), input=stdin, capture_output=True, text=True,
            env=self.env(env, agent), cwd=self.project(agent), timeout=timeout,
            stdin=None if stdin is not None else subprocess.DEVNULL)
        return Result(list(argv), done.returncode, done.stdout, done.stderr)

    def toy_identity(self):
        """(identity, public) from the sandbox's toy age-keygen: a key of no
        machine in the case, for a message locked to somebody else."""
        made = self.run_program([os.path.join(self.sandbox, "stubs", "age-keygen")])
        identity = [ln for ln in made.out.splitlines()
                    if ln.startswith("AGE-SECRET-KEY-")][0]
        public = re.search(r"age1\w{58}", made.out).group(0)
        return identity, public

    def toy_lock(self, text, public):
        """`text` locked to `public` with the toy age, as armor."""
        done = self.run_program([os.path.join(self.sandbox, "stubs", "age"), "--armor",
                         "-r", public], stdin=text)
        self.assertEqual(done.code, 0, done)
        return done.out

    def git(self, *args, cwd, check=True):
        """The system git with the sandbox's own identity and config, never
        the machine's; through the guard, so no remote is reached."""
        env = self.env(GIT_IDENTITY)
        done = subprocess.run([os.path.join(self.sandbox, "stubs", "git")]
                              + list(args), cwd=cwd, env=env,
                              capture_output=True, text=True, timeout=20)
        if check:
            self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def clone_program(self):
        """(origin, clone, executable): a throwaway git clone of a copy of
        the program, whose origin is a local directory in the sandbox. The
        executable's place in the clone is the one copy_program gave it,
        never spelled here. Nothing outside the sandbox is fetched or moved."""
        made = copy_program(os.path.join(self.sandbox, "origin"))
        origin = checkout(made)
        where = os.path.relpath(made, origin)
        self.git("init", "-q", "-b", "main", cwd=origin)
        self.git("add", "-A", cwd=origin)
        self.git("commit", "-qm", "acme: the first commit", cwd=origin)
        clone = os.path.join(self.sandbox, "clone")
        self.git("clone", "-q", origin, clone, cwd=self.sandbox)
        made = os.path.join(clone, where)
        _roots[made] = clone
        return origin, clone, made

    def joined_file(self, agent="acme"):
        """The documented on-disk record of joined rooms, parsed."""
        base = os.path.join(self.project(agent), ".llm_chat")
        if self.session:
            base = os.path.join(base, "sessions", self.session)
        path = os.path.join(base, "joined.json")
        if not os.path.exists(path):
            return None
        with open(path) as f:
            return parsed(f.read())


def describe():
    """One line naming what this run judges, for a red run's reader."""
    where = os.environ.get(SERVER_SETTING) or "a fake zonai on a free port"
    return "conformance: judging %s (run from a copy) against %s" % (exe(), where)


if __name__ == "__main__":
    print(describe())
    sys.exit(0)
