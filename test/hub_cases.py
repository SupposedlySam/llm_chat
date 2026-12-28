"""The hub's HTTP contract, as ONE table that every hub implementation runs.

Each case is a list of requests and what each must answer: status, and the
JSON body exactly (with a few matchers for what a clock decides). The table
knows nothing about which hub it is talking to. test_hub_parity.py has one
driver per implementation, the Python hub (hub/llm_chat_hub.py) and the
Cloudflare Worker (hub/worker/), and runs every case against each.

Both drivers authenticate the same way production does: a Cloudflare Access
JWT, signed with the test key in access_tokens.py and verified by the hub
against a JWKS the driver serves in place of the team's. So the auth cases
here run the real verifier on both sides, not a header shortcut.

A case that only one implementation can have (the Python hub's dev-insecure
mode, its loopback-only bind, its exact clock) stays in that implementation's
own tests. Anything a bridge could observe over HTTP belongs here.
"""
import json
import time

import access_tokens as tokens

# The credential each machine's service token maps to, on both hubs.
NAMESPACES = {"jonah.access": "jonah", "bob.access": "bob"}

# Valid by the format alone: `age1` and 58 bech32 characters. Not real keys.
KEY_A = "age1" + "q" * 58
KEY_B = "age1" + "p" * 58

ABSENT = object()


def _tampered(now):
    """Jonah's valid token with the body edited to claim Bob's client id, a
    MAPPED one, so only the signature check can refuse it."""
    parts = tokens.token(tokens.claims(now, common_name="jonah.access")).split(".")
    parts[1] = tokens.b64(json.dumps(tokens.claims(
        now, common_name="bob.access")).encode())
    return ".".join(parts)


def _person(now):
    """What Access forwards for a PERSON who signed in through the team's
    identity provider: an `email`, and no `common_name` at all."""
    claims = tokens.claims(now, email="bob@acme.example")
    del claims["common_name"]
    return tokens.token(claims)


# Credential name -> the Cf-Access-Jwt-Assertion to send (None: send none).
CREDENTIALS = {
    None: lambda now: None,
    "person": _person,
    "jonah": lambda now: tokens.token(tokens.claims(now, common_name="jonah.access")),
    "bob": lambda now: tokens.token(tokens.claims(now, common_name="bob.access")),
    "unmapped": lambda now: tokens.token(tokens.claims(now, common_name="new.access")),
    "tampered": _tampered,
    "other app": lambda now: tokens.token(tokens.claims(now, aud=["AUD2"])),
    "other app, as a string": lambda now: tokens.token(tokens.claims(now, aud="AUD2")),
    "other team": lambda now: tokens.token(tokens.claims(now, iss="https://evil.example")),
    "expired": lambda now: tokens.token(tokens.claims(now, exp=now - 1)),
    "no expiry": lambda now: tokens.token(
        {k: v for k, v in tokens.claims(now).items() if k != "exp"}),
    "alg none": lambda now: tokens.token(tokens.claims(now), alg="none"),
    "unknown key": lambda now: tokens.token(tokens.claims(now), kid="k2"),
    "junk": lambda now: "not.a.jwt",
    "two parts": lambda now: "only.two",
}


def assertion(credential):
    return CREDENTIALS[credential](time.time())


# ── matchers, for what a clock decides ───────────────────────────────────────
class AnyInt:
    def check(self, actual, saved):
        return isinstance(actual, int) and not isinstance(actual, bool)

    def __repr__(self):
        return "<any int>"


class Contains:
    """A string holding every one of `texts`."""

    def __init__(self, *texts):
        self.texts = texts

    def check(self, actual, saved):
        return isinstance(actual, str) and all(t in actual for t in self.texts)

    def __repr__(self):
        return "<contains %s>" % ", ".join(map(repr, self.texts))


class Lacks:
    """A string holding none of `texts`."""

    def __init__(self, *texts):
        self.texts = texts

    def check(self, actual, saved):
        return isinstance(actual, str) and not any(t in actual for t in self.texts)

    def __repr__(self):
        return "<lacks %s>" % ", ".join(map(repr, self.texts))


class Page:
    """An HTML answer (the driver hands one back as a Page, a JSON one as
    the value it decodes to) that every matcher in `checks` accepts."""

    def __init__(self, *checks):
        self.checks = checks

    def check(self, actual, saved):
        return isinstance(actual, Html) and all(
            c.check(str(actual), saved) for c in self.checks)

    def __repr__(self):
        return "<html page: %s>" % ", ".join(map(repr, self.checks))


class Html(str):
    """A response body served as text/html, as the drivers return it."""


class Save:
    """Any int, remembered under `name` for a later Same(name)."""

    def __init__(self, name):
        self.name = name

    def check(self, actual, saved):
        saved[self.name] = actual
        return AnyInt().check(actual, saved)

    def __repr__(self):
        return "<save %s>" % self.name


class Same:
    def __init__(self, name):
        self.name = name

    def check(self, actual, saved):
        return self.name in saved and actual == saved[self.name]

    def __repr__(self):
        return "<same as %s>" % self.name


class AnyStr:
    def check(self, actual, saved):
        return isinstance(actual, str) and bool(actual)

    def __repr__(self):
        return "<any non-empty str>"


ANY_INT = AnyInt()
ANY_STR = AnyStr()


def mismatch(expected, actual, saved, where="body"):
    """None when `actual` matches, else where and how it does not."""
    if hasattr(expected, "check"):
        return None if expected.check(actual, saved) else \
            "%s: %r does not match %r" % (where, actual, expected)
    if isinstance(expected, dict):
        if not isinstance(actual, dict) or set(actual) != set(expected):
            return "%s: keys %r, expected %r" % (
                where, sorted(actual) if isinstance(actual, dict) else actual,
                sorted(expected))
        for key in expected:
            found = mismatch(expected[key], actual[key], saved,
                             "%s.%s" % (where, key))
            if found:
                return found
        return None
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return "%s: %r, expected %r" % (where, actual, expected)
        for i, (e, a) in enumerate(zip(expected, actual)):
            found = mismatch(e, a, saved, "%s[%d]" % (where, i))
            if found:
                return found
        return None
    if type(expected) is not type(actual) or expected != actual:
        return "%s: %r, expected %r" % (where, actual, expected)
    return None


# ── the table ────────────────────────────────────────────────────────────────
class Step:
    """One request. `body` is JSON to send; `raw` is bytes sent as they are.
    `expect` is the whole JSON answer, or None to check the status alone.
    `accept` is the Accept header (None: send none)."""

    def __init__(self, method, path, status, expect=None, body=ABSENT,
                 raw=None, as_="jonah", accept=None):
        self.method, self.path, self.status = method, path, status
        self.expect, self.body, self.raw, self.credential = \
            expect, body, raw, as_
        self.accept = accept

    def payload(self):
        if self.raw is not None:
            return self.raw
        if self.body is ABSENT:
            return None
        # UTF-8, as bin/llm-chat-bridge sends it.
        return json.dumps(self.body, ensure_ascii=False).encode()


class Case:
    """`contact` is the hub's HUB_CONTACT, unset when None."""

    def __init__(self, name, steps, rooms=None, contact=None):
        self.name, self.steps, self.rooms = name, steps, rooms
        self.contact = contact


def msg(origin_seq, text="hi", sender="jonah.acme", **over):
    body = {"from": sender, "text": text, "origin_seq": origin_seq}
    body.update(over)
    return body


def stored(seq, origin_seq, text="hi", sender="jonah.acme", origin="jonah",
           audience=None, kind="say", extra=None):
    return {"seq": seq, "origin": origin, "origin_seq": origin_seq,
            "from": sender, "text": text, "audience": audience, "kind": kind,
            "extra": extra or {}, "created_at": ANY_INT}


R = "/v1/rooms/r/messages"

# What a browser sends, so the welcome page is tested against the real thing.
BROWSER = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
# Markup on purpose: the page must show it as text, never as tags.
CONTACT = "bob <bob@acme.example> or #hub-help"
CONTACT_SHOWN = "bob &lt;bob@acme.example&gt; or #hub-help"
SETUP_LINK = "hub/README.md#3-join-a-machine"
NO_CONTACT = "No contact is configured on this hub"
# Every route a bridge uses, each with a body it would accept.
API = (("GET", "/v1/whoami", ABSENT),
       ("GET", R, ABSENT),
       ("POST", R, msg(1, sender="bob.acme")),
       ("GET", "/v1/presence", ABSENT),
       ("PUT", "/v1/presence", {"live": []}),
       ("GET", "/v1/keys", ABSENT),
       ("PUT", "/v1/keys", {"age": KEY_A}))

CASES = [
    # ── who you are ──────────────────────────────────────────────────────────
    Case("each credential maps to its own namespace", [
        Step("GET", "/v1/whoami", 200, {"namespace": "jonah"}),
        Step("GET", "/v1/whoami", 200, {"namespace": "bob"}, as_="bob"),
    ]),
    Case("no token is refused on every route", [
        Step(method, path, 401, {"error": Contains("no Access token")},
             as_=None, body=body)
        for method, path, body in (
            ("GET", "/v1/whoami", ABSENT),
            ("GET", R, ABSENT),
            ("POST", R, msg(1)),
            ("GET", "/v1/presence", ABSENT),
            ("PUT", "/v1/presence", {"live": ["jonah.acme"]}),
            ("GET", "/v1/keys", ABSENT),
            ("PUT", "/v1/keys", {"age": KEY_A}),
            ("GET", "/v1/nowhere", ABSENT))
    ]),
    Case("a body swapped onto a real signature is refused", [
        Step("GET", "/v1/whoami", 401, {"error": Contains("signature")},
             as_="tampered"),
    ]),
    Case("every way for a token to be wrong is a 401", [
        Step("GET", "/v1/whoami", 401, {"error": ANY_STR}, as_=credential)
        for credential in ("other app", "other app, as a string",
                           "other team", "expired", "no expiry", "alg none",
                           "unknown key", "junk", "two parts")
    ]),
    Case("a valid token with no namespace is a 403 naming its client id", [
        Step("GET", "/v1/whoami", 403, {"error": Contains("new.access")},
             as_="unmapped"),
    ]),

    # ── a person, in a browser ───────────────────────────────────────────────
    Case("a signed-in person asking for HTML at / gets the welcome page", [
        Step("GET", "/", 200, Page(
            Contains("llm_chat hub", "llm-chat-bridge --check", SETUP_LINK,
                     CONTACT_SHOWN),
            Lacks(CONTACT, NO_CONTACT)), as_="person", accept=BROWSER),
        # A machine's token verifies too, and the page names no namespace.
        Step("GET", "/", 200, Page(Contains(CONTACT_SHOWN)), accept="text/html"),
    ], contact=CONTACT),
    Case("with no HUB_CONTACT the page still renders and says so", [
        Step("GET", "/", 200, Page(Contains("llm_chat hub", SETUP_LINK,
                                            NO_CONTACT)),
             as_="person", accept=BROWSER),
    ]),
    Case("a person's token reaches no API route, even asking for HTML", [
        Step(method, path, 403, {"error": Contains("has no namespace")},
             as_="person", body=body, accept=accept)
        for method, path, body in API for accept in (None, BROWSER)
    ], contact=CONTACT),
    Case("the page is only for a GET of / that asks for HTML", [
        Step("GET", "/", 403, {"error": Contains("has no namespace")},
             as_="person"),
        Step("GET", "/", 403, as_="person", accept="application/json"),
        Step("POST", "/", 403, body={}, as_="person", accept=BROWSER),
        Step("GET", "/index.html", 403, as_="person", accept=BROWSER),
        Step("GET", "/", 404, {"error": "no such endpoint"}),
    ], contact=CONTACT),
    Case("without a token that verifies, / is refused as before", [
        Step("GET", "/", 401, {"error": Contains("no Access token")},
             as_=None, accept=BROWSER),
    ] + [
        Step("GET", "/", 401, {"error": ANY_STR}, as_=credential,
             accept=BROWSER)
        for credential in ("tampered", "other app", "other team", "expired",
                           "no expiry", "alg none", "unknown key", "junk")
    ], contact=CONTACT),

    # ── who may say what ─────────────────────────────────────────────────────
    Case("a machine may speak ONLY for its own namespace", [
        Step("POST", R, 403, {"error": Contains("may only speak for jonah")},
             body=msg(1, sender="bob.owner")),
        Step("PUT", "/v1/presence", 403, body={"live": ["bob.owner"]}),
        Step("GET", R + "?since=0", 200, {"messages": []}),
    ]),

    # ── the log ──────────────────────────────────────────────────────────────
    Case("a message round-trips with every field", [
        Step("POST", R, 201, {"seq": 1, "new": True},
             body=msg(5, text="ünïcode ✓", audience="bob.owner", kind="join",
                      extra={"reply_to": 3})),
        Step("GET", R + "?since=0", 200, {"messages": [
            stored(1, 5, text="ünïcode ✓", audience="bob.owner", kind="join",
                   extra={"reply_to": 3})]}),
    ]),
    Case("a RETRY is not a second message", [
        Step("POST", R, 201, {"seq": 1, "new": True}, body=msg(7)),
        Step("POST", R, 200, {"seq": 1, "new": False}, body=msg(7)),
        Step("GET", R + "?since=0", 200, {"messages": [stored(1, 7)]}),
    ]),
    Case("the same origin_seq from ANOTHER machine is its own message", [
        Step("POST", R, 201, {"seq": 1, "new": True}, body=msg(7)),
        Step("POST", R, 201, {"seq": 2, "new": True}, as_="bob",
             body=msg(7, sender="bob.owner")),
    ]),
    Case("seq is per room, gap-free, and since means strictly after", [
        *[Step("POST", R, 201, {"seq": i + 1, "new": True},
               body=msg(i, text=str(i))) for i in range(3)],
        Step("POST", "/v1/rooms/s/messages", 201, {"seq": 1, "new": True},
             body=msg(0)),
        Step("GET", R + "?since=0", 200, {"messages": [
            stored(i + 1, i, text=str(i)) for i in range(3)]}),
        Step("GET", R + "?since=2", 200, {"messages": [stored(3, 2, text="2")]}),
        Step("GET", R + "?since=3", 200, {"messages": []}),
        Step("GET", R, 200, {"messages": [
            stored(i + 1, i, text=str(i)) for i in range(3)]}),
    ]),
    Case("a ROOM LIST limits what exists", [
        Step("GET", "/v1/rooms/other/messages", 404,
             {"error": Contains("no bridged room called other")}),
        Step("POST", "/v1/rooms/other/messages", 404, body=msg(1)),
        Step("GET", "/v1/rooms/acme-desk/messages", 200, {"messages": []}),
    ], rooms="acme-desk,ops"),
    Case("a bad room name is a 400", [
        Step("GET", "/v1/rooms/%s/messages" % name, 400,
             {"error": "bad room name"})
        for name in ("-leading-dash", "a%2Fb", "sp%20ace", "x" * 65)
    ]),
    Case("a message that breaks a rule is a 400 and is not stored", [
        *[Step("POST", R, 400, {"error": Contains(reason)}, body=body)
          for reason, body in (
              ("JSON object", ["a", "list"]),
              ("JSON object", "a string"),
              ("bad name", {"text": "hi", "origin_seq": 1}),
              ("bad name", msg(1, sender="jonah acme")),
              ("text must be", msg(1, text="")),
              ("text must be", msg(1, text=7)),
              ("text must be", msg(1, text="x" * 20001)),
              ("kind must be", msg(1, kind="shout")),
              ("kind must be", msg(1, kind=None)),
              ("audience must be", msg(1, audience=["bob.owner"])),
              ("origin_seq is required", {"from": "jonah.a", "text": "hi"}),
              ("origin_seq is required", msg("seven")),
              ("extra must be", msg(1, extra=["x"])),
              ("extra must be", msg(1, extra="x")))],
        Step("GET", R + "?since=0", 200, {"messages": []}),
    ]),
    Case("text is counted in characters, and 20000 of them is allowed", [
        Step("POST", R, 201, {"seq": 1, "new": True},
             body=msg(1, text="✓" * 20000)),
    ]),
    Case("escaping a legal text does not make it too large", [
        # json.dumps escapes by default: 12 bytes for one emoji.
        Step("POST", R, 201, {"seq": 1, "new": True},
             raw=json.dumps(msg(1, text="😀" * 20000)).encode()),
    ]),
    Case("since must be a number", [
        Step("GET", R + "?since=x", 400, {"error": "since must be a number"}),
        Step("GET", R + "?since=1.5", 400),
        Step("GET", R + "?since=", 200, {"messages": []}),
    ]),
    Case("a body that is not JSON is a 400, before the credential is read", [
        Step("POST", R, 400, {"error": "body is not JSON"}, raw=b"{nope"),
        Step("POST", R, 400, {"error": "body is not JSON"}, raw=b"{nope",
             as_=None),
    ]),
    Case("a body too large is a 413, before the credential is read", [
        Step("POST", R, 413, {"error": "body too large"},
             raw=b'"' + b"x" * 320000 + b'"', as_=None),
        # Bigger than any socket buffer: the answer must survive a body the
        # hub does not want.
        Step("POST", R, 413, {"error": "body too large"},
             raw=b'"' + b"x" * 3000000 + b'"', as_=None),
    ]),
    Case("an unknown route or method on a route is a 404", [
        Step("GET", "/v1/nowhere", 404, {"error": "no such endpoint"}),
        Step("POST", "/v1/whoami", 404, body={}),
        Step("POST", "/v1/presence", 404, body={}),
        Step("POST", "/v1/keys", 404, body={}),
        Step("PUT", R, 404, body=msg(1)),
        Step("GET", "/v1/rooms/r", 404),
    ]),

    # ── presence ─────────────────────────────────────────────────────────────
    Case("presence REPLACES a machine's live names and keeps the others'", [
        Step("PUT", "/v1/presence", 200, {"ok": True},
             body={"live": ["jonah.acme", "jonah.ops"]}),
        Step("PUT", "/v1/presence", 200, {"ok": True}, as_="bob",
             body={"live": ["bob.owner"]}),
        Step("PUT", "/v1/presence", 200, {"ok": True},
             body={"live": ["jonah.ops"]}),
        Step("GET", "/v1/presence", 200, {"now": ANY_INT, "names": {
            "jonah.ops": {"origin": "jonah", "seen_at": ANY_INT},
            "bob.owner": {"origin": "bob", "seen_at": ANY_INT}}}),
        Step("PUT", "/v1/presence", 200, {"ok": True}, body={"live": []}),
        Step("GET", "/v1/presence", 200, {"now": ANY_INT, "names": {
            "bob.owner": {"origin": "bob", "seen_at": ANY_INT}}}),
    ]),
    Case("presence must be a list of at most 200 names", [
        Step("PUT", "/v1/presence", 400, {"error": "live must be a list of names"},
             body=body)
        for body in ({}, {"live": "jonah.acme"},
                     {"live": ["jonah.a%d" % i for i in range(201)]})
    ] + [
        Step("PUT", "/v1/presence", 200, {"ok": True},
             body={"live": ["jonah.a%d" % i for i in range(200)]}),
    ]),

    # ── keys ─────────────────────────────────────────────────────────────────
    Case("keys: PUT, then GET returns each namespace with when it was set", [
        Step("PUT", "/v1/keys", 200, {"namespace": "jonah", "changed": True},
             body={"age": KEY_A}),
        Step("PUT", "/v1/keys", 200, {"namespace": "bob", "changed": True},
             body={"age": KEY_B}, as_="bob"),
        Step("GET", "/v1/keys", 200, {"keys": {
            "jonah": {"age": KEY_A, "set_at": Save("jonah set")},
            "bob": {"age": KEY_B, "set_at": ANY_INT}}}),
        Step("PUT", "/v1/keys", 200, {"namespace": "jonah", "changed": False},
             body={"age": KEY_A}),
        Step("GET", "/v1/keys", 200, {"keys": {
            "jonah": {"age": KEY_A, "set_at": Same("jonah set")},
            "bob": {"age": KEY_B, "set_at": ANY_INT}}}, as_="bob"),
        Step("PUT", "/v1/keys", 200, {"namespace": "jonah", "changed": True},
             body={"age": KEY_B}),
    ]),
    Case("a key's namespace comes from the CREDENTIAL, never the body", [
        Step("PUT", "/v1/keys", 200, {"namespace": "jonah", "changed": True},
             body={"age": KEY_A, "namespace": "bob"}),
        Step("GET", "/v1/keys", 200, {"keys": {
            "jonah": {"age": KEY_A, "set_at": ANY_INT}}}),
    ]),
    Case("anything but an age public key is a 400 and is not stored", [
        *[Step("PUT", "/v1/keys", 400, {"error": Contains("age public key")},
               body=body)
          for body in ({}, {"age": 7}, {"age": ""}, {"age": KEY_A[:-1]},
                       {"age": KEY_A + "q"}, {"age": KEY_A.upper()},
                       {"age": "age1" + "b" * 58},
                       {"age": "AGE-SECRET-KEY-1" + "Q" * 58},
                       {"age": " " + KEY_A}, {"age": KEY_A + "\n"},
                       None, [KEY_A], KEY_A)],
        Step("GET", "/v1/keys", 200, {"keys": {}}),
    ]),
]
