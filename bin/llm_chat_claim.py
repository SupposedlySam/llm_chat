"""Peek, hand over, then claim: how every relay of llm_chat moves a cursor.

Three processes hand messages on from the CLI: the delivery hook (into a tool
call's context), the listener (into an idle session's inbox, or by exit 2) and
the Slack bridge (into a Slack channel). Each of them used to run a consuming
`read` and hand the text over afterwards, so anything that stopped it between
the two — a kill, a timeout, a post the far side dropped, a cap on how many it
showed — lost the message: claimed, and delivered to nobody (DELIV-003c,
DELIV-003d, DELIV-003e). The bridge stopped doing that first (SLACK-003); this
is its mechanism, moved here so the hooks run the same code rather than a
second copy of the idea.

THE ORDER IS THE CONTENT:

  1. `peek`: read what is waiting, claiming nothing.
  2. hand it over, whatever that means for the caller.
  3. `claim_through` the highest seq actually handed over: `read --through N`
     moves the cursor to N and never past it, so anything that landed after
     the peek stays waiting, and never backwards (READ-012).

A crash before 3 leaves the message waiting, so it is delivered again: at
least once, which is the direction this project has always chosen ("a wedged
delivery is worse than a rare duplicate"). Two things narrow the duplicates:

  - `handover`, a per-session lock held from the peek to the claim, so the
    delivery hook and the listener never hand over the same message at the
    same time (DELIV-003b);
  - `handed.json`, written only when a claim FAILS after the hand-over, so the
    next peek does not show the same messages again while it retries the
    claim (DELIV-003e).

Standalone scripts import this by putting their own directory on sys.path;
`wiring_fingerprint` in the CLI hashes this file with the hooks, because a
change here changes what the hooks do.
"""
import contextlib
import fcntl
import json
import os
import time

HANDOVER_LOCK = "handover.lock"
HANDED = "handed.json"

# ONE OWNER FOR THE DEADLINE. A caller that kills its child at `timeout`
# hands the child that budget, so the child stops first and says what it
# knows, and a THROTTLED or INDETERMINATE exit reaches the caller instead of
# a kill that reports nothing. The CLI reads LLM_CHAT_BUDGET at start and
# takes it out of its own environment (`take_budget`), so it never leaks to
# what the CLI runs in turn. KILL_GRACE_SEC is the CLI's start-up (measured
# ~0.2 s cold, ~0.09 s warm) plus the time to print and exit, with margin.
BUDGET_ENV = "LLM_CHAT_BUDGET"
KILL_GRACE_SEC = 1.0


def budgeted(kill_timeout, environ=None):
    """The environment for a child the caller kills after `kill_timeout`
    seconds: a copy of `environ` (default os.environ) carrying that budget,
    less the grace. None strips any budget, so an inherited one never reaches
    a child whose caller set no deadline of its own."""
    env = dict(os.environ if environ is None else environ)
    env.pop(BUDGET_ENV, None)
    if kill_timeout is not None:
        env[BUDGET_ENV] = "%.3f" % max(kill_timeout - KILL_GRACE_SEC, 0)
    return env


# EVERY CALLER PASSES ITS OWN `run(args, timeout)`, returning (exit code, or
# None if it never finished; stdout; stderr). Each relay's tests stand in for
# its subprocess module, and a runner built here would go around them.

def _base(room, identity, server):
    return ((["--server", server] if server else [])
            + ["read", room, "--as", identity, "--json"])


def peek(run, room, identity, server=None, timeout=15):
    """Everything waiting for `identity` in `room`, as `read --json` records,
    claiming none of it. None when it could not look, which is never the same
    as `[]`: "nothing waiting" and "could not ask" have different remedies."""
    code, out, _ = run(_base(room, identity, server) + ["--peek"], timeout)
    if code != 0:
        return None
    try:
        records = json.loads(out.strip() or "[]")
    except ValueError:
        return None
    if not isinstance(records, list):
        return None
    return [r for r in records if isinstance(r, dict)]


def claim_through(run, room, identity, seq, server=None, timeout=15):
    """Claim up to `seq` and no further. True only when the CLI said so.

    `--through` and not a plain read, because a plain read would also claim
    whatever arrived after the peek, which nobody has handed over yet."""
    code, _, _ = run(_base(room, identity, server) + ["--through", str(seq)],
                     timeout)
    return code == 0


# ── the hand-over lock ──────────────────────────────────────────────────────

HELD, BUSY, UNLOCKED = "held", "busy", "unlocked"


@contextlib.contextmanager
def handover(state_dir, wait, name=HANDOVER_LOCK, clock=None, sleep=None):
    """Hold this session's hand-over lock for the block: HELD, BUSY (another
    process held it for all of `wait` seconds) or UNLOCKED (the file could not
    be opened; the caller goes ahead, as `read_lock` does).

    HELD FROM THE PEEK TO THE CLAIM AND NO LONGER. `flock` belongs to the open
    file, and a child that inherited the descriptor would keep it after its
    parent exits: a watcher spawned during a wake would then hold it for its
    whole grace window and every tool call meanwhile would skip delivery. So
    the descriptor is opened close-on-exec and is never open across a wait on
    a doorbell.

    The delivery hook passes `wait=0` and skips on BUSY: whoever holds it is
    handing over this session's messages right now, and the hook has a 10 s
    budget it cannot spend waiting. The listener waits and then goes ahead.

    `name` lets the Slack bridge hold its own single-instance lock with the
    same code (SLACK-007) instead of a fourth copy of this loop; `clock` and
    `sleep` let a test measure the wait without sleeping.
    """
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    path = os.path.join(state_dir, name)
    try:
        os.makedirs(state_dir, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except OSError:
        yield UNLOCKED
        return
    try:
        end = clock() + max(0.0, wait)
        state = BUSY
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                state = HELD
                break
            except OSError:
                if clock() >= end:
                    break
                sleep(0.05)
        yield state
    finally:
        os.close(fd)            # closing the only descriptor releases it


# ── what was handed over but could not be claimed ───────────────────────────

def read_handed(state_dir):
    """{room: {"seq": N, "at": created_at}}, or {} when absent or unreadable.
    Unreadable costs a duplicate, never a hidden message."""
    try:
        with open(os.path.join(state_dir, HANDED)) as f:
            found = json.load(f)
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _write_handed(state_dir, handed):
    path = os.path.join(state_dir, HANDED)
    try:
        if not handed:
            with contextlib.suppress(OSError):
                os.remove(path)
            return
        os.makedirs(state_dir, exist_ok=True)
        tmp = "%s.tmp.%d" % (path, os.getpid())
        with open(tmp, "w") as f:
            json.dump(handed, f)
        os.replace(tmp, path)
    except OSError:
        pass        # not recorded costs one duplicate on the next peek


def note_handed(state_dir, room, record):
    """Remember that `record` (the last one handed over in `room`) reached the
    session but its claim did not land."""
    handed = read_handed(state_dir)
    handed[room] = {"seq": record.get("seq"), "at": record.get("created_at")}
    _write_handed(state_dir, handed)


def forget_handed(state_dir, room):
    handed = read_handed(state_dir)
    if room in handed:
        del handed[room]
        _write_handed(state_dir, handed)


def unhanded(state_dir, room, records):
    """`records` minus what was already handed over, and the seq to claim
    through for those, or None.

    ONE RULE. The entry hides seqs up to N only when the peek still holds THE
    record it names: seq N with the same created_at. Then the claim simply did
    not land, and those messages were shown. In every other case the entry is
    dropped and everything is handed over: a cursor that moved past N already
    leaves no record at N, and a room deleted and opened again under the same
    name restarts its seqs, so a short new room has seqs at or below N that no
    session has seen (and no record AT N with that time).
    """
    entry = read_handed(state_dir).get(room)
    if not isinstance(entry, dict):
        return records, None
    seq, at = entry.get("seq"), entry.get("at")
    if isinstance(seq, int) and at is not None and any(
            r.get("seq") == seq and r.get("created_at") == at
            for r in records):
        return [r for r in records
                if not isinstance(r.get("seq"), int) or r["seq"] > seq], seq
    forget_handed(state_dir, room)
    return records, None


def settle(run, state_dir, room, identity, handed, retry=None, server=None,
           timeout=8):
    """After the hand-over: claim through the last record in `handed` (or
    through `retry`, the seq `unhanded` hid, when that is higher), or remember
    the last record when the claim fails or there is no time left to try.
    True when the claim landed, or there was nothing to claim."""
    last = max(handed, key=lambda r: r.get("seq") or 0) if handed else None
    through = max([s for s in ((last or {}).get("seq"), retry)
                   if isinstance(s, int)], default=None)
    if through is None:
        return True
    if timeout is not None and timeout <= 0:
        if last is not None:
            note_handed(state_dir, room, last)
        return False
    if claim_through(run, room, identity, through, server, timeout):
        forget_handed(state_dir, room)
        return True
    if last is not None:
        note_handed(state_dir, room, last)
    return False
