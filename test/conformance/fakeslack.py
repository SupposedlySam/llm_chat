"""A fake Slack Web API, for judging the Slack bridge from outside.

A real HTTP server on a free loopback port. The bridge reaches it through
`slack.api_base` in `.llm_chat/slack.json`. No processes; stdlib only.

COPIED FROM SLACK'S PUBLIC WEB API REFERENCE, and from what the bridge sends:

  POST chat.postMessage        JSON body {channel, text, thread_ts?, metadata?},
                               `Authorization: Bearer <token>`. Answers
                               {"ok": true, "ts", "message"}, ts strictly rising.
  GET  conversations.history   ?channel&oldest&limit&include_all_metadata.
                               Newest first, thread replies left out, a parent
                               carrying reply_count and latest_reply. Metadata
                               only when include_all_metadata is true.
  GET  conversations.replies   ?channel&ts&limit: the parent, then its replies.
  errors                       {"ok": false, "error": "<code>"} with HTTP 200,
                               except a rate limit: HTTP 429 with Retry-After.
  an edit                      carries `edited: {ts}`.

ONLY ASSUMED, never checked against real Slack: the ts spacing; `oldest` is
exclusive; one page of 50 is all there is; what happens to a refused stamp
(`metadata("refuse")` answers invalid_metadata_format, `metadata("strip")`
stores the post without it).

A token other than the one the fake was made with is `invalid_auth`, so a case
can prove which token the bridge sent.
"""
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "xoxb-conformance-acme"
CHANNEL = "C0CONFORM"
BOT_ID = "B0BRIDGE"


class Call:
    """One request as the fake saw it."""

    def __init__(self, method, params, body, at):
        self.method, self.params, self.body, self.at = method, params, body, at
        self.answer = None        # what the fake answered, or "lost"/"held"

    def __repr__(self):
        return "Call(%s %s -> %s)" % (self.method, self.body or self.params,
                                      self.answer)


class FakeSlack:
    def __init__(self, token=TOKEN, channel=CHANNEL):
        self.token, self.channel = token, channel
        self.lock = threading.Lock()
        self.messages = []        # every message, parents and replies
        self.calls = []
        self.faults = {}          # method -> [fault dict]
        self.metadata_mode = "accept"
        self.held = []            # Events blocking answers; released at stop
        self._last_ts = 0.0

    # ── lifecycle ────────────────────────────────────────────────────────────
    def start(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(self))
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.api = "http://127.0.0.1:%d/api" % self.port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def stop(self):
        for event in self.held:
            event.set()
        self.httpd.shutdown()
        self.httpd.server_close()

    # ── controls ─────────────────────────────────────────────────────────────
    def refuse(self, method, error, times=1, when=None):
        """Answer `ok: false` with `error`; with `when`, only calls whose
        query parameters it accepts (others pass by, leaving it queued)."""
        self._fault(method, {"kind": "refuse", "error": error, "times": times,
                             "when": when})

    def throttle(self, method, retry_after, times=1):
        """HTTP 429 with `Retry-After: <retry_after>`."""
        self._fault(method, {"kind": "throttle", "retry_after": retry_after,
                             "times": times})

    def fail(self, method, status=500, times=1):
        self._fault(method, {"kind": "fail", "status": status, "times": times})

    def lose_answer(self, method, times=1):
        """Store the post, then drop the connection without answering."""
        self._fault(method, {"kind": "lose", "times": times})

    def hold_answer(self, method, times=1):
        """Store the post, then block the answer until stop(). The returned
        Event is set when a call has been stored and is being held."""
        reached = threading.Event()
        self._fault(method, {"kind": "hold", "times": times,
                             "reached": reached})
        return reached

    def metadata(self, mode):
        """'accept' (store it), 'refuse' (invalid_metadata_format) or
        'strip' (store the post without it)."""
        self.metadata_mode = mode

    def person_says(self, text, thread_ts=None, user="U0BOB"):
        """A human message appears; its ts."""
        with self.lock:
            message = {"type": "message", "user": user, "text": text,
                       "ts": self._ts()}
            if thread_ts:
                message["thread_ts"] = thread_ts
            self.messages.append(message)
            return message["ts"]

    def edit(self, ts, text):
        with self.lock:
            for message in self.messages:
                if message["ts"] == ts:
                    message["text"] = text
                    message["edited"] = {"user": message.get("user"),
                                         "ts": self._ts()}

    def edit_ts(self, ts):
        """The ts of the last edit of message `ts`, or None."""
        with self.lock:
            for message in self.messages:
                if message["ts"] == ts:
                    return (message.get("edited") or {}).get("ts")
        return None

    # ── what was seen ────────────────────────────────────────────────────────
    def posts(self, method="chat.postMessage"):
        """Calls of `method`, in the order they came."""
        with self.lock:
            return [c for c in self.calls if c.method == method]

    def bot_posts(self):
        """Messages the bot stored, in order."""
        with self.lock:
            return [m for m in self.messages if m.get("bot_id")]

    def texts(self):
        return [m["text"] for m in self.bot_posts()]

    # ── inside ───────────────────────────────────────────────────────────────
    def _fault(self, method, fault):
        with self.lock:
            self.faults.setdefault(method, []).append(fault)

    def _take(self, method, kinds=None, params=None):
        """The next fault for `method`, used up; None when there is none, it
        is not one of `kinds`, or its `when` does not accept `params`."""
        with self.lock:
            queue = self.faults.get(method) or []
            if not queue or (kinds and queue[0]["kind"] not in kinds):
                return None
            when = queue[0].get("when")
            if when and not when(params or {}):
                return None
            fault = queue[0]
            fault["times"] -= 1
            if fault["times"] <= 0:
                queue.pop(0)
            return fault

    def _ts(self):
        now = max(time.time(), self._last_ts + 0.000001)
        self._last_ts = now
        return "%.6f" % now

    def handle(self, method, params, body, auth):
        """(status, headers, payload), or ("lost"|"hold", fault, None)."""
        call = Call(method, params, body, time.time())
        with self.lock:
            self.calls.append(call)
        if auth != "Bearer " + self.token:
            call.answer = {"ok": False, "error": "invalid_auth"}
            return 200, {}, call.answer
        # A lost or held answer is used up only by a call that succeeds:
        # it stands for Slack taking the post and the answer going missing.
        fault = self._take(method, ("refuse", "throttle", "fail"), params)
        if fault and fault["kind"] == "refuse":
            call.answer = {"ok": False, "error": fault["error"]}
            return 200, {}, call.answer
        if fault and fault["kind"] == "throttle":
            call.answer = "429"
            return 429, {"Retry-After": str(fault["retry_after"])}, \
                {"ok": False, "error": "ratelimited"}
        if fault and fault["kind"] == "fail":
            call.answer = "http_%d" % fault["status"]
            return fault["status"], {}, {"ok": False, "error": "fatal_error"}
        if method == "chat.postMessage":
            payload = self._post(body or {})
        elif method == "conversations.history":
            payload = self._history(params)
        elif method == "conversations.replies":
            payload = self._replies(params)
        else:
            payload = {"ok": False, "error": "unknown_method"}
        call.answer = payload
        if payload.get("ok"):
            fault = self._take(method, ("lose", "hold"))
            if fault:
                call.answer = "lost" if fault["kind"] == "lose" else "hold"
                return call.answer, fault, None
        return 200, {}, payload

    def _post(self, body):
        if body.get("channel") != self.channel:
            return {"ok": False, "error": "channel_not_found"}
        if not body.get("text"):
            return {"ok": False, "error": "no_text"}
        metadata = body.get("metadata")
        if metadata and self.metadata_mode == "refuse":
            return {"ok": False, "error": "invalid_metadata_format"}
        with self.lock:
            thread = body.get("thread_ts")
            if thread and not any(m["ts"] == thread and not m.get("thread_ts")
                                  or m["ts"] == thread == m.get("thread_ts")
                                  for m in self.messages):
                return {"ok": False, "error": "thread_not_found"}
            message = {"type": "message", "subtype": "bot_message",
                       "bot_id": BOT_ID, "text": body["text"],
                       "ts": self._ts()}
            if thread:
                message["thread_ts"] = thread
            if metadata and self.metadata_mode == "accept":
                message["metadata"] = metadata
            self.messages.append(message)
            return {"ok": True, "channel": self.channel, "ts": message["ts"],
                    "message": dict(message)}

    def _view(self, message, with_metadata):
        shown = {k: v for k, v in message.items() if k != "metadata"}
        if with_metadata and "metadata" in message:
            shown["metadata"] = message["metadata"]
        replies = [m for m in self.messages
                   if m.get("thread_ts") == message["ts"]
                   and m["ts"] != message["ts"]]
        if replies and not message.get("thread_ts"):
            shown.update(thread_ts=message["ts"], reply_count=len(replies),
                         latest_reply=replies[-1]["ts"])
        return shown

    def _history(self, params):
        if params.get("channel") != self.channel:
            return {"ok": False, "error": "channel_not_found"}
        oldest = float(params.get("oldest") or 0)
        limit = int(params.get("limit") or 100)
        meta = params.get("include_all_metadata") == "true"
        with self.lock:
            tops = [m for m in self.messages
                    if not m.get("thread_ts") or m["thread_ts"] == m["ts"]]
            found = [self._view(m, meta) for m in tops
                     if float(m["ts"]) > oldest]
        found.reverse()
        return {"ok": True, "messages": found[:limit], "has_more": False}

    def _replies(self, params):
        if params.get("channel") != self.channel:
            return {"ok": False, "error": "channel_not_found"}
        ts = params.get("ts")
        meta = params.get("include_all_metadata") == "true"
        with self.lock:
            parent = [m for m in self.messages if m["ts"] == ts]
            if not parent:
                return {"ok": False, "error": "thread_not_found"}
            thread = parent + [m for m in self.messages
                               if m.get("thread_ts") == ts and m["ts"] != ts]
            found = [self._view(m, meta) for m in thread]
        return {"ok": True, "messages": found[:int(params.get("limit") or 100)],
                "has_more": False}


def _handler_for(fake):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _serve(self, verb):
            url = urllib.parse.urlsplit(self.path)
            method = url.path.rsplit("/", 1)[-1]
            params = {k: v[-1] for k, v in
                      urllib.parse.parse_qs(url.query).items()}
            body = None
            if verb == "POST":
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    body = {}
            status, headers, payload = fake.handle(
                method, params, body, self.headers.get("Authorization"))
            if status == "lost":
                self.close_connection = True
                return
            if status == "hold":
                event = threading.Event()
                fake.held.append(event)
                headers["reached"].set()
                event.wait()
                self.close_connection = True
                return
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._serve("GET")

        def do_POST(self):
            self._serve("POST")

    return Handler
