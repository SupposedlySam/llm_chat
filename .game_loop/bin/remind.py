"""Reminders: a sentence put in front of the agent at the moment a pattern appears.

PURE. Nothing here reads the session, writes a file or prints; _gl_impl owns the I/O (the hook
verb, the store, the log), so every judgement below can be called twice by a test and give the same
answer. Same split as notify.py.

A REMINDER IS NOT A GATE. It adds context and never refuses, except that a rule marked
`block_stop` blocks ONE turn-end and then lets the next one through. On the hardening ladder it is
rung 5 (VISIBLE): it is shown at the moment it matters instead of being remembered, and it is weaker
than anything that fails.

WHY EVERY RULE CARRIES ITS OWN EXAMPLES. A regex written from one incident reads that incident and
little else, and it is wrong in BOTH directions without anyone noticing: it misses the paraphrase,
and it fires on the innocent use of the same word ("Signal the buyer that the deal is closing").
`fires_on` and `silent_on` are the two populations, kept in the rule, and a rule whose own examples
fail is refused at the door, at adoption, and by the suite. A pattern nobody can show working is a
guess.

OFFERS: HOW A TOOL BRINGS ITS OWN. A tool that knows how agents misuse it ships a manifest,
`game_loop.offer.json`, at its root. game_loop finds it where tools actually land in a project (a
lamp-vendored copy, an installed dot-directory, a checkout on PATH) or in the catalogue game_loop
itself ships for tools with no manifest of their own. Finding one ADOPTS nothing: `discover` says
what is on offer, and `adopt` copies the rules in, so what fires in a project is always something a
person or an agent there chose, and it is recorded in the project's own file.

DETECTION IS DECLARATIVE, NOT A COMMAND. An offer says how to tell its tool is present
(`{"on_path": "llm_chat"}`, `{"exists": ".lamp/llm_chat"}`), and nothing in an offer is ever
executed. Discovery runs at setup and at session start over every manifest it walks past, including
one in a directory nobody chose to trust, so a `detect` that was a shell command would run code from
every such file. Presence is all detection has to establish, and a PATH lookup and a file test
establish it without running anything. `{"env": NAME}` is the third probe: a variable set and
non-empty. It exists for a tool that is a HOST rather than something installed, an app that runs
the agent's session and says so in the session's environment (SRCode exports SRCODE_CLI), and
which is on no PATH, in no `.lamp/` and in no project directory.

A HOST'S RULES ARE TRUE ONLY INSIDE IT. A rule adopted into a project's reminders.json fires in
every session there, and "open it in your Preview pane" read in a session SRCode is not hosting
points at a pane that does not exist. `when` is a list of the same probes, judged on every hook
call, and a rule with one fires only where a probe is present. An offer may set `when` once for
all its rules.

ADVERTISED, NOT SEARCHED FOR. A host's manifest lives inside the host, so nothing the walk below
looks at reaches it. GAME_LOOP_OFFERS lists offer files (or directories holding one), separated
like PATH; a host that wants its rules found exports it into the sessions it runs. That is a
location the host chose to name, which is the same standard as a `.lamp/` copy someone put there,
and unlike guessing a location from an unrelated variable it needs no knowledge of any one host.
"""
import json
import os
import re

RULE_KEYS = {"name", "match", "near", "window", "unless", "say", "block_stop", "events",
             "fires_on", "silent_on", "from", "when"}
EVENTS = ("prompt", "pre", "post", "stop")
HOOK_EVENT = {"UserPromptSubmit": "prompt", "PreToolUse": "pre", "PostToolUse": "post",
              "Stop": "stop"}
# UNDERSCORES ARE IN because tools are named with them: llm_chat is `.lamp/llm_chat` and the
# `llm_chat` executable, the two places discovery looks. The first version took dashes only, which
# refused llm_chat's own offer and this repo's documented example (reported by llm_chat's owner,
# 2026-12-02). A tool cannot rename itself to satisfy a reader of its manifest.
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*(/[a-z0-9][a-z0-9_-]*)?$")
DEFAULT_WINDOW = 300
EXCERPT = 160
OFFER_FILE = "game_loop.offer.json"
OFFER_SCHEMA = 1
PROBES = ("on_path", "exists", "env")
OFFERS_ENV = "GAME_LOOP_OFFERS"


def _compile(pat, field, problems):
    if pat is None:
        return None
    if not isinstance(pat, str) or not pat:
        problems.append(f"{field}: must be a non-empty regex string")
        return None
    try:
        return re.compile(pat, re.I)
    except re.error as e:
        problems.append(f"{field}: not a regex ({e})")
        return None


def compile_rule(rule):
    """(compiled, problems). compiled is None whenever problems is non-empty.

    A rule with NO examples on either side is refused, not merely warned about: the examples are
    what makes it a measured rule instead of a hope (see the module note)."""
    problems = []
    if not isinstance(rule, dict):
        return None, ["a rule must be a JSON object"]
    unknown = sorted(set(rule) - RULE_KEYS)
    if unknown:
        problems.append("unknown key(s): " + ", ".join(unknown))
    name = rule.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name):
        problems.append("name: lower-case letters, digits, dashes and underscores, optionally <tool>/<name>")
    say = rule.get("say")
    if not isinstance(say, str) or not say.strip():
        problems.append("say: the sentence to show is required")
    window = rule.get("window", DEFAULT_WINDOW)
    if not isinstance(window, int) or isinstance(window, bool) or window < 0:
        problems.append("window: a whole number of characters")
    events = rule.get("events", ["prompt", "pre", "post"] + (["stop"] if rule.get("block_stop") else []))
    if not isinstance(events, list) or not events or any(e not in EVENTS for e in events):
        problems.append("events: a non-empty list drawn from " + ", ".join(EVENTS))
    elif rule.get("block_stop") and "stop" not in events:
        problems.append("block_stop: the rule must watch the stop event to block it")
    elif "stop" in events and not rule.get("block_stop"):
        # AT TURN-END THE MODEL IS SHOWN NOTHING BUT A BLOCK: Stop has no additionalContext. A
        # stop reminder that does not block would fire, be logged, and reach nobody, which is a
        # check with nothing to say looking exactly like one that is working.
        problems.append("events: 'stop' reaches the model only as a block; add block_stop or drop it")
    if "when" in rule:
        check_probes("when", rule["when"], problems, negatable=True)
    for side in ("fires_on", "silent_on"):
        ex = rule.get(side)
        if not isinstance(ex, list) or not ex or not all(isinstance(t, str) and t for t in ex):
            problems.append(f"{side}: at least one example text is required")
    match = _compile(rule.get("match"), "match", problems)
    if rule.get("match") is None:
        problems.append("match: the pattern is required")
    near = _compile(rule.get("near"), "near", problems)
    unless = _compile(rule.get("unless"), "unless", problems)
    if problems:
        return None, problems
    compiled = {"rule": rule, "match": match, "near": near, "unless": unless, "window": window,
                "events": tuple(events), "when": rule.get("when") or []}
    for t in rule["fires_on"]:
        if judge(compiled, t) is None:
            problems.append("fires_on example stays SILENT: " + _clip(t))
    for t in rule["silent_on"]:
        hit = judge(compiled, t)
        if hit is not None:
            problems.append("silent_on example FIRES on '%s': %s" % (hit["span"], _clip(t)))
    return (None if problems else compiled), problems


def _clip(text, n=EXCERPT):
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def judge(compiled, text):
    """The first match that counts, or None.

    `unless` anywhere in the text passes the WHOLE text: it names the right way, and a text that
    already uses the right way is the fix, not the mistake. `near` must appear within `window`
    characters either side of a match, which is what separates "Signal" the app from "Signal" the
    verb in a text about a deal rather than a credential."""
    if not isinstance(text, str) or not text:
        return None
    if compiled["unless"] is not None and compiled["unless"].search(text):
        return None
    w = compiled["window"]
    for m in compiled["match"].finditer(text):
        if compiled["near"] is not None:
            lo, hi = max(0, m.start() - w), min(len(text), m.end() + w)
            if not compiled["near"].search(text, lo, hi):
                continue
        line_lo = text.rfind("\n", 0, m.start()) + 1
        line_hi = text.find("\n", m.end())
        line = text[line_lo: line_hi if line_hi != -1 else len(text)]
        return {"span": m.group(0), "line": _clip(line)}
    return None


def _strings(value, out, depth=0):
    """Every string inside a tool input or response, in order. A reminder reads what the agent
    wrote or was shown, so the keys and the JSON punctuation are noise it must not match on."""
    if depth > 8:
        return out
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            _strings(v, out, depth + 1)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _strings(v, out, depth + 1)
    return out


def payload_text(event, payload, last_message=None):
    """The text a hook event shows a reminder. `last_message` is the Stop event's closing message,
    read by the caller (it may come from the transcript, which is I/O)."""
    if event == "prompt":
        p = payload.get("prompt")
        return p if isinstance(p, str) else ""
    if event == "pre":
        return "\n".join(_strings(payload.get("tool_input"), []))
    if event == "post":
        return "\n".join(_strings(payload.get("tool_input"), [])
                         + _strings(payload.get("tool_response"), []))
    if event == "stop":
        return last_message or ""
    return ""


def fire_key(name, hit):
    """Once per session per rule per matched LINE. The same line seen again (a file re-read, a
    command re-run) is not news, and a reminder that repeats on every tool call becomes the
    wallpaper it was meant to replace. A different line is a new occasion and fires again."""
    return name + "\x00" + " ".join(hit["line"].lower().split())


def due(compiled_rules, event, text, fired):
    """[(compiled, hit)] for the rules that fire on this text and have not fired on this line."""
    out = []
    for c in compiled_rules:
        if event not in c["events"]:
            continue
        hit = judge(c, text)
        if hit is None or fire_key(c["rule"]["name"], hit) in fired:
            continue
        out.append((c, hit))
    return out


def render(fires):
    lines = []
    for c, hit in fires:
        r = c["rule"]
        src = (r.get("from") or {}).get("tool")
        lines.append("REMINDER %s%s — matched '%s' in: %s" % (
            r["name"], f" (from {src})" if src else "", hit["span"], hit["line"]))
        lines.append("  " + r["say"])
    return "\n".join(lines)


# ---------------------------------------------------------------- offers


def check_offer(doc):
    """(offer, problems). An offer is refused WHOLE if its frame is wrong, but a bad rule inside a
    good frame is reported per rule, so one broken rule does not hide the tool's other ones."""
    problems = []
    if not isinstance(doc, dict):
        return None, ["an offer must be a JSON object"]
    if doc.get("offer") != OFFER_SCHEMA:
        problems.append(f"offer: this game_loop reads schema {OFFER_SCHEMA}, the file says "
                        f"{doc.get('offer')!r}")
    tool = doc.get("tool")
    if not isinstance(tool, str) or not NAME_RE.match(tool) or "/" in tool:
        problems.append("tool: the tool's name, lower-case letters, digits, dashes and underscores")
    check_probes("detect", doc.get("detect"), problems)
    if "when" in doc:
        check_probes("when", doc["when"], problems, negatable=True)
    rules = doc.get("reminders")
    if not isinstance(rules, list):
        problems.append("reminders: a list of rules")
    if problems:
        return None, problems
    return doc, []


def _simple_probe(p):
    return (isinstance(p, dict) and len(p) == 1 and next(iter(p)) in PROBES
            and isinstance(next(iter(p.values())), str) and bool(next(iter(p.values()))))


def check_probes(field, probes, problems, negatable=False):
    """`detect` and `when` are the same shape: a non-empty list of one-key probes, each naming a
    kind this version knows and a non-empty string.

    `when` also takes `{"not": <probe>}`, one level deep. A tool whose own hook already says a
    thing needs its offer to say it only where that hook is NOT installed, or every project with
    both hears it twice (showrunner's reach hook, reported by its owner 2026-12-05). `detect` does
    not take it: detect asks whether the tool is here, and "detected wherever X is missing" would
    put an offer on show in projects that never heard of the tool."""
    if not isinstance(probes, list) or not probes:
        problems.append(field + ": at least one probe, e.g. {\"on_path\": \"<tool>\"}")
        return
    for p in probes:
        if negatable and isinstance(p, dict) and list(p) == ["not"]:
            if _simple_probe(p["not"]):
                continue
            problems.append(field + ": \"not\" takes one probe, not a list or another not: %r" % (p,))
            continue
        if not _simple_probe(p):
            problems.append(field + ": each probe is one of " + ", ".join(PROBES)
                            + (", or {\"not\": <probe>}" if negatable else "")
                            + " with a non-empty string: %r" % (p,))


def offer_rules(offer):
    """[(qualified_rule, problems)] — each rule's name prefixed with the tool, so two tools can both
    ship a rule called `secret-handoff` and a project can hold both. An offer-level `when` is
    copied into every rule that does not set its own, so the adopted rule carries its condition
    with it: the hook reads the project's store, never the offer."""
    out = []
    for r in offer["reminders"]:
        q = dict(r) if isinstance(r, dict) else r
        if isinstance(q, dict) and isinstance(q.get("name"), str) and "/" not in q["name"]:
            q["name"] = offer["tool"] + "/" + q["name"]
        if isinstance(q, dict):
            q["from"] = {"tool": offer["tool"], "version": offer.get("version")}
            if "when" in offer and "when" not in q:
                q["when"] = offer["when"]
        _c, problems = compile_rule(q)
        out.append((q, problems))
    return out


def probe(detect, root, which, exists, getenv):
    """'present', 'absent', or 'unknown' for a list of probes; ANY present probe is enough.

    `which`, `exists` and `getenv` are passed in (shutil.which, os.path.exists, os.environ.get in
    production) so this stays pure. A probe that raises is UNKNOWN, never ABSENT: "could not look"
    is not "not there"."""
    unknown = False
    for p in detect:
        kind, arg = next(iter(p.items()))
        if kind == "not" and isinstance(arg, dict):
            # NEGATION INVERTS ONLY A KNOWN ANSWER. "Could not look" negated is still "could not
            # look": reading it as present would fire a rule exactly where the hook it defers to
            # may well be installed.
            inner = probe([arg], root, which, exists, getenv)
            if inner == "absent":
                return "present"
            unknown = unknown or inner == "unknown"
            continue
        if kind not in PROBES:
            # check_offer refuses these, so only a caller that skipped it lands here; a probe this
            # version cannot read is still "could not look", and must not hide the offer as absent.
            unknown = True
            continue
        try:
            if kind == "on_path" and which(arg):
                return "present"
            if kind == "exists" and exists(os.path.join(root, arg)):
                return "present"
            if kind == "env" and getenv(arg):
                return "present"
        except Exception:
            unknown = True
    return "unknown" if unknown else "absent"


def candidate_paths(root, path_dirs, catalogue_dir, realpath, isfile, listdir, advertised=()):
    """Every place an offer may sit, as [(path, where)], tools' own manifests before the catalogue.

    WHERE TOOLS LAND, and nowhere else: a lamp-vendored copy (.lamp/<tool>/), a tool installed into
    its own dot-directory at the project root (.showrunner/), and the checkout behind an executable
    on PATH (bin/<tool> -> its parent); plus what a host ADVERTISES in GAME_LOOP_OFFERS
    (`advertised`, each an offer file or a directory holding one). Not a recursive search: a
    manifest found by walking the whole disk would be one nobody put there for this project."""
    seen, out = set(), []

    def add(p, where):
        rp = realpath(p)
        if rp not in seen and isfile(rp):
            seen.add(rp)
            out.append((rp, where))

    for sub in sorted(_ls(listdir, os.path.join(root, ".lamp"))):
        add(os.path.join(root, ".lamp", sub, OFFER_FILE), "lamp")
    for sub in sorted(_ls(listdir, root)):
        if sub.startswith(".") and sub not in (".git", ".lamp"):
            add(os.path.join(root, sub, OFFER_FILE), "installed")
    for a in advertised:
        if a:
            add(a if a.endswith(".json") else os.path.join(a, OFFER_FILE), "advertised")
    for d in path_dirs:
        for exe in sorted(_ls(listdir, d)):
            target = realpath(os.path.join(d, exe))
            bindir = os.path.dirname(target)
            if os.path.basename(bindir) == "bin":
                add(os.path.join(os.path.dirname(bindir), OFFER_FILE), "path")
    for f in sorted(_ls(listdir, catalogue_dir)):
        if f.endswith(".offer.json"):
            add(os.path.join(catalogue_dir, f), "catalogue")
    return out


def _ls(listdir, d):
    try:
        return listdir(d)
    except OSError:
        return []


def pick(found):
    """One offer per tool: the tool's OWN manifest wins over game_loop's catalogue entry for it, so
    a tool that starts shipping its rules replaces the copy game_loop kept for it without anyone
    deleting anything. `found` is [(offer, path, where)] in candidate order."""
    best = {}
    for offer, path, where in found:
        t = offer["tool"]
        if t not in best or (best[t][2] == "catalogue" and where != "catalogue"):
            best[t] = (offer, path, where)
    return [best[t] for t in sorted(best)]


def adoption(offer, store_rules):
    """How much of an offer the project already holds: (adopted, stale, missing) rule names.

    STALE is an adopted rule whose text differs from what the offer now ships; it is reported, not
    rewritten, because the project's copy may have been edited on purpose."""
    held = {r.get("name"): r for r in store_rules if isinstance(r, dict)}
    adopted, stale, missing = [], [], []
    for q, _problems in offer_rules(offer):
        n = q.get("name") if isinstance(q, dict) else None
        if n not in held:
            missing.append(n)
        elif _comparable(held[n]) != _comparable(q):
            stale.append(n)
        else:
            adopted.append(n)
    return adopted, stale, missing


def _comparable(rule):
    return json.dumps({k: v for k, v in rule.items() if k != "from"}, sort_keys=True)
