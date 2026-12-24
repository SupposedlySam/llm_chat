"""A fake hub, for judging the hub bridge from outside. No processes.

It speaks the wire the README's hub (hub/llm_chat_hub.py, read, never imported)
documents, on a free loopback port:

  POST /v1/rooms/<room>/messages   append; 201 {seq, new: true}, or 200 with
                                   new: false for an (origin, origin_seq) the
                                   room already holds (idempotent)
  GET  /v1/rooms/<room>/messages?since=N   {"messages": [{seq, origin,
                                   origin_seq, from, text, audience, kind,
                                   extra, created_at}]}
  PUT  /v1/presence                {"live": [names]}
  GET  /v1/presence                {"now", "names": {name: {origin, seen_at}}}
  GET  /v1/whoami                  {"namespace"}
  PUT  /v1/keys                    {"age": "age1…"}: 200 {namespace, changed};
                                   anything but an age public key is a 400
  GET  /v1/keys                    {"keys": {namespace: {age, set_at}}}

It also stands in for Cloudflare Access: `CF-Access-Client-Id` maps to a
namespace, and a secret other than SECRET is a 403. A message whose `from` is
outside the caller's namespace is a 403, as the README says the hub refuses it.

WHAT THIS DOES NOT PROVE: the real hub's own promises (the fake keeps them, so a
case proves only that the bridge copes), Cloudflare Access itself, TLS, and two
clocks: both machines and the fake share this one.
"""
import json
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SECRET = "conformance-hub-secret"
KINDS = ("say", "join", "leave", "topic", "close")
AGE_KEY = re.compile(r"age1[02-9ac-hj-np-z]{58}")   # hub/README: "A key must be"


class FakeHub:
    def __init__(self, namespaces=None):
        # client id -> namespace, as HUB_NAMESPACES maps them
        self.namespaces = namespaces or {"acme.access": "acme",
                                         "bob.access": "bob"}
        self.lock = threading.Lock()
        self.rooms = {}           # room -> [message]
        self.presence = {}        # name -> {origin, seen_at}
        self.keys = {}
        self.calls = []           # (method, path, namespace, body, status)
        self.refusing = {}        # room -> (status, times)
        self.replaying = {}       # room -> True until a GET hands all again
        self.replays = {}         # room -> how many GETs did
        self.is_down = False

    def start(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(self))
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    # ── controls ─────────────────────────────────────────────────────────────
    def refuse(self, room, status=403, times=10 ** 6):
        """Refuse POSTs into `room` with `status`."""
        with self.lock:
            self.refusing[room] = [status, times]

    def accept(self, room):
        with self.lock:
            self.refusing.pop(room, None)

    def replay(self, room):
        """The next GET of `room` hands every message again, whatever its
        `since`: a delivery the bridge sees twice."""
        with self.lock:
            self.replaying[room] = True

    def replayed(self, room):
        with self.lock:
            return self.replays.get(room, 0)

    def present(self, name, origin, age=0):
        """`name` live on `origin`'s machine, seen `age` seconds ago."""
        with self.lock:
            self.presence[name] = {"origin": origin,
                                   "seen_at": int(time.time()) - age}

    def post(self, room, origin, sender, text, origin_seq, audience=None,
             kind="say", extra=None):
        """A message another machine put on the hub."""
        with self.lock:
            return self._append(room, origin, {
                "from": sender, "text": text, "audience": audience,
                "kind": kind, "extra": extra or {},
                "origin_seq": origin_seq})[0]

    # ── what was seen ────────────────────────────────────────────────────────
    def messages(self, room):
        with self.lock:
            return [dict(m) for m in self.rooms.get(room, [])]

    def posted(self, room=None, status=None):
        """POSTs of messages, as (namespace, body, status)."""
        with self.lock:
            return [(ns, body, st) for method, path, ns, body, st in self.calls
                    if method == "POST" and "/messages" in path
                    and (room is None or "/rooms/%s/" % room in path)
                    and (status is None or st == status)]

    def gets(self, room):
        """How many times a bridge has read `room` from the hub."""
        with self.lock:
            return len([1 for method, path, ns, body, st in self.calls
                        if method == "GET" and "/rooms/%s/" % room in path])

    # ── inside ───────────────────────────────────────────────────────────────
    def _append(self, room, origin, message):
        log = self.rooms.setdefault(room, [])
        for held in log:
            if held["origin"] == origin \
                    and held["origin_seq"] == message["origin_seq"]:
                return held["seq"], False
        seq = len(log) + 1
        log.append({"seq": seq, "origin": origin,
                    "origin_seq": message["origin_seq"],
                    "from": message["from"], "text": message["text"],
                    "audience": message.get("audience"),
                    "kind": message.get("kind") or "say",
                    "extra": message.get("extra") or {},
                    "created_at": int(time.time() * 1000)})
        return seq, True

    def handle(self, method, path, query, headers, body):
        status, payload, ns = self._handle(method, path, query, headers, body)
        with self.lock:
            self.calls.append((method, path, ns, body, status))
        return status, payload

    def _handle(self, method, path, query, headers, body):
        ns = self.namespaces.get(headers.get("CF-Access-Client-Id") or "")
        if ns is None or headers.get("CF-Access-Client-Secret") != SECRET:
            return 403, {"error": "no namespace for this credential"}, None
        parts = [p for p in path.split("/") if p]
        if parts == ["v1", "whoami"] and method == "GET":
            return 200, {"namespace": ns}, ns
        if parts == ["v1", "presence"]:
            with self.lock:
                if method == "GET":
                    return 200, {"now": int(time.time()),
                                 "names": dict(self.presence)}, ns
                names = (body or {}).get("live") or []
                if any(not n.startswith(ns + ".") for n in names):
                    return 403, {"error": "may only speak for %s.*" % ns}, ns
                for name in [n for n, row in self.presence.items()
                             if row["origin"] == ns]:
                    del self.presence[name]
                for name in names:
                    self.presence[name] = {"origin": ns,
                                           "seen_at": int(time.time())}
                return 200, {"ok": True}, ns
        if parts == ["v1", "keys"]:
            with self.lock:
                if method == "GET":
                    return 200, {"keys": {k: dict(v) for k, v
                                          in self.keys.items()}}, ns
                age = (body or {}).get("age")
                if not (isinstance(age, str) and AGE_KEY.fullmatch(age)):
                    return 400, {"error": "not an age public key"}, ns
                changed = (self.keys.get(ns) or {}).get("age") != age
                if changed:
                    self.keys[ns] = {"age": age, "set_at": int(time.time())}
                return 200, {"namespace": ns, "changed": changed}, ns
        if len(parts) == 4 and parts[:2] == ["v1", "rooms"] \
                and parts[3] == "messages":
            room = urllib.parse.unquote(parts[2])
            if method == "GET":
                since = int((query.get("since") or ["0"])[0])
                with self.lock:
                    if self.replaying.pop(room, False):
                        since = 0
                        self.replays[room] = self.replays.get(room, 0) + 1
                    found = [dict(m) for m in self.rooms.get(room, [])
                             if m["seq"] > since]
                return 200, {"messages": found}, ns
            if method == "POST":
                return self._post(room, ns, body or {}) + (ns,)
        return 404, {"error": "no such endpoint"}, ns

    def _post(self, room, ns, body):
        sender = body.get("from") or ""
        if not sender.startswith(ns + "."):
            return 403, {"error": "%s may only speak for %s.*, not %s"
                                  % (ns, ns, sender)}
        if not body.get("text") or body.get("kind", "say") not in KINDS:
            return 400, {"error": "bad message"}
        try:
            int(body.get("origin_seq"))
        except (TypeError, ValueError):
            return 400, {"error": "origin_seq is required"}
        with self.lock:
            refusing = self.refusing.get(room)
            if refusing and refusing[1] > 0:
                refusing[1] -= 1
                return refusing[0], {"error": "refused by the conformance hub"}
            seq, new = self._append(room, ns, body)
        return (201 if new else 200), {"seq": seq, "new": new}


def _handler_for(hub):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _serve(self, method):
            if hub.is_down:
                self.close_connection = True
                return
            url = urllib.parse.urlsplit(self.path)
            body = None
            if method in ("POST", "PUT"):
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    body = None
            status, payload = hub.handle(method, url.path,
                                         urllib.parse.parse_qs(url.query),
                                         self.headers, body)
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._serve("GET")

        def do_POST(self):
            self._serve("POST")

        def do_PUT(self):
            self._serve("PUT")

    return Handler
