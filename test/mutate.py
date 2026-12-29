#!/usr/bin/env python3
"""Break each defended behaviour on purpose, and require the suite to notice.

    python3 test/mutate.py

100% line coverage says every line was VISITED. It cannot say any of them was
DEFENDED — a test that executes a line and asserts nothing counts identically to
one that fails the moment the behaviour changes. This is the check that tells
the two apart: revert a real fix, run the suite, and demand red.

A mutation that SURVIVES is the finding. It means the lines are covered, the
suite is green, and the behaviour is not actually protected — precisely the
false comfort a coverage number invites.

Each mutation below reverts a fix this project actually shipped, so the
"before" state is not hypothetical: it is the bug that was in the code.

Every mutation is applied to a COPY of the file and restored in a finally, so an
interrupted run cannot leave the repo mutated.
"""
import argparse
import ast
import collections
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

from sweep_folder import SweepFolder  # noqa: E402

LOCK = os.path.join(HERE, ".mutate.lock")


# HOW MANY MUTATIONS ARE STILL KILLED BY AN EXCEPTION RATHER THAN MEASURED.
#
# The first sweep that actually ran tests found thirteen. Two were fixed
# immediately — both were a test calling `json.loads` on output the code under
# test produced, so a verb broken into printing prose made the test ERROR
# before the comparison that would have named the defect ever ran. `support.
# parsed` is the remedy and the pattern to copy.
#
# The rest are real debt and are listed by name in every sweep. This number is
# a ratchet: it may be lowered, never raised. Raising it is how a measured gap
# becomes a permanent one.
#
# AT ZERO SINCE #22, and the ratchet is the whole point of it having been 11.
# Ten mutations went red by RAISING, so for those ten nothing had ever
# established whether the behaviour was defended — and "unknown" reads a lot
# like "fine" when it is one line in a green run. They survived two consecutive
# handbacks that named them as carried, which is where carried turns into
# hidden.
#
# What fixing them took, and the shape is worth keeping: about half were
# fragile TESTS — an index into a table that a neutered producer never wrote,
# so the assertion died on the way to the thing it was going to check. The
# other half were bad MUTATIONS, which is the more interesting half: a
# mutation that also breaks a bounds check, or a format string, or drops the
# argument a `%s` still needs, does not measure a behaviour. It measures that
# the program stops. Reverting the WORDING a fix introduced measures the fix;
# deleting the branch around it measures nothing.
#
# RAISING THIS ABOVE ZERO IS NOT A SETTING CHANGE — two things stop being true
# the moment it is nonzero, and neither is enforced anywhere else:
#
#   1. The comparison in `sweep_exit_code` runs PER SHARD against this global
#      number. `share_crashed > CEILING` implies `total_crashed > CEILING`, so
#      at 0 the two are identical; above 0, crashes spread thinly across eight
#      workers could each sit under the ceiling and total more than it. The
#      count would have to be aggregated in the parent first.
#   2. A sweep with permitted crashes reaches the end of `sweep_exit_code` and
#      prints "Every reverted fix in this share was caught BY A FAILING
#      ASSERTION" — under a report naming ones that were not. That sentence is
#      only honest because a crash cannot get past the ceiling today.
CRASHED_CEILING = 0

# Long enough for the suite plus a heavily loaded machine — eight shards
# compete for the cores — and short enough that a hang is reported rather than
# waited on. The suite takes about 40s alone; two shards once sat at 46
# MINUTES because a mutation made it block forever, which is how this number
# came to exist.
SUITE_DEADLINE = 600

# THE SUITE IN TWO HALVES (run.py --part), because they cost so differently.
# INSIDE is every test that runs in its own process. OUTSIDE is
# test/conformance, which judges the executable: a server and a process tree
# per test, 70% of the suite's time, and timing that a crowded machine breaks.
# Two workers each running all of it took ten minutes a run on a CI runner and
# went red before any mutation was applied. So a mutation is judged INSIDE,
# and OUTSIDE is asked only about what nothing inside noticed.
INSIDE, OUTSIDE = PARTS = ("inside", "outside")
OUTSIDE_LOCK = os.path.join(tempfile.gettempdir(),
                            "llm_chat-sweep-outside-%d.lock" % os.getuid())

# Set in the child so the copy does not copy itself forever.
IN_COPY = "LLM_CHAT_SWEEP_ISOLATED"
# "<index>/<total>" — which slice of the mutation list this copy owns.
SHARD = "LLM_CHAT_SWEEP_SHARD"
# The real checkout, told to a shard running inside a throwaway copy.
LIVE_ROOT = "LLM_CHAT_SWEEP_LIVE_ROOT"


def my_share(mutations):
    """The slice of the list this copy is responsible for.

    Strided rather than chunked, so a run of slow mutations in one part of the
    list does not land entirely on one worker while the others finish early.
    """
    where = os.environ.get(SHARD)
    if not where:
        return list(mutations)
    try:
        index, total = (int(part) for part in where.split("/", 1))
    except ValueError:
        return list(mutations)
    if total < 1 or not 0 <= index < total:
        return list(mutations)
    return list(mutations)[index::total]


# THE OUTER CUT, for a sweep that no longer fits one machine's timeout (#51).
#
# The nightly ran 374 mutations across the two workers a macOS runner gets and
# was cancelled at 300 minutes with 315 caught and nothing else wrong — it had
# simply outgrown the job. `--slice K/N` sweeps the Kth of N strided parts, so
# N runners can each take one; `my_share` then splits that slice across the
# runner's own workers exactly as before.
#
# A FLAG THIS FILE OWNS, NOT AN ENV VAR SET OVER ITS HEAD. Setting SHARD from
# outside makes a run believe it IS a worker: it sweeps a fraction and reports
# clean. A slice is the same hazard on purpose — so every slice says exactly
# which mutations it swept (SWEPT_MARK), and `--verify-slices` refuses unless
# the slices together swept the whole table.
SLICE_FLAG = "--slice"
SWEPT_MARK = "SWEPT-MUTATIONS: "


def refuse_unknown(argv):
    """Exit 2 on any argument a sweep does not take.

    With no arguments this file starts the whole sweep, so an argument it
    ignored did the same: `--list` and `--help` each cost a full run of the
    table to someone who had asked a question."""
    at = 0
    while at < len(argv):
        if argv[at] == SLICE_FLAG:
            at += 2             # and its value, which `requested_slice` reads
        elif argv[at].startswith(SLICE_FLAG + "="):
            at += 1
        else:
            sys.stderr.write(
                "mutate.py: unknown argument %r. Nothing was run.\n"
                "  mutate.py                 the whole sweep\n"
                "  mutate.py --slice K/N     one slice of it\n"
                "  mutate.py --probe FILE --old TEXT --new TEXT\n"
                "  mutate.py --verify-slices LOG [LOG ...]\n"
                "  mutate.py --merge-killers OUT LEDGER [LEDGER ...]\n"
                % argv[at])
            raise SystemExit(2)


def requested_slice(argv):
    """`(index, total)` from `--slice K/N`; `(0, 1)` — everything — when absent.

    LOUD ON ANYTHING ELSE. `my_share` falls back to the whole list on a value
    it cannot read, which is right for a variable only this file sets. A flag
    a human types is different: `--slice 3/3` falling back to "everything"
    would turn a three-runner matrix into three full sweeps that each time
    out — the failure this flag exists to end — and `--slice 1-3` quietly
    doing the same is worse. So a bad value exits 2 and says why.
    """
    values = []
    for at, arg in enumerate(argv):
        if arg == SLICE_FLAG:
            values.append(argv[at + 1] if at + 1 < len(argv) else "")
        elif arg.startswith(SLICE_FLAG + "="):
            values.append(arg[len(SLICE_FLAG) + 1:])
    if not values:
        return 0, 1

    def refuse(why):
        sys.stderr.write("mutate.py: %s %s (want K/N with 0 <= K < N, e.g. "
                         "--slice 0/3)\n" % (SLICE_FLAG, why))
        raise SystemExit(2)

    if len(values) > 1:
        refuse("was given %d times" % len(values))
    found = re.fullmatch(r"(\d+)/(\d+)", values[0])
    if not found:
        refuse("%r is not K/N" % values[0])
    index, total = int(found.group(1)), int(found.group(2))
    if total < 1 or index >= total:
        refuse("%r is out of range" % values[0])
    return index, total


def my_slice(mutations, where):
    """The slice `--slice` names. Strided, like `my_share`, and for the same
    reason: neighbouring mutations tend to cost alike, so chunking would hand
    one runner all the slow ones."""
    index, total = where
    return list(mutations)[index::total]


def swept_record(where, share, names):
    """The one line a worker prints once its whole share has been swept.

    Printed AFTER the loop, never before it: a worker cancelled halfway prints
    nothing, so its mutations count as unswept rather than as clean.
    """
    return SWEPT_MARK + json.dumps(
        {"slice": "%d/%d" % where, "shard": share or "", "names": names},
        sort_keys=True)


def verify_slices(paths, mutations=None):
    """Did the logs at `paths` sweep EVERY mutation in the table exactly once?

    Returns 0 only when they did. This is the check that makes a sliced sweep
    safe: without it, a slice that never ran — cancelled, its runner lost, its
    artifact never uploaded, or a matrix that lists 0 and 1 of three — leaves
    the remaining slices reporting clean about a fraction of the table.

    A log that cannot be read is REPORTED, not skipped: "no record" and "could
    not look" are different findings, and folding the second into the first
    is how a missing slice would read as a missing mutation instead.
    """
    table = collections.Counter(
        m[0] for m in (MUTATIONS if mutations is None else mutations))
    swept = collections.Counter()
    seen, problems = [], []
    for path in paths:
        try:
            with open(path, errors="replace") as f:
                lines = f.read().splitlines()
        except OSError as e:
            problems.append("could not read %s: %s" % (path, e))
            continue
        for line in lines:
            at = line.find(SWEPT_MARK)
            if at < 0:
                continue
            try:
                record = json.loads(line[at + len(SWEPT_MARK):])
                names = record["names"]
            except (ValueError, KeyError, TypeError):
                problems.append("unreadable record in %s: %s"
                                % (path, line[at:][:120]))
                continue
            seen.append("slice %s shard %s (%d)" % (
                record.get("slice", "?"), record.get("shard") or "-",
                len(names)))
            swept.update(names)
    missing = sorted((table - swept).elements())
    extra = sorted((swept - table).elements())
    print("slices reporting: %s" % (", ".join(seen) or "NONE"))
    print("swept %d of %d mutations" % (sum((swept & table).values()),
                                         sum(table.values())))
    for problem in problems:
        print("  ! %s" % problem)
    if missing:
        print("NOT SWEPT by any slice (%d) — the run measured part of the "
              "table, not all of it:" % len(missing))
        for name in missing[:40]:
            print("  - %s" % name)
        if len(missing) > 40:
            print("  ... and %d more" % (len(missing) - 40))
    if extra:
        # Swept twice, or swept under a name the table no longer has. Either
        # way the slices were not cut from THIS table, so their verdicts are
        # not a statement about it.
        print("SWEPT MORE THAN THE TABLE HOLDS (%d) — overlapping slices, or "
              "a log from a different revision:" % len(extra))
        for name in extra[:40]:
            print("  + %s" % name)
    if missing or extra or problems:
        print("SLICES INCOMPLETE: do not read this run as clean.")
        return 1
    print("Every mutation in the table was swept exactly once.")
    return 0


def worker_count():
    """How many shards to split the sweep across.

    A NAMED SEAM RATHER THAN AN INLINE EXPRESSION, because this number is the
    one thing about the sweep that differs between the machine a test is
    written on and the machine it runs on — and it did, silently, for four of
    five nights.

    `test_ONE_FAILING_SHARD_FAILS_THE_WHOLE_SWEEP` fed eight exit codes with
    the failure at index 2. This host reports enough CPUs to spawn eight
    shards, so it passed here every time; the CI runner spawns two, index 2
    was never reached, every shard came back green and the assertion failed on
    a machine nobody was watching. The sweep then refused to run at all —
    correctly, since it will not measure mutations against an already-red
    suite — so ONE host-dependent test disabled mutation coverage for the
    whole repo, and the only symptom was a nightly that went red in a minute
    instead of green in thirty-three.

    Callers that need a fixed shard count patch THIS, so a test states the
    number it is assuming instead of inheriting whatever the host has.
    """
    return max(1, min(8, (os.cpu_count() or 2) - 1))


def sweep_in_a_copy():
    """Run the whole sweep against a COPY of this repo, and return its code.

    A SWEEP MUTATES A TREE OTHER AGENTS ARE RUNNING. `bin/llm_chat` and
    `bin/llm-chat-wake` are invoked by ABSOLUTE PATH from every other repo on
    this machine, so for as long as each mutation is applied, those agents are
    running a deliberately broken program. That is not hypothetical: it is how
    `chan_count_placeholder is not defined` reached a neighbour and retired its
    waker.

    It was survivable while each mutation lasted about a second, because the
    stranded-mutation check was refusing to run the suite and the sweep was
    measuring nothing. Making the sweep real made each mutation last a full
    test run — forty times the exposure, on a machine with five live agents.

    So the honest sweep and the safe sweep are the same change. This is the fix
    the module docstring has described as "written, never verified, and
    reverted rather than shipped unmeasured" — verified now, because it is no
    longer optional.

    The copy carries .git deliberately: `discover_sources` asks git what this
    repo ships, and a copy without it would silently measure a different set.
    """
    # HOW MANY COPIES. A full test run per mutation makes a serial sweep about
    # an hour and a half, and a gate that takes that long is a gate people
    # skip — which is the same failure as the one this sweep was just found to
    # have: a check that does not really run. Splitting the list across
    # independent copies is the only lever, since each mutation genuinely
    # needs the whole suite.
    workers = worker_count()
    with SweepFolder() as folder:
        copies = []
        for shard in range(workers):
            copy = os.path.join(folder.path, "repo%d" % shard)
            # THE TREE IS LIVE WHILE THIS RUNS. `cp -R` failed here with
            # "slack-asked.json.tmp: No such file or directory" — the bridge
            # wrote a temp file, cp listed it, the bridge renamed it, cp went
            # to read a name that no longer existed. A copier that walks a
            # directory somebody else is writing has to tolerate that.
            #
            # rsync does, and the excludes make it moot as well as faster:
            # nothing under .llm_chat/ or .zonai/data/ is read by the suite
            # (tests use temp dirs and a fake server), and those are exactly
            # the two directories live processes write.
            #
            # `.llm_chat/` IS COPIED, and excluding it was a wrong fix that
            # broke every shard: run.py's damage guard fingerprints that
            # directory, so a copy without it saw the suite CREATE it and
            # reported the creation as damage — "already red (0 failed, 0
            # errored)", which is the guard being right about a tree I had
            # made wrong.
            #
            # rsync's exit 24 is "some source files vanished while copying",
            # which is precisely the race and is benign: the vanished file was
            # a temp nobody needs. Accepted rather than treated as failure.
            done = subprocess.run(
                ["rsync", "-a", "--exclude", ".zonai/data/",
                 # Scratch the suite does not read, times every copy.
                 "--exclude", "/.worktrees/", "--exclude", "/.state/",
                 ROOT + "/", copy + "/"],
                capture_output=True, text=True)
            if done.returncode == 24:
                done.returncode = 0
            if done.returncode != 0:
                # No rsync: fall back, and accept the race rather than
                # refusing to sweep at all.
                done = subprocess.run(["cp", "-R", ROOT, copy],
                                      capture_output=True, text=True)
            if done.returncode != 0:
                print("could not copy the tree to sweep it: %s"
                      % (done.stderr or "").strip()[:300])
                return 1
            copies.append(copy)
        print("sweeping %d copies under %s — the live tree is not touched,\n"
              "because other agents run bin/llm_chat out of it by absolute "
              "path.\n" % (workers, folder.path))
        running = []
        for shard, copy in enumerate(copies):
            env = dict(os.environ)
            env[IN_COPY] = "1"
            env[SHARD] = "%d/%d" % (shard, workers)
            # WHERE THE LIVE TREE IS. A shard runs inside a copy that this
            # function deletes on the way out, so a killer ledger written
            # beside the shard's own test/ is thrown away with it — the
            # speedup would be measured once and never seen again. The
            # ledger is the one thing a shard has to write OUTWARDS.
            env[LIVE_ROOT] = ROOT
            # -u because a long run's progress is the only sign it is alive;
            # buffered, it is indistinguishable from a hang.
            running.append(folder.start(
                [sys.executable, "-u",
                 os.path.join(copy, "test", "mutate.py")] + sys.argv[1:],
                cwd=copy, env=env))
        # Every shard is waited on before any verdict is returned. Returning
        # early would leave copies mutating files in the background and report
        # a result that had not finished being measured.
        return max(child.wait() for child in running)


def sole_sweep():
    """Refuse to run while another sweep is running. Returns the held handle.

    Two sweeps mutate and restore the SAME files, so each sees the other's
    mutation as its own anchor being wrong. The symptom is ANCHOR MISSING on
    behaviours whose anchors are plainly present, and a run four times slower
    than it should be. Both happened here in one session, and the second time
    the false ANCHOR MISSING was read as a real defect and chased.

    NOTE, unfixed and stated rather than implied: a sweep mutates the LIVE
    tree, and other agents invoke bin/llm_chat by absolute path into it. For
    the few seconds each mutation is applied they are running a deliberately
    broken program — which is how `chan_count_placeholder is not defined`
    reached a neighbouring agent and retired its waker. Running each mutation
    in a copied tree is the real fix and is not done; it was written, never
    verified, and reverted rather than shipped unmeasured.
    """
    handle = open(LOCK, "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit(
            "another mutation sweep is already running.\n"
            "  Two sweeps mutate the same files and corrupt each other's "
            "anchors — the\n  symptom is ANCHOR MISSING on anchors that are "
            "plainly there. Wait for it."
        )
    return handle

# (name, file, find, replace-with, what breaking it should mean)
MUTATIONS = [
    ("the compile runs under the SDK the host embeds", "bin/llm_chat",
     "    env = dict(os.environ, DART_SDK=sdk,",
     "    env = dict(os.environ,",
     "the workers and their .aot snapshots are built by whatever dart "
     "raindrop resolves first — which is FVM's, ahead of PATH, on any machine "
     "with ~/fvm — so a newer SDK produces a snapshot the host cannot load, "
     "Isolate.spawnUri aborts the VM in snapshot_utils.cc instead of throwing, "
     "and the server dies on the FIRST /db request with the client seeing a "
     "closed connection and no status code"),

    ("owed: a sender who has left is owed nothing", "bin/llm_chat",
     '            and not (roster.get(m["from_identity"]) or {}).get("done")\n',
     "",
     "an acknowledgement from an agent that then ran `leave` stays on the "
     "banner as a reply owed to nobody (#acme_owner 18)"),

    ("owed: a room message another member answered is answered",
     "bin/llm_chat",
     "            and not answered_by_room(m)]",
     "            ]",
     "a bug report to one room's owner, sent with no audience, leaves every "
     "other member owing it after the owner replied (#llm_chat_owner 444)"),

    ("owed: an FYI: opening owes nothing", "bin/llm_chat",
     '            or text.startswith(("done:", "fyi:")))',
     '            or text.startswith(("done:",)))',
     "release notes sent --to the agents who must see them stand as owed "
     "for weeks (#srcode_requests 25)"),

    ("cursor high-water", "bin/llm_chat",
     'high_water = max((m["seq"] for m in fetched), default=since)',
     'high_water = chan_count_placeholder(server, name, since)',
     "a message landing mid-read is stepped over and lost forever"),

    ("self-echo filter", "bin/llm_chat",
     'waiting = [m for m in waiting if m["from_identity"] != identity]',
     'waiting = list(waiting)',
     "an agent reads its own words as new input and answers itself"),

    ("closed-room refusal at join", "bin/llm_chat",
     'if chan is not None and chan.get("closed"):',
     'if False:',
     "join reports success into a room that cannot be spoken in"),

    # ── the room lock (SAY-009, SAY-014, NAME-002, STORE-004) ──────────────
    ("a message is numbered and stored under the room's lock", "bin/llm_chat",
     "    with room_lock(server, name):\n"
     "        chan = get_channel(server, name)\n        record = None",
     "    with contextlib.nullcontext():\n"
     "        chan = get_channel(server, name)\n        record = None",
     "two members speaking at once both take count + 1, and a reader whose "
     "cursor moved to the first #N never receives the second (SAY-009)"),

    ("the next number counts the messages stored past the count",
     "bin/llm_chat",
     '        top = max([count] + [m["seq"] for m in past])',
     "        top = count",
     "a sender that died between its message and its count leaves the count "
     "one behind, and the next send repeats its number with nobody racing "
     "(SAY-014)"),

    ("the room's row is read again inside the lock", "bin/llm_chat",
     "        chan = get_channel(server, name)\n        record = None\n",
     "        record = None\n",
     "a send that waited while its room was deleted and reopened numbers "
     "from the old room's count and moves a row that is gone, so the new "
     "room's first message is #2 and its count stays 0 (SAY-014)"),

    ("the room lock is exclusive", "bin/llm_chat",
     "                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
     "                state = LOCK_HELD",
     "                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)\n"
     "                state = LOCK_HELD",
     "every holder of a shared lock believes it is alone, so the room, "
     "joined and read locks all stop serialising anything"),

    ("open checks the name again under the lock", "bin/llm_chat",
     "        with room_lock(server, name):\n"
     "            chan = get_channel(server, name)\n",
     "        with room_lock(server, name):\n",
     "two opens of one name at once each saw no room before the lock, and "
     "each creates one (NAME-002)"),

    ("a join of a room that exists takes no lock", "bin/llm_chat",
     "    created_here = False\n    if chan is None:\n",
     "    created_here = False\n    if True:\n",
     "every rejoin waits on the room's lock, behind any send, for a room "
     "nobody is creating (STORE-004)"),

    ("a join looks for the member again under the lock", "bin/llm_chat",
     "    with room_lock(server, name):\n"
     "        if get_membership(server, name, identity) is not None:\n"
     "            return\n",
     "    with room_lock(server, name):\n",
     "two joins under one name at once each saw no member, and each adds a "
     "row: leaving marks one, and the other still counts (JOIN-001c)"),

    ("a bell that lost its socket file is bound again", "bin/llm-chat-wake",
     "        if path not in expected or lost_its_file(bell):\n",
     "        if path not in expected:\n",
     "once the temp dir is cleaned, a listener holds bells nobody can ring, "
     "and every message waits for the heartbeat (WAKE-003)"),

    ("the room lock lives beside the machine store", "bin/llm_chat",
     '    return os.path.join(os.path.dirname(machine_store(0)), "room-locks",',
     '    return os.path.join(tempfile.gettempdir(), "room-locks",',
     "senders with different TMPDIRs (a sandbox, a launchd job, a Claude "
     "Code session) each lock their own file and race as if unlocked "
     "(STORE-004)"),

    ("a room lock held too long refuses with exit 3", "bin/llm_chat",
     "        if state == LOCK_TIMED_OUT:",
     "        if False:",
     "a send that could not get the lock goes ahead unserialised, so a "
     "wedged holder brings back the duplicate numbers (STORE-004)"),

    ("say refuses a closed room", "bin/llm_chat",
     '    if chan.get("closed"):\n'
     '        raise SystemExit(f"{name} is closed — "',
     '    if False:\n'
     '        raise SystemExit(f"{name} is closed — "',
     "a message goes into a room that was closed, before the lock and "
     "inside it alike (SAY-006)"),

    ("a room that already holds its cap refuses the next message",
     "bin/llm_chat",
     "    if count >= cap:\n        update(server, \"channels\"",
     "    if count > cap:\n        update(server, \"channels\"",
     "a room at its cap takes one message more than it allows before it "
     "closes (CAP-001)"),

    ("an unusable room lock is said on stderr", "bin/llm_chat",
     "        if state == LOCK_UNAVAILABLE:",
     "        if False:",
     "a send that could not make its lock goes out unserialised and says "
     "nothing, so a duplicate number has no trail (STORE-004)"),

    ("a host row with no process to check is not proof of life (#37)",
     "bin/llm_chat",
     '    return not session.get("llm_chat_unchecked")',
     '    return True',
     "a background job whose daemon died weeks ago sits under **here** as "
     "the one agent still listening, while every real one is stopped"),

    ("only a session we could check makes a name live (#37)", "bin/llm_chat",
     '            if any(checkable(s) for s in sessions)}',
     '            if sessions}',
     "`say` reports 'wakes backcompat' for a ghost row, which reads as reach "
     "it does not have"),

    ("a session started above the repo is told it cannot be woken (#38)",
     "bin/llm_chat",
     '            return None\n        return os.path.abspath(session["cwd"])\n',
     '            return None\n        return None\n',
     "a session started above the repo joins 34 rooms nothing can deliver "
     "to, and doctor reports its wiring healthy"),

    ("pending refuses a member who left", "bin/llm_chat",
     '    if member.get("done"):\n        raise SystemExit(\n'
     '            f"{identity} left {name}, so nothing',
     '    if False:\n        raise SystemExit(\n'
     '            f"{identity} left {name}, so nothing',
     "`pending` counts every message since the departure as unread, and a "
     "host shows a room the agent left as needing it"),

    ("a clone reports its commit through git", "bin/llm_chat",
     '    if os.path.exists(os.path.join(tree, ".git")):\n'
     '        head = subprocess.run(["git", "-C", tree, "rev-parse", "HEAD"],',
     '    if False:\n'
     '        head = subprocess.run(["git", "-C", tree, "rev-parse", "HEAD"],',
     "`version` says UNKNOWN COMMIT for every clone, so a host cannot tell a "
     "current one from a stale one"),

    ("a lamp copy reports the release it was vendored at", "bin/llm_chat",
     '                    "release": wish.get("wish"), "dirty": None}',
     '                    "release": None, "dirty": None}',
     "a host shows a lamp consumer's commit with no release number, though "
     "every announcement names releases"),

    ("version keeps doctor's rule for a directly-wired repo", "bin/llm_chat",
     "        rewire = not direct and stamp != wiring_fingerprint(copy)",
     "        rewire = stamp != wiring_fingerprint(copy)",
     "a repo wired straight from the checkout, already running its scripts, "
     "is told to re-wire on every release, and the host's upgrade button "
     "nags forever"),

    ("version says CANNOT TELL about the server, not current", "bin/llm_chat",
     "                  server_restart_needed=reads_are_limited(server),",
     "                  server_restart_needed=bool(reads_are_limited(server)),",
     "a server nobody could ask is reported as needing no restart"),

    ("self --to fetches tags with --force (#52)", "bin/llm_chat",
     '    fetched = git_in(tree, "fetch", "--tags", "--force", "origin")',
     '    fetched = git_in(tree, "fetch", "--tags", "origin")',
     "`stable` moved upstream, the clone keeps the old tag, and a host "
     "asking for the latest release is left on the previous one"),

    ("self --to refuses tracked changes (#52)", "bin/llm_chat",
     "    if changed:\n        raise SelfRefused(\"local changes",
     "    if False:\n        raise SelfRefused(\"local changes",
     "a clone with hand edits is moved anyway, and the edits are carried "
     "onto a commit nobody tested them against"),

    ("self --to fast-forwards only when HEAD is an ancestor (#52)",
     "bin/llm_chat",
     "    if on_branch and ahead.returncode == 0:",
     "    if on_branch:",
     "an older target is 'fast-forwarded' to: git refuses, or a branch "
     "ahead of the target is rewound with no --detach asked for"),

    ("self --to refuses a rewind without --detach (#52)", "bin/llm_chat",
     "    if not detach:\n        if on_branch:",
     "    if False:\n        if on_branch:",
     "a host pinning an older commit silently detaches the clone off its "
     "branch, and the next `git pull --ff-only` does nothing"),

    ("self --to keeps an orphan detached HEAD (#52)", "bin/llm_chat",
     "        if holders.returncode != 0 or not holders.stdout.strip():",
     "        if False:",
     "a detached commit nobody else holds is moved away from and becomes "
     "unreachable"),

    ("self --to reports a failed fast-forward as a failure (#52)",
     "bin/llm_chat",
     "    moved = git_in(tree, \"merge\", \"--ff-only\", \"--quiet\", to)\n"
     "        if moved.returncode != 0:",
     "    moved = git_in(tree, \"merge\", \"--ff-only\", \"--quiet\", to)\n"
     "        if False:",
     "git refused the merge and the host is told the clone moved"),

    ("self --to reports a failed checkout as a failure (#52)", "bin/llm_chat",
     "    moved = git_in(tree, \"checkout\", \"--quiet\", \"--detach\", to)\n"
     "    if moved.returncode != 0:",
     "    moved = git_in(tree, \"checkout\", \"--quiet\", \"--detach\", to)\n"
     "    if False:",
     "git refused the checkout and the host is told the clone moved"),

    ("self --to's JSON is version's record plus the move (#52)",
     "bin/llm_chat",
     "    record = dict(version_record(server), clone=tree, **moved)",
     "    record = dict(clone=tree, **moved)",
     "a host has to make a second call to learn whether the server needs "
     "a restart after the move"),

    ("self --to exits non-zero on a refusal (#52)", "bin/llm_chat",
     "            print(\"refused: %s\" % refusal.reason, file=sys.stderr)\n"
     "        return 1",
     "            print(\"refused: %s\" % refusal.reason, file=sys.stderr)\n"
     "        return 0",
     "a host's install step reads exit 0 for a clone that did not move"),

    ("an opening @mention with no audience is refused", "bin/llm_chat",
     "        check_leading_mention(name, identity, text, audience, chan, roster)\n",
     "",
     "a message opening \"@bob ...\" with no --to goes to every member, and "
     "each of them owes a reply nobody meant to ask for"),

    ("a departed member's @ is not an address", "bin/llm_chat",
     '    here = {m["identity"] for m in roster if not m.get("done")} - '
     '{identity}',
     '    here = {m["identity"] for m in roster} - {identity}',
     "the refusal suggests --to for a member who left, and --to refuses them, "
     "so the sender gets a second refusal for following the first"),

    ("a broadcast room's @mention is not refused", "bin/llm_chat",
     '    if audience or chan.get("broadcast"):\n        return\n'
     '    here = {m["identity"]',
     '    if audience:\n        return\n    here = {m["identity"]',
     "a note in a broadcast room, whose default wakes nobody, is refused for "
     "a reply-burden it cannot create"),

    ("a salutation without the @ is an address", "bin/llm_chat",
     '    opening = LEADING_SALUTATION.match(text or "")\n',
     '    return []\n',
     "\"bob: ...\" with no --to wakes every member and each owes a reply, "
     "the slip flyby reported from #showrunner_code_owner seq 71"),

    ("a salutation stops at the first non-member", "bin/llm_chat",
     "        if n not in here:\n            break\n",
     "        if n not in here:\n            continue\n",
     "\"Thanks, bob: ...\" is refused as an address to bob, so ordinary "
     "openings start costing retries"),

    ("a salutation ignores case", "bin/llm_chat",
     '[a-z0-9._-]+)\\s*[:,]", re.I)',
     '[a-z0-9._-]+)\\s*[:,]")',
     "\"Bob: ...\" at the start of a sentence slips past the guard"),

    ("a two-member room's @mention is not refused", "bin/llm_chat",
     "    if len(here) < 2:\n        return\n    named = leading_addressees",
     "    if len(here) < 1:\n        return\n    named = leading_addressees",
     "a message to the only other member is refused, though everyone and "
     "that one member are the same person"),

    ("a wake gives what went past as a pointer", "bin/llm-chat-wake",
     '    full = [m for m in waiting if m.get("seq") in woke]\n',
     '    full = list(waiting)\n',
     "one message that woke you upgrades every other pending message to "
     "full text, the wake flyby got with seq 70 in it whole"),

    ("a wake says when a message was for the whole room", "bin/llm-chat-wake",
     '    if audience is None:\n        return "the whole room"\n',
     '    if audience is None:\n        return "you"\n',
     "a room-wide message reads as addressed to you, the header flyby "
     "reported, moved into the body"),

    ("a wake's pointer names a read that still works", "bin/llm-chat-wake",
     '        bound = ("--since %d" % (min(seqs) - 1)) if seqs else "--all"\n'
     '        lines.append(f"({len(passive)} not addressed to you',
     '        bound = ""\n'
     '        lines.append(f"({len(passive)} not addressed to you',
     "the pointer says plain `read`, which this wake already consumed, so "
     "it answers nothing new"),

    # Anchor moved into llm_chat_claim.py when the hooks and the bridge began
    # sharing one peek (claim-after): the waker's `read` is built there now.
    ("a wake reads records, not the transcript", "bin/llm_chat_claim.py",
     '            + ["read", room, "--as", identity, "--json"])',
     '            + ["read", room, "--as", identity])',
     "the read returns prose, which does not parse, and every wake is "
     "dropped as nothing waiting"),

    ("a woken turn still running is recorded as a landing",
     "bin/llm-chat-wake",
     '    record_landing("turn-started")\n'
     "    posted().settle(at)\n",
     "    posted().settle(at)\n",
     "a woken turn that works past the grace window leaves no landing, "
     "and doctor reports the wake path NOT working on a three-week-old "
     "receipt"),

    ("a landing records the event that proved it", "bin/llm-chat-wake",
     '            json.dump({"at": time.time(), "event": event,',
     '            json.dump({"at": time.time(), "event": "Stop",',
     "every receipt reads as a turn ending, so a reload's or a running "
     "turn's cannot be told apart from one"),

    ("a running-turn landing is a confirmed one", "bin/llm_chat",
     '    return None if event is None else event in ("Stop", "turn-started")',
     '    return None if event is None else event == "Stop"',
     "doctor reads the commonest receipt — a woken turn seen running — as a "
     "reload, and says it proves nothing about the wake path"),

    ("an Agent SDK session is its own host", "bin/llm_chat",
     '    if entry.startswith("sdk"):\n        return "sdk"\n',
     "",
     "a session an SDK app hosts is told to restart `claude` in a terminal "
     "it does not have, instead of from the app that started it"),

    ("a VS Code window on the folder is not an SDK session's", "bin/llm_chat",
     '    if where != "vscode-extension":\n'
     '        return ("  a VSCode window (port %s) is open on this folder, but '
     'it is "',
     '    if False:\n'
     '        return ("  a VSCode window (port %s) is open on this folder, but '
     'it is "',
     "doctor names the VS Code window open on the folder as this session's "
     "while an SDK app hosts it (SRCode, 2026-11-10)"),

    ("a missed wake is said while NOT listening, too", "bin/llm_chat",
     "                if missed is not None:\n"
     '                    print("  BUT A WAKE REQUESTED SINCE THE LAST ONE THAT "',
     "                if False:\n"
     '                    print("  BUT A WAKE REQUESTED SINCE THE LAST ONE THAT "',
     "doctor shows an inbox post the host accepted as the waker's last word "
     "while the watcher has recorded that no turn followed it — "
     "gravity-brew-owner, in VS Code, missed a reply that way"),

    ("the listener that posted stays alive until its wake is judged",
     "bin/llm-chat-wake",
     "            self.deadline = at + JUDGE_AFTER\n"
     "            self.next_at = None\n            return None",
     "            self.deadline = at + JUDGE_AFTER\n"
     "            self.next_at = None\n"
     '            return "woke the session through its inbox (healthy)"',
     "the listener exits a second after posting: a host holding the post "
     "for approval finds the sender gone, nothing judges the wake, and after "
     "a miss nothing listens until a person types (2026-12-23, 57 minutes)"),

    ("a borrowed project name is refused while another session is here (#45)",
     "bin/llm_chat",
     "        if not identity_for_report(shared=False) and (\n"
     "                others := others_here()):",
     "        if False and (others := others_here()):",
     "a session with no name of its own joins as the checkout's project name "
     "while that project's agent is running, and the answer to its report "
     "wakes the agent that never asked"),

    ("this session is not one of the others here (#45)", "bin/llm_chat",
     '            if checkable(s) and s.get("sessionId") != mine]',
     "            if checkable(s)]",
     "a session alone in its checkout counts itself, and is refused the "
     "project name it legitimately holds"),

    ("a ghost row is not another session here (#45)", "bin/llm_chat",
     '            if checkable(s) and s.get("sessionId") != mine]',
     '            if s.get("sessionId") != mine]',
     "a host row with no process behind it (#37) blocks a session that is "
     "alone from using its project's name"),

    ("the refusal names the join that keeps your own name (#45)",
     "bin/llm_chat",
     '        "  Join as yourself:      llm_chat join %s --as <your name>\\n"\n',
     '        "  Join as yourself:      llm_chat join %s\\n"\n',
     "the refusal says what went wrong and not how to post as yourself, so "
     "the next attempt guesses"),

    ("`say` as a non-member names the join with --as (#45)", "bin/llm_chat",
     '        raise SystemExit(f"{identity} has not joined {name} — run "\n'
     '                         f"`llm_chat join {name} --as {identity}` first")',
     '        raise SystemExit(f"{identity} has not joined {name}")',
     "told only that it had not joined, an agent joined without --as and "
     "posted its report under another agent's name"),

    ("a plain `say` after `leave` knows who you were", "bin/llm_chat",
     '    return (_read_json(left_path()) or {}).get(channel)',
     '    return None',
     "the rejoin in `say` is unreachable without --as, so the agent that "
     "left and asks again is told it never joined"),

    ("`leave` records who left", "bin/llm_chat",
     '    record[channel] = identity\n    _write_left(record)',
     '    _write_left(record)',
     "the same: nothing remembers the name, so a plain `say` is refused"),

    # ── the cross-machine bridge and its hub ────────────────────────────────
    ("the bridge does not send a proxy's words back up", "bin/llm-chat-bridge",
     '            if sender in st["proxies"] or sender == self.reader:',
     '            if sender == self.reader:',
     "Bob's message, posted on Jonah's Mac as bob.owner, goes back up "
     "as jonah.bob.owner and bounces between the machines forever"),
    ("the bridge does not post its own machine's messages down",
     "bin/llm-chat-bridge",
     '            if message.get("origin") == self.ns:',
     '            if False:',
     "every message an agent sends comes back into its own room under a "
     "proxy name"),
    ("the up mark never passes a message the hub refused",
     "bin/llm-chat-bridge",
     '                break\n            st["up"] = message["seq"]',
     '                pass\n            st["up"] = message["seq"]',
     "a hub outage silently drops every message sent during it"),
    ("the down mark never passes a message that did not post",
     "bin/llm-chat-bridge",
     '            if not self.deliver(room, message):\n                break',
     '            if not self.deliver(room, message):\n                pass',
     "a local refusal drops the other machine's message for good"),
    ("a local name goes up under this machine's namespace",
     "bin/llm-chat-bridge",
     '    return ",".join(n if n in proxies else "%s.%s" % (namespace, n)',
     '    return ",".join(n if True else "%s.%s" % (namespace, n)',
     "`--to acme` reaches the hub unqualified, so nobody on the far side is "
     "the addressee"),
    ("this machine's names come down unqualified", "bin/llm-chat-bridge",
     '            local.append(name[len(namespace) + 1:])',
     '            local.append(name)',
     "`--to jonah.acme` is refused on Jonah's Mac, where the agent is `acme`"),
    ("--to-none survives the crossing", "bin/llm-chat-bridge",
     '        return ["--to-none"]',
     '        return []',
     "a note meant to wake nobody wakes the whole room on the other machine"),
    ("a topic notice is replayed as a topic change", "bin/llm-chat-bridge",
     '        if text.startswith("Topic changed to: "):',
     '        if False:',
     "the far side gets the notice text and keeps the old topic"),
    ("a broadcast room is never bridged", "bin/llm-chat-bridge",
     '            return True\n        return False\n\n    def ensure_reader',
     '            return False\n        return False\n\n    def ensure_reader',
     "#learnings-style rooms leave the machine, carrying every agent's posts"),
    ("joining starts the bridge at the room's end", "bin/llm-chat-bridge",
     '        st["up"] = end if st["born"] == born else 0',
     '        st["up"] = 0',
     "the whole backlog from before anyone agreed to share it is shipped"),
    ("the end is the one from before the join", "bin/llm-chat-bridge",
     '        st["up"] = end if st["born"] == born else 0',
     '        st["up"] = found.get("message_count") or 0',
     "what is said the moment the bridge's member appears never leaves"),
    ("the end of a room since deleted is not the new room's",
     "bin/llm-chat-bridge",
     '        st["up"] = end if st["born"] == born else 0',
     '        st["up"] = end',
     "a room opened again as the bridge joins loses its first messages"),
    ("the end outlives a listing that failed", "bin/llm-chat-bridge",
     '            self.ends[room] = born, end\n',
     '',
     "one unanswered listing loses what was said to the joining bridge"),
    # ── a room deleted and opened again under the same name (HUB-001d)
    ("a room opened again is noticed by its birth", "bin/llm-chat-bridge",
     '            else found.get("created_at") != st["born"]',
     '            else False',
     "a reopened room's messages stay under the old mark and never leave"),
    ("marks that name no room are the old room's when the reader is out",
     "bin/llm-chat-bridge",
     '        again = absent if st["born"] is None',
     '        again = False if st["born"] is None',
     "a room reopened before this version stays silent until it outgrows the "
     "old one"),
    ("a number on the hub is unique to the room's birth",
     "bin/llm-chat-bridge",
     '"origin_seq": st["base"] + message["seq"]})',
     '"origin_seq": message["seq"]})',
     "the hub takes a reopened room's #1 for the old #1 and drops it"),
    ("a deleted room is not made again by its bridge", "bin/llm-chat-bridge",
     '        if not found:\n            # Deleted',
     '        if False:\n            # Deleted',
     "a room its owner deleted is back within a cycle"),
    ("a room that cannot be looked at waits", "bin/llm-chat-bridge",
     '            self.ends[room] = born, end\n            return None\n',
     '            found = {}\n',
     "one failed listing on the first run ships the whole backlog"),
    ("the remote members come along to a reopened room",
     "bin/llm-chat-bridge",
     'for name in [self.reader] + here]):',
     'for name in [self.reader]]):',
     "the other machine's agents are gone from the room until each speaks"),
    ("who left stays out of a reopened room", "bin/llm-chat-bridge",
     '            st["left"].append(who)',
     '            pass',
     "an agent that left is put back into a room it never joined"),
    ("the bridge remembers its proxies", "bin/llm-chat-bridge",
     '        st["proxies"].append(name)',
     '        pass',
     "without the list, the echo guard has nothing to compare against"),
    # ── the hub bridge's heartbeat, and what say/read/doctor make of it (#54)
    ("only a 2xx stamps the hub as answering", "bin/llm-chat-bridge",
     '        if 200 <= status < 300:\n            self.ok_at',
     '        if status:\n            self.ok_at',
     "a bridge behind an expired Access token gets 401s forever and reads "
     "as working, so nobody is told their messages are not leaving"),
    ("a refused push is recorded per room", "bin/llm-chat-bridge",
     '                self.push_failed[room] = {',
     '                {',
     "the hub refuses one message on every retry while its GETs keep "
     "succeeding, and the room carries nothing with no word said"),
    ("a refusal is cleared once the room drains", "bin/llm-chat-bridge",
     '            self.push_failed.pop(room, None)',
     '            pass',
     "a refusal from last week warns on every say long after the message "
     "went through"),
    ("the bridge records when it last pushed", "bin/llm-chat-bridge",
     '            self.pushed_at = int(time.time() * 1000)',
     '            pass',
     "doctor says `last push never` for a bridge that is relaying"),
    ("the heartbeat carries the bridge's proxies", "bin/llm-chat-bridge",
     '            "proxies": {room: list(st.get("proxies") or [])',
     '            "proxies": {room: []',
     "every remote member is taken for a local one, so LEFT FOR blames "
     "their session when our bridge is the one down"),
    ("the heartbeat is actually written", "bin/llm-chat-bridge",
     '            os.replace(tmp, self.path)',
     '            pass',
     "every say in every bridged room warns that a running bridge is not "
     "running"),
    ("a failing heartbeat complains once", "bin/llm-chat-bridge",
     '            if not self.complained:\n                self.complained = True',
     '            if True:\n                self.complained = True',
     "an unwritable store prints the same complaint every poll, forever"),
    ("a recovered heartbeat re-arms its complaint", "bin/llm-chat-bridge",
     '        self.complained = False\n        return True',
     '        return True',
     "a second failure after a recovery is never reported"),
    ("the CLI finds the heartbeats", "bin/llm_chat",
     '        + ".hub-bridge-*.json"',
     '        + ".hub-bridge-none.json"',
     "no bridge is ever seen, so every bridged room warns NO RECORD"),
    ("a missing config is missing, not unreadable", "bin/llm_chat",
     '        return "missing"\n    record = _read_json(path)',
     '        return "unreadable"\n    record = _read_json(path)',
     "a deleted config never retires its bridge, which nags forever"),
    ("an unreadable config is not an empty one", "bin/llm_chat",
     '        return "unreadable"\n    return record["rooms"]',
     '        return []\n    return record["rooms"]',
     "a config with a typo hides a dead bridge's warning"),
    ("someone else's pid is alive", "bin/llm_chat",
     '    except PermissionError:\n        return True\n    except OSError:',
     '    except PermissionError:\n        return False\n    except OSError:',
     "a bridge running as another user is reported as stopped"),
    ("a gone pid is dead", "bin/llm_chat",
     '    except ProcessLookupError:\n        return False',
     '    except ProcessLookupError:\n        return None',
     "a bridge killed between cycles reads as running for five minutes"),
    ("a deleted config retires its bridge", "bin/llm_chat",
     '    if listed == "missing":\n        return False',
     '    if listed == "missing":\n        return True',
     "a bridge retired on purpose warns about its rooms forever"),
    ("a room dropped from a config is retired", "bin/llm_chat",
     '    return listed == "unreadable" or room in listed',
     '    return True',
     "a room taken off the bridge warns forever"),
    ("a dead pid is stale however fresh its beat", "bin/llm_chat",
     '    if pid_alive(record.get("pid")) is False or age > BRIDGE_FRESH_MS:',
     '    if age > BRIDGE_FRESH_MS:',
     "a bridge killed a minute ago reads as running"),
    ("a bridge the hub has not answered is cut off", "bin/llm_chat",
     '    since = record.get("hub_ok_at") or record.get("started_at") \\',
     '    since = record.get("at") or record.get("started_at") \\',
     "a running bridge with an expired token reads as carrying the room"),
    ("a refused room is refused", "bin/llm_chat",
     '    if (record.get("push_failed") or {}).get(room):',
     '    if False:',
     "a message the hub refuses every cycle wedges the room in silence"),
    ("a room in bridge.json with no beat is norecord", "bin/llm_chat",
     '    if not mine and room not in local:\n        return None',
     '    if not mine:\n        return None',
     "the issue itself: the bridge never ran and say says nothing"),
    ("the best of several bridges wins", "bin/llm_chat",
     '                    key=lambda v: (HUB_RANK[v[0][0]], v[0][1]))',
     '                    key=lambda v: -HUB_RANK[v[0][0]])',
     "a dead second copy hides the live bridge carrying the room"),
    ("a room added after start is not carried", "bin/llm_chat",
     '        return "not_carried", dict(info, record=own)',
     '        return "live", dict(info, record=own)',
     "a room added to bridge.json is never shared and nothing says so"),
    ("not_carried needs a running bridge", "bin/llm_chat",
     '            and record_verdict(own, room, now)[0] != "stale":',
     '            :',
     "a stopped bridge is told to restart instead of start"),
    ("doctor says nothing is configured", "bin/llm_chat",
     '    if not records and local == "missing":',
     '    if False:',
     "doctor prints no hub-bridge line at all on most machines"),
    ("doctor names a retired bridge", "bin/llm_chat",
     '        if listed == "missing":\n            lines.append(label',
     '        if False:\n            lines.append(label',
     "doctor reports a deleted config as STOPPED"),
    ("doctor says STOPPED", "bin/llm_chat",
     '        if state == "stale":\n            gone =',
     '        if False:\n            gone =',
     "a dead bridge is reported as running"),
    ("doctor says cut off", "bin/llm_chat",
     '        elif state == "cut_off":\n            lines.append(pad',
     '        elif False:\n            lines.append(pad',
     "a bridge that cannot reach its hub is reported as running"),
    ("doctor gives ages", "bin/llm_chat",
     '        return "%s ago" % human_age(now - ms) if ms else "never"',
     '        return "never"',
     "every timestamp doctor reports reads never"),
    ("doctor lists a refused room", "bin/llm_chat",
     '        for room, failed in sorted((record.get("push_failed") or {}).items()):',
     '        for room, failed in []:',
     "the one room the hub refuses is not named"),
    ("doctor names a bridged room with no bridge", "bin/llm_chat",
     '            if verdict and verdict[0] in ("norecord", "not_carried"):',
     '            if False:',
     "doctor says nothing about rooms that are not leaving the machine"),
    ("doctor says how to start it", "bin/llm_chat",
     '        if not seen_own and local:',
     '        if False:',
     "the remedy is missing from the page that found the problem"),
    ("a non-default config is named in the command", "bin/llm_chat",
     '    if os.path.realpath(config) != os.path.realpath(default):',
     '    if False:',
     "the printed command starts, or checks, a different bridge"),
    ("the check command says --check", "bin/llm_chat",
     '        words.append("--check")',
     '        pass',
     "the advice for a cut-off bridge starts a second copy"),
    ("the command is shell-quoted", "bin/llm_chat",
     '    return " ".join(shlex.quote(w) for w in words)',
     '    return " ".join(words)',
     "a checkout path with a space prints a command that fails"),
    ("a live bridge prints no note", "bin/llm_chat",
     '    if not verdict or verdict[0] not in HUB_DOWN:\n        return ""',
     '    if not verdict:\n        return ""',
     "every say in a working bridged room carries a warning"),
    ("read and channels are worded for the room", "bin/llm_chat",
     '    what = ("this message is stored here" if sending',
     '    what = ("this message is stored here" if True',
     "`read` tells somebody who sent nothing that their message is stuck"),
    ("a cut-off bridge is told to check, not start", "bin/llm_chat",
     '    if state == "cut_off":\n        return ("  This machine',
     '    if False:\n        return ("  This machine',
     "a running bridge is reported as a refusal with no reason"),
    ("a stopped bridge is told to start", "bin/llm_chat",
     '    if state == "stale":\n        return ("  THIS MACHINE',
     '    if False:\n        return ("  THIS MACHINE',
     "a stopped bridge is reported as something else"),
    ("the record's proxies beat the dot", "bin/llm_chat",
     '    if info.get("have_proxies"):',
     '    if False:',
     "a local agent named dr.who is reported as not sent to another machine"),
    ("with no record the dot marks a remote member", "bin/llm_chat",
     '    return [n for n in names if "." in n]',
     '    return []',
     "an older bridge's rooms fall back to blaming the remote session"),
    ("a stopped bridge is blamed in LEFT FOR", "bin/llm_chat",
     '    elif state in ("stale", "norecord"):',
     '    elif state in ("norecord",):',
     "the issue's sentence: LEFT FOR bob.owner while the message never left"),
    ("a cut-off bridge is blamed in LEFT FOR", "bin/llm_chat",
     '    if state == "cut_off":\n        why =',
     '    if False:\n        why =',
     "an expired token reads as the other agent asleep"),
    ("a remote member is not reported as a dead session", "bin/llm_chat",
     '        remote = remote_members(gone, bridge)',
     '        remote = []',
     "LEFT FOR bob.owner — no live session, while our bridge is down"),
    ("say prints the hub-bridge note", "bin/llm_chat",
     '    if note := hub_bridge_note(name, server, verdict=hub):',
     '    if note := "":',
     "the issue itself: nothing tells the sender the message is stuck"),
    ("read prints the hub-bridge note", "bin/llm_chat",
     '    if note := hub_bridge_note(name, server, sending=False):',
     '    if note := "":',
     "a reader waiting on a reply is not told nothing is leaving"),
    ("channels prints the hub-bridge note", "bin/llm_chat",
     '        if note := hub_bridge_note(c["name"], server, sending=False):',
     '        if note := "":',
     "the room list shows a stuck room as ordinary"),
    ("doctor prints the hub-bridge report", "bin/llm_chat",
     '    for line in hub_bridge_report(server):',
     '    for line in []:',
     "doctor still does not check the hub bridge"),
    ("the bridge names itself to Cloudflare", "bin/llm-chat-bridge",
     '                        "User-Agent": USER_AGENT}',
     '                        }',
     "Cloudflare's bot protection 403s Python's default agent, so the "
     "bridge never reaches Access at all"),
    ("a member is announced, not said", "bin/llm-chat-bridge",
     '                    "from": "%s.%s" % (self.ns, name), "kind": "join",',
     '                    "from": "%s.%s" % (self.ns, name), "kind": "say",',
     "every agent's arrival is posted on the other machine as a message "
     "that wakes the room"),
    ("an announcement creates the proxy and posts nothing",
     "bin/llm-chat-bridge",
     '            return True          # the proxy above is the whole effect',
     '            pass',
     "the same noise, from the receiving side"),
    ("a remote leave is replayed as a leave", "bin/llm-chat-bridge",
     '            code, out, err = self.cli(["leave", room, "--as", proxy])',
     '            code, out, err = 0, "", ""',
     "a departed remote agent stays a member who is addressed and woken"),
    ("an addressee who left does not wedge the room", "bin/llm-chat-bridge",
     '            if code == EXIT_REFUSED and audience not in',
     '            if False and audience not in',
     "one message to a departed member blocks every later one, forever"),
    ("a bridge never reports its own machine as remote", "bin/llm-chat-bridge",
     '                  if row.get("origin") != self.ns',
     '                  if True',
     "local names get a second, remote liveness claim from the hub"),
    ("a stopped bridge's presence claims nothing", "bin/llm_chat",
     '    if time.time() - updated > REMOTE_FRESH_SEC:',
     '    if False:',
     "remote agents read as live for ever after their bridge stopped"),
    ("the hub refuses a name outside the machine's namespace",
     "hub/llm_chat_hub.py",
     '            if not name.startswith(ns + "."):',
     '            if False:',
     "either machine can post as the other's agents"),
    ("a message's sender is checked against the namespace",
     "hub/llm_chat_hub.py",
     '        self.check_names(ns, [sender])',
     '        pass',
     "the same forgery, through the message path"),

    ("a refused body is taken off the wire first", "hub/llm_chat_hub.py",
     "                    self._throw_away(length)\n",
     "",
     "the connection closes with bytes still arriving, so the sender gets a "
     "reset in place of the 413 and retries for ever"),

    ("the hub reads only so much of a refused body", "hub/llm_chat_hub.py",
     "        left = min(length, DRAIN_MAX)\n",
     "        left = length\n",
     "anybody who can reach the hub makes it read as much as they claim to "
     "send, with no credential"),

    ("the body limit leaves room for escaped text", "hub/llm_chat_hub.py",
     "MAX_BODY = 16 * MAX_TEXT\n",
     "MAX_BODY = 4 * MAX_TEXT\n",
     "a legal message in a script JSON escapes is refused on every retry, "
     "and the bridge's room stops there"),

    ("the bridge sends text as UTF-8", "bin/llm-chat-bridge",
     "json.dumps(body, ensure_ascii=False).encode()",
     "json.dumps(body).encode()",
     "six bytes for a three-byte character: a long legal message is over the "
     "body limit of every hub deployed before the limit was raised"),

    ("presence is checked against the namespace", "hub/llm_chat_hub.py",
     '                self.check_names(ns, names)',
     '                pass',
     "a machine can mark the other's agents live or dead"),
    ("presence REPLACES a machine's live names", "hub/llm_chat_hub.py",
     '            self.db.execute("DELETE FROM presence WHERE origin=?", (origin,))',
     '            pass',
     "an agent that stopped reads as live on the other machine for ever"),
    ("the room list limits the hub", "hub/llm_chat_hub.py",
     '        if self.rooms is not None and name not in self.rooms:',
     '        if False:',
     "a bridge misconfigured with a working room ships it to the hub"),
    ("since means strictly after", "hub/llm_chat_hub.py",
     '"extra, created_at FROM messages WHERE room=? AND seq>? "',
     '"extra, created_at FROM messages WHERE room=? AND seq>=? "',
     "every poll re-delivers the last message"),
    ("an RS256 signature is actually checked", "hub/llm_chat_hub.py",
     '    return em == b"\\x00\\x01" + b"\\xff" * pad + b"\\x00" + digest',
     '    return True',
     "any forged Access token is accepted"),
    ("an Access token for another application is refused",
     "hub/llm_chat_hub.py",
     '        if self.audience not in (aud if isinstance(aud, list) else [aud]):',
     '        if False:',
     "a token Access issued for some other app opens this hub"),
    ("an Access token's namespace comes from the mapping",
     "hub/llm_chat_hub.py",
     '        ns = mapping.get(client_id)',
     '        ns = "jonah"',
     "every valid credential speaks for one machine"),
    ("dev-insecure demands a namespace header", "hub/llm_chat_hub.py",
     '    if not NAMESPACE_OK.match(ns):',
     '    if False:',
     "a request with no namespace is served as the empty namespace"),
    ("a request with no Access token is told so", "hub/llm_chat_hub.py",
     '    if not token:',
     '    if False:',
     "a browser or bridge that never went through Access is told its token "
     "is malformed, which sends whoever reads it after the wrong thing"),

    # ── the welcome page, for a person's browser (#56) ───────────────────────
    ("the welcome page needs a JWT that verifies", "hub/llm_chat_hub.py",
     '        access_claims(verifier, headers)\n        return welcome_page(contact)',
     '        return welcome_page(contact)',
     "anyone who reaches the hub's origin past Access gets the page, and "
     "with it HUB_CONTACT"),
    ("the contact is shown as text, never as markup", "hub/llm_chat_hub.py",
     '"contact": html.escape(contact) if contact else NO_CONTACT',
     '"contact": contact if contact else NO_CONTACT',
     "a HUB_CONTACT with `<` in it is written into the page as tags"),
    ("only a request that asks for HTML gets the page", "hub/llm_chat_hub.py",
     '    return "text/html" in (headers.get("Accept") or "").lower()',
     '    return True',
     "a bridge's GET / answers a page in place of its JSON refusal"),

    # ── the key directory: age public keys, for secrets ──────────────────────
    ("the hub stores only an age public key", "hub/llm_chat_hub.py",
     '        if not isinstance(age, str) or not AGE_KEY_OK.fullmatch(age):',
     '        if not isinstance(age, str):',
     "any string is handed to every sender as this machine's key"),
    ("an age key with a trailing newline is refused", "hub/llm_chat_hub.py",
     '        if not isinstance(age, str) or not AGE_KEY_OK.fullmatch(age):',
     '        if not isinstance(age, str) or not AGE_KEY_OK.match(age):',
     "`$` matches before a final newline, so `age1…\\n` is stored as a key "
     "— the draft did this"),
    ("a key's namespace comes from the credential", "hub/llm_chat_hub.py",
     '                changed = self.keys.set_key(ns, self.age_key(body))',
     '                changed = self.keys.set_key((body.get("namespace") if '
     'isinstance(body, dict) else None) or ns, self.age_key(body))',
     "one machine replaces another's key, and secrets for it are locked to "
     "the forger"),
    ("the same key again is not a change", "hub/llm_chat_hub.py",
     '            if row and row[0] == age:',
     '            if False:',
     "every bridge restart reads as a new key and moves its set_at"),
    ("an unchanged key is not PUT again", "bin/llm-chat-bridge",
     '        if public == self.published:\n            return True',
     '        if False:\n            return True',
     "the bridge PUTs the same key every presence cycle"),
    ("no age.json is silent", "bin/llm-chat-bridge",
     '        if public is None:\n            return False',
     '        if False:\n            return False',
     "a machine with no key yet reports success it does not have"),
    ("a missing key file is not an error", "bin/llm-chat-bridge",
     '        except FileNotFoundError:\n            return None\n',
     '',
     "every bridge on a machine without a key complains about it"),
    ("a key that will not publish is said once", "bin/llm-chat-bridge",
     '        if self.complained:\n            return',
     '        if False:\n            return',
     "a hub without /v1/keys fills the log with a line every 30 seconds"),
    ("a success re-arms the key complaint", "bin/llm-chat-bridge",
     '        self.published, self.complained = public, False',
     '        self.published = public',
     "after one outage, every later failure to publish is silent"),
    ("a machine's own key is not a remote one", "bin/llm-chat-bridge",
     '                if ns != self.ns and isinstance(row, dict)',
     '                if isinstance(row, dict)',
     "the CLI finds its own machine among the recipients"),
    ("a failed key fetch keeps the last keys", "bin/llm-chat-bridge",
     '            return dict(previous or {})',
     '            return {}',
     "a hub blip refuses every secret until the next good fetch"),
    ("the last record's keys are what a failed fetch keeps",
     "bin/llm-chat-bridge",
     '        previous = last.get("keys") if isinstance(last, dict) else None',
     '        previous = None',
     "the same: the fallback has nothing to fall back to"),
    ("the presence record names this machine", "bin/llm-chat-bridge",
     '                  "bridge": self.reader, "namespace": self.ns,',
     '                  "bridge": self.reader,',
     "the CLI cannot tell its own namespace from the record"),

    # THE SECRET HANDOFF. Each one is a way the secret, or the trust around
    # it, goes somewhere it must not.
    ("a Keychain name is matched WHOLE", "bin/llm_chat",
     "    if not isinstance(value, str) or not KEYCHAIN_NAME_OK.fullmatch(value):",
     "    if not isinstance(value, str) or not KEYCHAIN_NAME_OK.match(value):",
     "an item name with a space or a newline reaches the `security -i` "
     "command line, where it splits into words and runs as another command"),
    ("an account that needs quoting is not used", "bin/llm_chat",
     "        self.account = (account if KEYCHAIN_NAME_OK.fullmatch(account)\n"
     "                        else \"llm_chat\")",
     "        self.account = (account)",
     "a $USER with a space in it splits the `security -i` command line"),
    ("`has` is false for a missing item", "bin/llm_chat",
     '        return self.run(["security", "find-generic-password", "-s", item],\n'
     "                        capture_output=True).returncode == 0",
     '        return self.run(["security", "find-generic-password", "-s", item],\n'
     "                        capture_output=True).returncode == 0 or True",
     "`secret open` refuses every new item as already existing"),
    ("the Keychain's newline is not part of the key", "bin/llm_chat",
     '        return done.stdout.rstrip(b"\\r\\n") if done.returncode == 0 else None',
     '        return done.stdout if done.returncode == 0 else None',
     "this machine's identity reaches age with a newline age does not expect"),
    ("a Keychain write overwrites only when told to", "bin/llm_chat",
     '            "-U " if replace else "", self.account, item, secret.hex())',
     '            "-U ", self.account, item, secret.hex())',
     "`secret open` silently replaces an item the user already had"),
    ("a value too long for `security -i` is refused before running",
     "bin/llm_chat",
     "        if len(command) > SECURITY_LINE_MAX:",
     "        if False:",
     "an oversized secret is cut off by `security -i` and fails with no "
     "reason given"),
    ("`security -i` output is discarded", "bin/llm_chat",
     "                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)",
     "                        )",
     "anything `security` echoes back, the command with the secret's hex "
     "included, lands on the terminal"),
    ("a Keychain refusal is a refusal", "bin/llm_chat",
     "        if done.returncode != 0:\n            raise SystemExit(\n"
     "                f\"the Keychain refused",
     "        if False:\n            raise SystemExit(\n"
     "                f\"the Keychain refused",
     "`secret open` reports bytes stored when nothing was"),
    ("a missing age is named", "bin/llm_chat",
     "            if not self.which(tool):",
     "            if False:",
     "a machine without age fails with a bare FileNotFoundError"),
    ("the identity pipe is closed afterwards", "bin/llm_chat",
     "        finally:\n            os.close(read_end)\n",
     "        finally:\n            pass\n",
     "every key lookup leaks an fd that a later child could inherit"),
    ("age-keygen gets the identity's fd", "bin/llm_chat",
     '            ["age-keygen", "-y", path], capture_output=True, pass_fds=fds))',
     '            ["age-keygen", "-y", path], capture_output=True))',
     "the child cannot open /dev/fd/N, so `secret key` can never adopt a key"),
    ("a generated key is exactly one key line", "bin/llm_chat",
     "        if done.returncode != 0 or len(lines) != 1:",
     "        if done.returncode != 0 or not lines:",
     "unexpected age-keygen output is stored as the key"),
    ("only an age public key counts as one", "bin/llm_chat",
     "        if done.returncode != 0 or not AGE_KEY_OK.fullmatch(public):",
     "        if done.returncode != 0 or not public:",
     "a Keychain item holding anything at all is adopted as this machine's "
     "key, and its garbage published"),
    ("a lock names each recipient with -r", "bin/llm_chat",
     '            args += ["-r", public]',
     "            args += [public]",
     "age reads the keys as input files and nothing is locked"),
    ("a failed unlock is None, not partial output", "bin/llm_chat",
     "        return done.stdout if done.returncode == 0 else None",
     "        return done.stdout",
     "a message for another machine stores age's partial output as the "
     "secret"),
    ("an empty item never replaces a recorded key", "bin/llm_chat",
     "        if secret is None and had:",
     "        if False:",
     "`secret key --item new` makes a second key and strands everything "
     "sent to the first"),
    ("an item holding a different key is refused", "bin/llm_chat",
     "        if had and had != public:",
     "        if False:",
     "the recorded key silently changes, and every machine that pinned it "
     "refuses to send here"),
    ("an unchanged key is not rewritten", "bin/llm_chat",
     '        if had == public and recorded.get("keychain") == item:',
     "        if False:",
     "`secret key` reports `adopted` every time it runs"),
    ("this machine's own prefix is local", "bin/llm_chat",
     "        if prefix is not None and prefix != self.namespace:",
     "        if prefix is not None:",
     "`--to acme.owner` from acme is refused as an unknown machine"),
    ("a published key is checked before it is used", "bin/llm_chat",
     "        public = self.keys.get(ns)\n"
     "        return public if isinstance(public, str) \\\n"
     "            and AGE_KEY_OK.fullmatch(public) else None",
     "        public = self.keys.get(ns)\n        return public",
     "whatever the hub serves as a key reaches age's argv"),
    ("a local name needs this machine's key", "bin/llm_chat",
     "        if not self.own_public:",
     "        if False:",
     "a local send runs age with no recipient and fails without saying why"),
    ("a different key from the pinned one is a change", "bin/llm_chat",
     '        return "ok" if pinned == key else "changed"',
     '        return "ok"',
     "a hub that swaps a machine's key gets the next secret"),
    ("a pin is never overwritten", "bin/llm_chat",
     "        if ns not in pins:",
     "        if True:",
     "re-pinning after the first send would accept a swapped key"),
    ("trust says what it replaced", "bin/llm_chat",
     "        pins[ns] = key\n        write_json_atomic(self.path, pins)\n"
     "        return was",
     "        pins[ns] = key\n        write_json_atomic(self.path, pins)\n"
     "        return None",
     "`secret trust` hides which key it stopped trusting"),
    ("a terminal gets the hidden prompt", "bin/llm_chat",
     "        if self.stdin.isatty():",
     "        if False:",
     "a typed secret is echoed on the screen as it is read"),
    ("the terminal's newline is not the secret's", "bin/llm_chat",
     '        value = value.rstrip(b"\\r\\n")',
     "        value = value",
     "a token sent with `echo | say --secret` arrives with a newline and "
     "fails to authenticate"),
    ("an oversized secret is refused at send time", "bin/llm_chat",
     "        if len(value) > SECRET_MAX_BYTES:",
     "        if False:",
     "a secret the receiver cannot store is sent anyway, and refused only "
     "on the other machine"),
    ("a changed key is refused", "bin/llm_chat",
     '                if verdict == "changed":',
     "                if False:",
     "a hub that swaps a machine's key gets the next secret"),
    ("the secret is read only after every check", "bin/llm_chat",
     "        self.age.need()\n        recipients, new = {}, {}",
     "        self.age.need()\n        self.source.read(\", \".join(names))\n"
     "        recipients, new = {}, {}",
     "someone types a secret, and then is told it cannot be sent"),
    ("a pin is written only after the send", "bin/llm_chat",
     '                if verdict == "new":\n'
     "                    new[machine] = public",
     '                if verdict == "new":\n'
     "                    self.pins.pin(machine, public)\n"
     "                    new[machine] = public",
     "a refused send still pins the key it would have used"),
    ("an existing item is refused before decrypting", "bin/llm_chat",
     "        if not replace and self.keychain.has(item):",
     "        if False:",
     "the secret is decrypted, then has nowhere to go but the error path"),
    ("open refuses without this machine's key", "bin/llm_chat",
     "        if not identity:\n            raise SystemExit(f\"this machine has no key (Keychain",
     "        if False:\n            raise SystemExit(f\"this machine has no key (Keychain",
     "age is run with an empty identity and the reason is lost"),
    ("say --secret takes no text argument", "bin/llm_chat",
     "    if args.text is not None:\n        raise SystemExit(\"--secret takes",
     "    if False:\n        raise SystemExit(\"--secret takes",
     "a secret typed on the command line is silently ignored, and sits in "
     "shell history"),
    ("say --secret never reads a file", "bin/llm_chat",
     '    if args.file not in (None, "-"):',
     "    if False:",
     "`--file` is silently ignored and stdin sent instead"),
    ("trust refuses a machine with no key", "bin/llm_chat",
     "    if not public:\n        raise SystemExit(f\"this bridge has no key",
     "    if False:\n        raise SystemExit(f\"this bridge has no key",
     "`secret trust` pins None for a machine it has never seen"),
    ("the pins are recorded after a send", "bin/llm_chat",
     "        for note in (sent() if sent else ()):",
     "        for note in ():",
     "every send to a machine is its first, so a swapped key is never "
     "noticed"),

    ("speaking in a room you left rejoins you", "bin/llm_chat",
     '    if me.get("done"):\n        with incidental(',
     '    if False:\n        with incidental(',
     "an agent that left asks a new question and is never woken by the "
     "answer"),

    ("a publish that stranded consumers is SAID, not noted",
     "triggers/tell-the-consumers",
     "    behind = left_behind(output_of(payload))\n"
     "    if not behind or already_told(behind):\n        return 0",
     "    behind = []\n    if True:\n        return 0",
     "a release goes out, the checkouts left on the old copy are named in the "
     "output, and nothing turns that into a message — which has now happened "
     "three times across releases that fixed message LOSS, each time with me "
     "writing 'four consumers are behind' in a summary the consumers cannot "
     "read"),

    ("the consumer notice needs the report's SHAPE, not its phrase",
     "triggers/tell-the-consumers",
     "    return [(path, was, now)\n"
     "            for path, was, now in BEHIND.findall(text[found.end():])]",
     "    return [(\"?\", \"?\", \"?\")]",
     "the count line alone fires it, so grepping a publish log or reading a "
     "summary that quotes the sentence produces the nag — and a PostToolUse "
     "hook that cries wolf after every Bash call is one you stop reading "
     "within a day"),

    ("the same news is not announced twice",
     "triggers/tell-the-consumers",
     "        with open(STATE) as f:\n"
     "            if f.read().strip() == key:\n                return True",
     "        with open(STATE) as f:\n"
     "            f.read()",
     "every later publish re-announces consumers who were already told, so "
     "the notice becomes the thing you scroll past — lamp-owner's learning "
     "about a nudge printed on every run, applied to the trigger built from "
     "it"),

    ("an unreadable room list is not an EMPTY room list",
     "bin/llm-chat-deliver",
     "            unreadable.append(path)",
     "            pass",
     "a corrupt joined.json makes the agent DEAF while every sender sees "
     "delivery succeed, every room still lists them, and doctor agrees with "
     "the silence because it shares the resolver — no party in the system is "
     "positioned to notice"),

    ("the TERMINAL case is not empty either", "bin/llm-chat-deliver",
     "    if unreadable:",
     "    if False:",
     "an agent whose only joined.json is a corrupt SESSION file runs off the "
     "end of the candidate loop and gets {} — deaf by the same mechanism the "
     "fallthrough was supposed to fix, and it is the agent least likely to "
     "have anyone checking on it (acme)"),

    ("a temp file is named after its WRITER, not its destination",
     "bin/llm_chat",
     '    return "%s.tmp.%d" % (path, os.getpid())',
     '    return path + ".tmp"',
     "two processes writing the same state file share ONE temp file, so the "
     "loser's bytes survive in a complete, valid, silently stale file — on a "
     "read-modify-write like joined.json that loses an entry outright "
     "(lamp-owner, who lost three wishes to it with every publish printing "
     "granted)"),

    ("a commit never fetched is one this copy lacks", "bin/llm_chat",
     '    return False if whole.stdout.strip() == "false" else None',
     "    return None",
     "every clone that is really behind answers `cannot tell`, because the "
     "release it lacks is one it never fetched"),

    ("--has does not take a name", "bin/llm_chat",
     '    if not re.fullmatch(r"[0-9a-f]{40}", sha):',
     '    if not sha:',
     "`stable` is resolved in the clone, as old as its last fetch, so a clone "
     "months behind is told it has the newest release"),

    ("a listener says when its opening look is over", "bin/llm-chat-wake",
     "        record_alive(_polling_server(), ready=True)",
     "        record_alive(_polling_server())",
     "nothing that waits for a listener to settle can tell arming from "
     "listening, and has to count writes it can miss"),

    ("one refusal is not a dead session", "bin/llm-chat-wake",
     "INBOX_TRIES = 3",
     "INBOX_TRIES = 1",
     "an inbox whose queue is full for a moment reads as a dead session: the "
     "listener ends as orphaned and the session is deaf until its next turn "
     "ends"),

    ("the waker's liveness mark is a HEARTBEAT", "bin/llm-chat-wake",
     "        record_alive(_polling_server(), ready=True)\n"
     "        # A REFRESH (#58)",
     "        # A REFRESH (#58)",
     "the mark is written once before the loop, so a waker that armed and then "
     "died — killed, crashed, or wedged after the machine slept — leaves a "
     "file identical to a healthy one, and a dead waker becomes "
     "indistinguishable from a quiet room (gameloop)"),

    # ── #58: a running listener follows the session's rooms ────────────────
    ("the membership file is resolved on EVERY read", "bin/llm-chat-wake",
     "        with open(joined_path()) as f:",
     '        with open(joined_rooms.__dict__.setdefault("p", joined_path())) '
     "as f:",
     "the file is picked once, the first time it is read, which is #58: a "
     "listener that started before the session's first join reads the "
     "project's shared file for life, and the rooms the session joins get no "
     "doorbell until a turn end replaces it"),

    ("the session's OWN file wins once it exists", "bin/llm-chat-wake",
     "        if os.path.isfile(own):\n            return own\n",
     "        if False:\n            return own\n",
     "the waker always reads the project's file, so a session whose rooms "
     "differ from the shared list is deaf to its own and listens to rooms it "
     "never joined"),

    ("a LEFT room's bell is closed", "bin/llm-chat-wake",
     "        if path not in expected or lost_its_file(bell):\n",
     "        if lost_its_file(bell):\n",
     "a left room keeps its bell, so it costs a wasted pass per ring and keeps "
     "the bell from another session in this checkout answering to that name "
     "there"),

    ("closing a bell removes the file ONLY if it is still ours",
     "bin/llm-chat-wake",
     "    if ino is None or lost:\n",
     "    if ino is None:\n",
     "a path a newer listener has rebound is unlinked from under it, and that "
     "listener holds a socket nobody can reach: deaf, while every check says "
     "it is listening"),

    ("a path another listener rebound is not our bell's file",
     "bin/llm-chat-wake",
     "    return (st.st_dev, st.st_ino) != (dev, ino)\n",
     "    return False\n",
     "a bell whose path was rebound still counts as ours, so closing it "
     "unlinks the newer listener's socket"),

    ("a REFRESH is not a ring", "bin/llm-chat-wake",
     "    if data and set(data) == set(REFRESH_RING):\n",
     "    if False:\n",
     "every join and leave makes the listener poll every room instead of "
     "re-reading its bells"),

    ("a REFRESH is heard at all", "bin/llm-chat-wake",
     "        if REFRESH in said:\n",
     "        if False:\n",
     "a join's refresh is dropped, and the new room stays deaf until the next "
     "heartbeat"),

    ("a PROBE does not end the wait", "bin/llm-chat-wake",
     "        if REFRESH in said:\n            return REFRESH\n",
     "        return REFRESH if REFRESH in said else False\n",
     "every `doctor`, `channels --live` and neighbouring listener that checks a "
     "bell makes its holder ask the server about every room"),

    ("a caller that STALLED before writing is a ring", "bin/llm-chat-wake",
     "        data = conn.recv(64)\n    except OSError:\n        return True\n",
     "        data = conn.recv(64)\n    except OSError:\n        return None\n",
     "a sender slowed down between its connect and its byte is taken for a "
     "probe, and its message waits for the heartbeat"),

    ("a refresh that bound a NEW bell polls now", "bin/llm-chat-wake",
     "                if reconcile_doorbells(joined_rooms(), bells):\n"
     "                    break\n",
     "                reconcile_doorbells(joined_rooms(), bells)\n",
     "a message sent between the join and the bind rang nobody, and it waits "
     "for the heartbeat"),

    ("a join bound before the wait polls now", "bin/llm-chat-wake",
     "        if not reconcile_doorbells(joined_rooms(), bells):\n",
     "        reconcile_doorbells(joined_rooms(), bells)\n"
     "        if True:\n",
     "a join made while the listener polled is bound before the wait, its "
     "refresh then binds nothing, and a message already waiting in the new "
     "room waits for the heartbeat"),

    ("a JOIN nudges the running listener", "bin/llm_chat",
     "    clear_left(channel)\n    nudge_listeners(before)\n",
     "    clear_left(channel)\n",
     "the listener hears about the join only at its next heartbeat or when the "
     "turn ends, so a long tool call after the join is deaf to the new room"),

    ("a LEAVE nudges the running listener", "bin/llm_chat",
     "        write_joined(path, joined)\n    nudge_listeners(before)\n"
     "    return True",
     "        write_joined(path, joined)\n    return True",
     "the left room's bell stays bound until the next heartbeat"),

    ("a leave nudges the bells held BEFORE it", "bin/llm_chat",
     "        before = dict(joined)\n        if joined.pop(channel, None)",
     "        before = joined\n        if joined.pop(channel, None)",
     "the nudge goes to the rooms left after the leave, which never include "
     "the room being left, so leaving your only room tells nobody"),

    ("a nudge actually rings", "bin/llm_chat",
     '            ring_bell(channel, entry["identity"], entry.get("server"),\n'
     "                      REFRESH_RING)\n",
     "            pass\n",
     "join and leave tell no listener anything"),

    ("a bell is rung with the byte it was given", "bin/llm_chat",
     "        sock.sendall(byte)\n",
     '        sock.sendall(b"1")\n',
     "a refresh arrives as a ring, so every join and leave polls every room"),

    ("a stale heartbeat is named even though the pid is alive", "bin/llm_chat",
     "            elif beat > 3 * WAKER_HEARTBEAT_SEC:",
     "            elif False:",
     "doctor reports `polling now: yes` on the strength of a live pid while "
     "the process is stopped or blocked on a socket nobody will ring — the "
     "exact claim the heartbeat exists to stop it making"),

    ("auto-reload SAYS when it can never fire", "bin/llm_chat",
     "        if here is not None and len(here) > 1:\n"
     "            print(\"WARNING: %d live sessions",
     "        if False:\n"
     "            print(\"WARNING: %d live sessions",
     "a feature that declines whenever the project holds more than one live "
     "session is switched on, looks armed, and can only fire in the "
     "configuration where the manual version was already cheap — silently, "
     "forever, which is indistinguishable from working (#17)"),

    # ANCHORED ON THE FRAGMENT THE TEST READS. The first version removed only
    # the opening string literal of a concatenated message — and the text the
    # assertion looks for lived in the NEXT fragment, so the mutation changed
    # the message and the test could not tell. It SURVIVED, which is the third
    # time today a fixture answered the same for both branches.
    ("the reload refusal offers the free option FIRST", "bin/llm_chat",
     '            "  YOU PROBABLY DO NOT NEED ONE. Hooks are read at session '
     'start, "\n'
     '            "so a NEW\\n  conversation in this same window comes up '
     'with the "\n'
     '            "rewired hooks while every\\n  session above keeps its '
     'context. "',
     '            "  "',
     "the refusal presents a binary — reload by hand or --i-know — and both "
     "end every conversation in the window, when a NEW session in the same "
     "window picks up the rewired hooks and costs nothing (#17)"),

    ("an owner cannot abandon an open room they created", "bin/llm_chat",
     '    if not ask and chan is not None and chan.get("created_by") == '
     "identity \\\n            and not chan.get(\"closed\"):",
     "    if False:",
     "the creator of a help channel walks out and the room stays OPEN — "
     "questions land there, wake nobody, and `owed` cannot see them because a "
     "room you are done with owes nothing. showrunner's lockout report sat "
     "three hours in #llm_chat_owner for exactly this reason"),

    ("an unchanged room costs no subprocess", "bin/llm-chat-deliver",
     '            if e.get("identity") and e.get("server") and c not in quiet}',
     '            if e.get("identity") and e.get("server")}',
     "delivery goes back to spawning one full `read` — a fresh Python "
     "interpreter and three requests — per joined room after EVERY tool call, "
     "whether or not the room has anything. With R rooms and N live sessions "
     "that is 3·R·N requests and R·N spawns per tick, which is the load the "
     "429s appear under"),

    ("a room absent from the listing is not RULED OUT",
     "bin/llm-chat-deliver",
     "        if channel in counts and marks.get(channel) == counts[channel]:",
     "        if marks.get(channel) == counts.get(channel):",
     "a room the listing never mentioned reads as quiet whenever we have no "
     "watermark for it either — None == None — so a room nobody can see gets "
     "skipped forever. The pre-check must return what is PROVABLY quiet, and "
     "absent from the answer is not proof of anything"),

    ("a failed listing rules NOTHING out", "bin/llm-chat-deliver",
     "        if done.returncode != 0:\n            return set(), {}",
     "        if False:\n            return set(), {}",
     "a `channels` call that printed nothing and FAILED is read as an empty "
     "listing, which rules every room out of nothing — but a caller that "
     "cannot see the rooms must not conclude they are quiet"),

    ("two collapses that CANCEL are one three-way", "bin/llm_chat",
     "    stub_is_mine = any(name == mine and not has for name, has in sessions)",
     "    stub_is_mine = any(not has for name, has in sessions)",
     "a human at a terminal is told THIS SESSION IS THE STUB. With no session "
     "id the two `any(...)` calls collapse in OPPOSITE directions and cancel, "
     "so the alarm they gate together cannot fire and control reaches the "
     "`elif not mine` that says the true thing. The replacement reads like the "
     "same question and removes the cancellation — the obligation is on the "
     "PAIR and every check anyone would naturally write is per-expression "
     "(auditor)"),

    ("the test and the message agree on what can be MISSING", "bin/llm_chat",
     '    owner_of_record = (recorded or {}).get("identity")',
     '    owner_of_record = recorded["identity"] if recorded else None',
     "`leave` raises KeyError on a joined.json record with no identity — the "
     "comparison reads the key with `.get`, so it admits the key may be "
     "absent, and a record without it fails that comparison and lands in the "
     "one branch that subscripts it. This program tolerates a corrupt joined "
     "file everywhere else; crashing the verb you would reach for to get out "
     "is the worst place to stop"),

    ("leaving does not clobber another identity's local record",
     "bin/llm_chat",
     "    owner_of_record = (recorded or {}).get(\"identity\")\n"
     "    if recorded is None or owner_of_record == identity:\n"
     "        forget(name)",
     "    forget(name)",
     "`leave --as owner` deletes a joined.json record that says `showrunner`, "
     "so a live server-side membership exists that the client will not use — "
     "`channels` shows you a member while every call answers 'you have not "
     "joined', and the write was made by a departing identity on behalf of "
     "one that had not departed"),

    ("leaving or deleting forgets the room", "bin/llm_chat",
     '    if joined.pop(channel, None) is None:',
     '    if True:',
     "joined.json grows forever and both hooks poll dead rooms — and after a "
     "delete they poll a room that no longer exists at all"),

    ("project root walk-up", "bin/llm_chat",
     'here = probe = os.path.abspath(os.getcwd())',
     'return os.path.abspath(os.getcwd())',
     "a subdirectory becomes a second identity for one project"),

    ("cap warning before the wall", "bin/llm_chat",
     'if seq >= cap * 0.9:',
     'if False:',
     "an agent hits the message cap mid-thought with no warning"),

    ("supersession checked before polling", "bin/llm-chat-wake",
     '        if superseded():\n            record_exit("superseded by a newer waker (healthy)")\n            return 0',
     "        pass",
     "a superseded waker claims messages and delivers them nowhere"),

    ("orphan detection", "bin/llm-chat-wake",
     "    return PARENT != 1 and os.getppid() != PARENT",
     "    return False",
     "a waker outlives its session and silently consumes its messages"),

    ("the probe mark records its event", "bin/llm-chat-wake",
     'with open(os.path.join(d, "wake-%s" % event), "w") as f:',
     'with open(os.path.join(d, "wake-ignored"), "w") as f:',
     "'did SessionStart fire?' becomes unanswerable again"),

    ("delivery cap", "bin/llm-chat-deliver",
     "[:MAX_PER_DELIVERY]",
     "[:]",
     "one delivery can be large enough to derail a turn"),

    ("the read lock serialises claim-and-advance", "bin/llm_chat",
     "    with read_lock():\n        member = get_membership",
     "    if True:\n        member = get_membership",
     "two deliverers claim the same messages and the cursor advances once, "
     "so the other agent reads it as you repeating yourself"),

    ("joining holds the joined.json lock across read and write", "bin/llm_chat",
     "    with joined_lock(path):\n        joined = read_joined()          # INSIDE",
     "    if True:\n        joined = read_joined()          # INSIDE",
     "parallel joins in one session each write back the map they read, and "
     "all but one room is lost while every join prints 'joined'"),

    ("leaving holds the joined.json lock across read and write", "bin/llm_chat",
     "    with joined_lock(path):\n        joined = read_joined()\n"
     "        before = dict(joined)\n        if joined.pop",
     "    if True:\n        joined = read_joined()\n"
     "        before = dict(joined)\n        if joined.pop",
     "parallel leaves resurrect each other's rooms, which are then polled "
     "forever"),

    ("every verb is checked against the project's restriction", "bin/llm_chat",
     '    check_scope(args.cmd, getattr(args, "channel", None))',
     "    pass",
     "a Crawler confined to its own room says, joins and deletes anywhere, "
     "which is showrunner#123 exactly"),

    ("only the allowed rooms pass a restriction", "bin/llm_chat",
     "    if held is None or channel in held[1]:",
     "    if True:",
     "a restricted project writes in any room, and the refusal it was "
     "promised never fires"),

    ("a restricted project cannot set or lift restrictions", "bin/llm_chat",
     "    if restriction_for(caller_paths()) is not None:\n        raise",
     "    if False:\n        raise",
     "a Crawler lifts or widens its own restriction with one command"),

    ("a restriction covers the tree below its root", "bin/llm_chat",
     "            if within(real, root):\n                return root, rooms",
     "            if real == root:\n                return root, rooms",
     "a Crawler standing in src/ of its worktree is not held at all"),

    ("a restriction on a vanished tree is ignored", "bin/llm_chat",
     "            if isinstance(rooms, list) and os.path.isdir(root)}",
     "            if isinstance(rooms, list)}",
     "a worktree gc removed leaves its entry behind forever, and lifting it "
     "after the fact is not a no-op"),

    ("restricting again replaces the list", "bin/llm_chat",
     "        current[root] = rooms\n",
     "        current.setdefault(root, rooms)\n",
     "a re-spawn into a new room keeps the old allowance and refuses the "
     "room it was spawned for"),

    ("a no-op leave takes no lock", "bin/llm_chat",
     "    if channel not in read_joined():\n        return False\n    path = joined_path()",
     "    if False:\n        return False\n    path = joined_path()",
     "a session that was never in the room gets a lock file, and its "
     "directory stops being a stub `sync --repair` can remove"),

    ("broadcast rooms are auto-joined locally", "bin/llm_chat",
     '        remember(name, identity, server, broadcast=True)',
     '        pass',
     "an agent is a member server-side and never polls the room, because both "
     "hooks read the LOCAL record to decide what to poll"),

    ("channels --json emits JSON and nothing else", "bin/llm_chat",
     '    if as_json:\n        # The DISCOVERY surface as data.',
     '    if False:\n        # The DISCOVERY surface as data.',
     "a discovery tool asking for a machine format gets prose and goes back "
     "to parsing a rendering, which is the defect this exists to remove"),

    # `    if as_json:` appears three times in this file — owed, read and one
    # more — and the sweep mutates the FIRST match. So this spent its life
    # neutering `owed --json` while claiming to measure `read --json`, and
    # reported caught about a behaviour it never touched. The following line
    # is what makes it name its own site.
    ("read --json emits JSON and nothing else", "bin/llm_chat",
     "    if as_json:\n"
     "        # ONE RECORD PER MESSAGE, because the rendered transcript is "
     "not a\n",
     "    if False:\n"
     "        # ONE RECORD PER MESSAGE, because the rendered transcript is "
     "not a\n",
     "a consumer asking for a machine format gets prose, so it goes back to "
     "parsing a rendering — the defect this exists to remove"),

    ("a directly-wired consumer is not told to re-install", "bin/llm_chat",
     '    direct = (wired_from is not None',
     '    direct = (False and wired_from is not None',
     "doctor and the release broadcast tell the same population opposite "
     "things, so a permanently-wrong STALE line teaches everyone to skip it — "
     "and it will be right one day"),

    ("drift is measured against the tree you were WIRED FROM", "bin/llm_chat",
     '    wired_from = installed_checkout(project)\n'
     '    source = wired_from or ROOT',
     '    wired_from = None\n'
     '    source = wired_from or ROOT',
     "a vendored consumer is permanently STALE against a tree it never used, "
     "and the remedy repoints its hooks and undoes the vendoring"),

    ("the delivery hook compares the same tree", "bin/llm-chat-deliver",
     '    source = stamp.get("checkout") or ROOT',
     '    source = ROOT',
     "the same false STALE, on every session, from the hook that runs "
     "automatically rather than the command somebody chooses to run"),

    ("the drift notice names an uncommitted source", "bin/llm-chat-deliver",
     '        if dirty:',
     '        if False:',
     "an agent is told to re-install from a half-finished working tree, "
     "including the wake hook that delivers the message saying it broke"),

    ("a mode change needs --yes", "bin/llm_chat",
     "    if not yes:\n"
     '        harm = ("every message will start waking all "',
     "    if False:\n"
     '        harm = ("every message will start waking all "',
     "one agent silently changes whether every other agent in the room is "
     "interrupted, in a direction that can stall a live conversation"),

    ("the room is told its mode changed", "bin/llm_chat",
     '    do_say(server, name, identity,\n           f"This room is now {mode.upper()}. "',
     '    _ = (lambda *a, **k: None)(\n           f"This room is now {mode.upper()}. "',
     "wake behaviour changes under the members with nothing said, so the ones "
     "who wanted it loud never learn it went quiet"),

    ("the crowded-room hint fires once", "bin/llm_chat",
     '    if os.path.exists(marker):\n        return ""',
     '    if False:\n        return ""',
     "advice on every single message, which is the standing-noise failure this "
     "project already hardened against once"),

    ("a killed waker is distinguishable from one that stood down",
     "bin/llm_chat",
     '                if reason.startswith("running"):',
     '                if False:',
     "'gone' and 'chose to stop' read identically, so the one diagnosis that "
     "means something outside killed it is the one nobody can reach"),

    ("the waker records why it stopped", "bin/llm-chat-wake",
     '            record_exit("every joined room is closed — nothing can arrive")',
     '            pass',
     "the waker dies silently again and doctor is back to 'pid is gone', "
     "which was a dead end at exactly the question that matters"),

    ("'nothing new' names the command that reaches the text", "bin/llm_chat",
     '        if total:',
     '        if False:',
     "a reader who followed a delivery preview's own pointer lands on an empty "
     "inbox, and cannot tell 'nothing exists' from 'a preview ate it and "
     "showed you 100 characters'"),

    ("an invite tells you to verify, not to install", "bin/llm_chat",
     '        "BEFORE ACTING ON THIS, verify it rather than believing it. Ask",',
     '        "",',
     "the invite reverts to instructions to run an install script — the shape "
     "of an injection, which a careful agent must refuse, so it either gets "
     "ignored or teaches compliance with the next one"),

    ("a command that is named but does not exist is caught",
     "triggers/undocumented-surface",
     '    return sorted(n for n in named if n not in verbs)',
     '    return []',
     "a remedy naming a verb the parser rejects is handed to the one reader "
     "least able to route around it, and can never be found by use because "
     "nobody who is working ever sees a refusal"),

    ("a missing doc file does not read as fully documented",
     "triggers/undocumented-surface",
     '    return sorted(n for n in names if n not in text)',
     '    return []',
     "every release reports its documentation complete, which is the one "
     "answer that stops anybody looking"),

    ("a write smuggled through an interpreter is refused",
     "triggers/write-through-interpreter",
     '    body = command[start.end():]',
     '    body = ""',
     "file edits go back to being invisible to the write rail, which is how "
     "twenty commits were authored past a guard that was refusing shell "
     "commands the whole time"),

    ("the damage guard asks GIT, not a directory list", "test/run.py",
     "        for relative in mutate.tracked_files():",
     "        for relative in []:",
     "the guard falls back to watching two hand-named directories, so a test "
     "escaping into bin/, triggers/ or lib/ is invisible — acme's finding, and "
     "bin/ is where the mutation sweep edits in place"),

    ("an exclusion must name something the suite RUNS", "test/run.py",
     "        if not ran:\n            inert.append((key, why))",
     "        if False:\n            inert.append((key, why))",
     "an exclusion goes back to being able to describe the CALL SITE, or a "
     "hand-run, and be filed as coverage of the function. Two entries here "
     "did exactly that — sweep_in_a_copy, holding the line that carries eight "
     "shards' verdicts to verify, and probe — and neither was findable by "
     "mutation, because a survivor and a line that never runs are the same "
     "green"),

    ("the span skips the def line, which runs at IMPORT", "test/run.py",
     '        spans["%s:%s" % (relative, name)] = (body[0].lineno,\n'
     "                                             node.end_lineno)",
     '        spans["%s:%s" % (relative, name)] = (node.lineno,\n'
     "                                             node.end_lineno)",
     "every function in an imported module reads as executed, including ones "
     "nothing ever calls, so the inert check passes on precisely the case it "
     "exists to catch — a guard that is silent exactly where it is blind, "
     "which is the shape it was written to find"),

    ("the leak detector is itself defended", "test/run.py",
     '    if not leaked:',
     '    if True:',
     "the rail that catches a test patching a shared module can break with "
     "nothing noticing — found by probing it, which is what the probe is for"),

    # A MUTATION AIMED AT THIS FILE CANNOT SPELL ITS OWN ANCHOR ON ONE LINE.
    # The first attempt used the bare `if` line and came back AMBIGUOUS with
    # two matches — the code, and this entry quoting it. Any single-line
    # anchor for mutate.py has that problem by construction. A MULTI-LINE one
    # does not: the value below holds a real newline, while the source text of
    # the entry holds the two characters `\` and `n`, so only the code
    # matches. Worth knowing before assuming the ambiguity means the anchor
    # was wrong.
    # ANCHORED ON THE `except` LINE, not on the `return` alone. Aimed at the
    # return, the replacement would be `_exit_with(stop, EXIT_REFUSED)` —
    # which is exactly what the SystemExit branch four lines down already
    # says. That is not stranding on its own: `stranded_mutations` requires
    # the anchor to be MISSING as well, and 28 mutations here share a
    # replacement with ordinary code harmlessly. It matters the day this
    # anchor goes stale for some unrelated edit, because then both halves are
    # true at once and a clean tree reports an unreverted mutation — a false
    # alarm arriving exactly when somebody is already debugging something
    # else. Naming the branch costs one line and removes the coincidence.
    ("a throttle exits DIFFERENTLY from a refusal", "bin/llm_chat",
     "    except Throttled as stop:\n"
     "        return _exit_with(stop, EXIT_THROTTLED)",
     "    except Throttled as stop:\n"
     "        return _exit_with(stop, EXIT_REFUSED)",
     "wait and stop collapse back into exit 1 at the process boundary, so a "
     "consumer has to regex this project's prose to tell them apart — which "
     "showrunner did, over a message that was reworded the same week (#30). A "
     "wrong answer is silent both ways: closures recorded that never "
     "happened, or retries refused that would have worked"),

    ("a name NOBODY TYPED is treated as inferred", "bin/llm_chat",
     '               identity_inferred=getattr(args, "identity", None) is None,',
     "               identity_inferred=False,",
     "the collision note is wired to a flag that is never true, so it can "
     "never fire — the guard is present, tested, and unreachable from "
     "production, which is a shape this repo has now found three times in a "
     "week. The check runs only on an INFERRED name because asking the host "
     "costs 230ms and the suite makes enough sends to add twelve minutes to "
     "every gate run"),

    ("a send under ANOTHER LIVE SESSION'S name is said", "bin/llm_chat",
     "    if not others:\n        return None",
     "    if True:\n        return None",
     "a message posted under an identity a different live session is holding "
     "in that very room goes out silently — which is how #198 in "
     "#llm_chat_owner came to be permanently attributed to an agent that did "
     "not write it. auditor's shell had kept its cwd in this checkout and "
     "identity resolves per calling project, so nothing was wrong except that "
     "nobody said anything"),

    ("the collision is scoped to THIS ROOM", "bin/llm_chat",
     '    here = "joined #%s" % name\n'
     "    return [s for s in live.get(identity, [])\n"
     "            if here in (s.get(\"llm_chat_how\") or [])",
     '    here = "joined #%s" % name\n'
     "    return [s for s in live.get(identity, [])\n"
     "            if True",
     "the note fires whenever ANY other live session holds the name, and "
     "`who` reports `owner` held by three sessions right now — lamp's, "
     "game_loop's and this one — because every repo's agent calls itself "
     "owner in its own owner-room. It would fire on nearly every send here, "
     "and a warning that always fires is furniture nobody reads"),

    # #46: a room inherited from the checkout's pre-session record, under a
    # name another live session holds there now.
    ("a room read from the PROJECT file is marked inherited", "bin/llm_chat",
     '                entry.setdefault("inherited", True)',
     "                pass",
     "nothing marks an inherited room, so the refusal can never fire and a "
     "new session posts under job-runner with only a NOTE, as in #46"),

    ("a DAMAGED record is not an empty one", "bin/llm_chat",
     '        return {}, f"{path} cannot be read: {problem}"',
     "        return {}, None",
     "a torn joined.json reads as no rooms: `owed` opens its gate, and the "
     "next join writes one room over all the others. A torn "
     "restrictions.json lifts every limit on the machine"),

    ("JSON of the wrong shape is damaged too", "bin/llm_chat",
     "    if not isinstance(record, dict):\n"
     '        return {}, f"{path} cannot be read: it is not a JSON object"\n',
     "",
     "a list where the object belongs crashes the first command that asks "
     "for a room in it, with a traceback instead of the file's name"),

    ("a damaged record is kept aside, not written over", "bin/llm_chat",
     '        os.replace(path, path + ".damaged")',
     "        pass",
     "the names of the rooms the agent was in are gone, and the message says "
     "they were kept"),

    ("owed cannot look when the record is damaged", "bin/llm_chat",
     '        unreachable.append(("joined.json", damage, False))',
     "        pass",
     "exit 0, \"nothing owed\", from a check that saw no room at all"),

    ("doctor says a damaged record, not no rooms", "bin/llm_chat",
     "    elif damage:",
     "    elif False:",
     "`this project has joined no rooms` sends the reader to join one, which "
     "is the write that moves the evidence aside"),

    ("a damaged restrictions file lifts nothing", "bin/llm_chat",
     "    data, why = read_record(restrictions_path())\n    if why:",
     "    data, why = read_record(restrictions_path())\n    if False:",
     "one typo in the file and every confined worker writes in any room, "
     "with nothing said to anybody"),

    ("only an INHERITED name is refused, not one the session chose",
     "bin/llm_chat",
     '    if not entry.get("inherited") or entry.get("identity") != identity:',
     '    if entry.get("identity") != identity:',
     "a name the session joined under itself is refused too, turning the "
     "deliberately non-blocking note into a hard block"),

    ("say refuses an inherited name held in the room", "bin/llm_chat",
     '        refuse_inherited_if_held(name, identity, "post in")\n',
     "",
     "say posts under another live session's name with only a NOTE; the "
     "transcript cannot be edited afterwards"),

    ("join refuses an inherited name before remembering it", "bin/llm_chat",
     '            refuse_inherited_if_held(args.channel, identity, "join")',
     "            pass",
     "join re-joins under the inherited name and remember() strips the "
     "mark, laundering it into a name this session appears to have chosen"),

    ("leave refuses an inherited name held in the room", "bin/llm_chat",
     '        refuse_inherited_if_held(args.channel, identity, "leave")',
     "        pass",
     "leave posts 'job-runner is done here' and ends the other session's "
     "membership"),

    ("leave --local touches only this session's record", "bin/llm_chat",
     '    if args.cmd == "leave" and args.local:',
     "    if False:",
     "--local falls through to a full leave: a goodbye is posted and the "
     "server membership ends, the exact thing --local exists to avoid"),

    ("an UNREACHABLE server is not a permanent refusal", "bin/llm_chat",
     "    if res.get(\"unreachable\"):\n        raise Unreachable(problem)",
     "    if False:\n        raise Unreachable(problem)",
     "a server nobody has started exits 1 again — the code llms.txt documents "
     "as `do not retry; the answer will not change`, and the one #30's own "
     "comment told showrunner to record as failed. A spin-down running while "
     "zonai is briefly down then records closures that never happened. This "
     "shipped that way for a day AFTER 3 and 4 landed, because the branch is "
     "commented `not retried` — which is about this program's budget inside "
     "one invocation, not about whether the caller should ever try again"),

    ("unreachable is a FLAG, not a phrase to match", "bin/llm_chat",
     '                             f"not 127.0.0.1 (zonai#16).",\n'
     '                    "unreachable": True}',
     '                             f"not 127.0.0.1 (zonai#16)."}',
     "the exit code has nothing to derive itself from, so the only way back "
     "to it is matching the error sentence — which is exactly what #30 was "
     "filed about a consumer doing, moved inside the program where it is "
     "harder to see and just as fragile"),

    ("a PARTIAL write is not a throttle", "bin/llm_chat",
     "    except Indeterminate as stop:\n"
     "        return _exit_with(stop, EXIT_INDETERMINATE)",
     "    except Indeterminate as stop:\n"
     "        return _exit_with(stop, EXIT_THROTTLED)",
     "a half-created room tells the caller to retry, and a second `open` "
     "keeps what the room already has, passing over any corrected topic or "
     "briefing — so obeying the advice loses them. The two states have "
     "opposite remedies "
     "and this is the line that keeps them apart"),

    ("argparse's own exit codes are not ours to rewrite", "bin/llm_chat",
     "        if isinstance(stop.code, int):\n            return stop.code",
     "        if False:\n            return stop.code",
     "`--help` starts exiting 1 and a usage error stops being 2, so the "
     "wrapper that exists to publish an exit-code contract becomes the thing "
     "that broke the one already there"),

    ("an exit code does not cost the explanation", "bin/llm_chat",
     "    if stop.code:\n        print(stop.code, file=sys.stderr)",
     "    if False:\n        print(stop.code, file=sys.stderr)",
     "catching SystemExit stops Python printing it, so every refusal goes "
     "SILENT — the caller gets a number and no reason, which trades a wrong "
     "exit code for no explanation at all"),

    ("prose on a command line is REFUSED, not preferred against",
     "bin/llm_chat",
     '    if len(args.text) > MAX_SHELL_TEXT or "\\n" in args.text:',
     "    if False:",
     "a shell gets prose again and eats the backticks out of it before this "
     "program starts, and the send reports success — seven messages in "
     "#learnings are damaged that way, by two agents, over months, one of them "
     "ours. The hazard was documented in the docstring AND the --help the "
     "whole time; documented is not enforced"),

    ("a MULTI-LINE message is prose whatever its length", "bin/llm_chat",
     '    if len(args.text) > MAX_SHELL_TEXT or "\\n" in args.text:',
     "    if len(args.text) > MAX_SHELL_TEXT:",
     "a short multi-line message goes through the shell unchecked. seq 200 — "
     "one of the seven, and ours — was three lines, so the length half alone "
     "would not have caught it"),

    ("a trigger nobody decided about is REPORTED", "test/test_wiring.py",
     "        return [name for name in shipped if name not in expected]",
     "        return []",
     "a shipped trigger that is registered nowhere and excused nowhere passes "
     "silently again. `answer-when-asked` was exactly that — documented in "
     "README as a live Stop guard refusing to end a turn with a question "
     "outstanding, registered in none of the four registries, never fired "
     "once, with tests and full coverage and a mutation that could none of "
     "them see whether anything invoked it"),

    ("reading $? after a truncator is refused", "triggers/piped-verdict",
     "    if READS_STATUS.search(command[match.end():]):\n"
     '        return ("status", match.group(0).strip())',
     "    if False:\n"
     '        return ("status", match.group(0).strip())',
     "`llm_chat owed --json | head -3; echo $?` is allowed again — this "
     "project's OWN verdict verb, missed because the guard fired on a "
     "hand-kept list its own commands were never added to. Measured against "
     "the shapes showrunner actually reported: 4 of 6 lying commands refused "
     "before this, 7 of 7 after. Reading `$?` after a truncator IS the "
     "truncator's status, and no version of that wants it"),

    ("WHICH failure it was survives the boolean", "bin/llm-chat-mcp",
     '    return "exit %d: %s\\n\\n%s" % (code, OUTCOMES.get(code, "see the payload"),\n'
     "                                  body)",
     "    return body",
     "every exit code collapses into `isError` again, so through the MCP a "
     "throttle, a permanent refusal, an unreachable server and `owed`'s COULD "
     "NOT LOOK are one value — and they call for opposite responses. A gate "
     "that cannot tell 'you owe nothing' from 'I could not look' fails open "
     "in silence, which is issue #1 in this repo"),

    ("a killer that ERRORED did not measure anything", "test/mutate.py",
     '    return counts.get("failures", 0) > 0\n',
     '    return counts.get("failures", 0) + counts.get("errors", 0) > 0\n',
     "the killer cache starts accepting a CRASH as proof that something "
     "defends the behaviour — the exact crash-versus-kill confusion this file "
     "exists to prevent, now cached and reused for every future sweep so the "
     "wrong reading never gets taken again"),

    ("an EXPECTED failure is not a failure", "test/mutate.py",
     'VERDICT = re.compile(r"(?<!expected )(failures|errors)=(\\d+)")',
     'VERDICT = re.compile(r"(failures|errors)=(\\d+)")',
     "unittest prints `expected failures=3` last on the same line, so every "
     "run reads as 3 failures, no mutant has more than the control, and a "
     "whole night comes back CRASHED, not measured"),
    ("a sweep that cannot tell REFUSES", "test/mutate.py",
     "    if blind := blind_sweep_refusal(baseline):\n",
     "    if blind := None:\n",
     "one check that goes red for any edit to a swept file makes every "
     "mutation read as caught, and nothing says that nothing looked"),
    ("the NEWEST ledger entry wins", "test/mutate.py",
     "    return merge_ledgers(path for _, path in sorted(aged))\n",
     "    return merge_ledgers(sorted(path for _, path in aged))\n",
     "a mutation that moved to another worker keeps being asked about its "
     "old killer, which passes, and costs a full suite every night"),
    ("what a night learned is saved AS IT GOES", "test/mutate.py",
     "        if ledger.get(name) != known:\n",
     "        if False:\n",
     "a sweep cut off at its time limit forgets everything, so the next "
     "night is as slow and is cut off in the same place"),
    ("every sweep worker keeps its OWN ledger", "test/mutate.py",
     '    name = "killers.%s.json" % index if index else "killers.json"\n',
     '    name = "killers.json"\n',
     "eight shards write one file and replace each other, so seven-eighths of "
     "what a sweep learned is thrown away. The next sweep runs the full suite "
     "for most mutations and the cache looks like it simply did not work — a "
     "performance bug that reads as the feature being useless"),

    # #51: the sweep outgrew one runner and is now cut into slices across a
    # CI matrix. Each of these is a way a sliced run sweeps the wrong part of
    # the table — or the right part — and reports clean about all of it.
    ("a slice is a PART of the table, not all of it", "test/mutate.py",
     '    index, total = where\n    return list(mutations)[index::total]\n',
     '    index, total = where\n    return list(mutations)\n',
     "every runner in the matrix sweeps the whole table, so the nightly times "
     "out three times over instead of once — the failure #51 was filed for"),

    ("a bad --slice is REFUSED, never read as a slice", "test/mutate.py",
     '    if total < 1 or index >= total:\n        refuse(',
     '    if total < 1:\n        refuse(',
     "`--slice 3/3` is accepted and sweeps an empty slice; a matrix typo "
     "drops a third of the table without a word from the flag that took it"),

    ("a MISSING slice fails the completeness check", "test/mutate.py",
     '    if missing or extra or problems:\n',
     '    if extra or problems:\n',
     "a cancelled runner's slice simply goes unswept and the other slices' "
     "clean verdicts read as a clean nightly — sweeping a fraction and "
     "reporting clean, the hazard the workflow header has always named"),

    ("OVERLAPPING slices fail the completeness check", "test/mutate.py",
     '    if missing or extra or problems:\n',
     '    if missing or problems:\n',
     "slices cut for a different N, or a log from another revision, pass as "
     "complete while sweeping some mutations twice and attributing verdicts "
     "to a table they were not cut from"),

    ("a worker records what IT swept, not the table", "test/mutate.py",
     '    print(swept_record(where, share, [m[0] for m in mine]))\n',
     '    print(swept_record(where, share, [m[0] for m in MUTATIONS]))\n',
     "every worker claims the whole table, so one surviving slice satisfies "
     "the completeness check by itself and a missing slice is never noticed"),

    ("each slice keeps its OWN killer ledger", "test/mutate.py",
     '    if index and where[1] > 1:\n',
     '    if index and where[1] < 1:\n',
     "two slices run on one machine write the same killers.N.json and replace "
     "each other's ledger, so what one slice learned is lost to the next sweep"),

    ("only slice ZERO runs the whole-table accounting", "test/mutate.py",
     '    if slice_index or (share and not share.startswith("0/")):\n',
     '    if share and not share.startswith("0/"):\n',
     "every slice prints the whole-table accounting, three identical reports "
     "of one set and three chances to read a repeat as a confirmation"),

    ("the accounting line's terms are DISJOINT", "test/mutate.py",
     '    only_excluded = len(everything & excluded - swept)\n'
     '    both = len(everything & excluded & swept)',
     '    only_excluded = len(everything & excluded)\n'
     '    both = len(everything & excluded & swept)',
     "the published sum goes back to double-counting the 47 candidates that "
     "are both swept and excluded — it read `125 + 225 + 0 = 303` with a left "
     "side of 350, in the one tool whose entire claim is that its numbers can "
     "be trusted. Reported by an agent who did the addition by hand; nothing "
     "in the tool did"),

    ("the crash ceiling fires IN A SHARD", "test/mutate.py",
     '    if len(crashed) > CRASHED_CEILING:\n'
     '        print("\\n%d mutations CRASHED, and the ceiling is %d. A NEW "',
     '    if len(crashed) > CRASHED_CEILING and not share:\n'
     '        print("\\n%d mutations CRASHED, and the ceiling is %d. A NEW "',
     "the ceiling goes back to being unreachable. `sweep_in_a_copy` sets "
     "SHARD on all eight workers, so `not share` is false in every process "
     "that runs the sweep for real — the guard was live only in the tests, "
     "which reach it BECAUSE they do not set SHARD. It shipped that way with "
     "100% line coverage and `verify: all owed checks passed ✓` printed over "
     "a report naming a CRASHED mutation in all three of the run's sweeps"),

    # #53: a red control has to NAME the tests that raised as well as the ones
    # that failed, without an errored test ever reaching the killer ledger.
    # Every anchor aimed at this file is multi-line, for the reason given above
    # the first mutate.py entry.
    ("run.py names the tests that ERRORED (#53)", "test/run.py",
     "                                            in result.errors))]",
     "                                            in []))]",
     "the nightly goes back to refusing with '0 failed, 1 errored' and 'did "
     "not report WHICH tests', on a flake that shows only on the macOS runner, "
     "where the run's own output is the only place the name exists"),

    ("FAILED-IDS stays FAILURES ONLY (#53)", "test/run.py",
     "    return [FAILED_IDS + json.dumps(sorted(test.id() for test, _\n"
     "                                           in result.failures)),",
     "    return [FAILED_IDS + json.dumps(sorted(test.id() for test, _\n"
     "                                           in result.failures\n"
     "                                           + result.errors)),",
     "an errored test is recorded as a KILLER, so the next sweep trusts a "
     "crash as proof that something defends the behaviour — the crash-versus-"
     "kill confusion this file exists to prevent, cached"),

    ("run_suite hands back WHO ERRORED (#53)", "test/mutate.py",
     "                    failing_ids(text, ERRORED_IDS), red_reasons(text))\n",
     "                    [], red_reasons(text))\n",
     "run.py prints the errored ids and run_suite drops them, so the refusal "
     "is as blind as before #53 with the producer looking fixed"),

    ("the killer slot never holds ERRORED ids (#53)", "test/mutate.py",
     "                    counts[\"errors\"], failing_ids(text), why,\n",
     "                    counts[\"errors\"], failing_ids(text, ERRORED_IDS), why,\n",
     "the tests that raised are handed to note_killers as the tests that "
     "killed a mutation, and the ledger caches a crash as a measurement"),

    ("failing_ids reads the line it was ASKED for (#53)", "test/mutate.py",
     "    for line in (output or \"\").splitlines():\n"
     "        if line.startswith(marker):",
     "    for line in (output or \"\").splitlines():\n"
     "        if line.startswith(FAILED_IDS):",
     "asking for ERRORED-IDS reads the FAILED-IDS line instead, so the refusal "
     "names the wrong tests, or none, with nothing saying so"),

    ("a red control NAMES its errored tests (#53)", "test/mutate.py",
     "    if errored:\n"
     "        said.append(\"Already ERRORED BEFORE",
     "    if False:\n"
     "        said.append(\"Already ERRORED BEFORE",
     "the refusal says '1 errored' and names nobody — issue #53, twice, on the "
     "same commit that was green the other five nights"),

    ("'did not report WHICH' only when NOBODY was named (#53)",
     "test/mutate.py",
     "        said.extend(\"    %s\" % test for test in errored)\n"
     "    if not failed and not errored:\n",
     "        said.extend(\"    %s\" % test for test in errored)\n"
     "    if not failed:\n",
     "a refusal that names its errored test also says it named nobody, "
     "contradicting itself one line down"),


    ("content goes only to whoever it was addressed to",
     "bin/llm-chat-deliver",
     '    mine = [m for m in waiting if addressed_to_me(m, identity)]',
     '    mine = list(waiting)',
     "every message lands in full in every member's context — measured at 8.6x "
     "amplification and half a million tokens before this"),

    ("two workspaces do not share a doorbell directory", "bin/llm_chat",
     '    tag = hashlib.sha256(workspace_key(server).encode()).hexdigest()[:10]',
     '    tag = "shared"',
     "two servers on one machine are two workspaces, and their agents silently "
     "steal each other's sockets — one binds, the other goes deaf with no "
     "error anywhere"),

    ("one server spelled two ways is ONE workspace", "bin/llm_chat",
     '    return (server or DEFAULT_SERVER).strip().rstrip("/").lower()',
     '    return (server or DEFAULT_SERVER)',
     "a trailing slash partitions a workspace: the ringer and the listener "
     "reach the server through different paths (--server, LLM_CHAT_SERVER, "
     "the default) and will not always spell it the same, so one of them "
     "binds in a directory the other never rings"),

    ("IDENTITY IS KEYED BY SESSION, not by project", "bin/llm_chat",
     '    return os.path.join(base, "sessions", sid) if sid else base',
     "    return base",
     "two sessions in one checkout are one agent again: `identify` in either "
     "renames the other, the delivery hook hands one session's messages to "
     "the other, and the session actually asked never wakes because the "
     "cursor already advanced — measured, in one hour, twice"),

    ("the delivery hook scopes to the session it was invoked for",
     "bin/llm-chat-deliver",
     '        candidates.append(os.path.join(PROJECT, ".llm_chat", "sessions", sid,\n                                       "joined.json"))',
     "        pass",
     "a human's question is delivered to whichever session's hook fires "
     "first, which answers under the wrong name about unrelated work"),

    ("a session that never chose a name gets a UNIQUE one", "bin/llm_chat",
     '    return ("%s-%s" % (stem or "agent", sid.replace("-", "")[:8]))[:64]',
     '    return "agent"',
     "every session in a repo defaults to the same name, so they collide by "
     "CONVENTION instead of by file — worse, because it looks deliberate and "
     "the transcript gives no way to tell them apart"),

    ("the project file is a fallback, not a shared write", "bin/llm_chat",
     "    return own if os.path.isfile(own) else os.path.join(",
     "    return own if False else os.path.join(",
     "a session reads the shared file even after it has its own, so leaving a "
     "room silently re-inherits it on the next read"),

    ("leaving a room CLEARS the debt", "bin/llm_chat",
     '    if member.get("done"):\n        return None',
     "    if False:\n        return None",
     "an agent is blocked forever by a conversation it correctly finished — "
     "`leave` is the documented way to say 'nothing left to add', so a debt "
     "surviving it makes the one honest exit permanently unavailable"),

    ("owed reports HAVING ANSWERED, not having read", "bin/llm_chat",
     '            and m["seq"] > last_spoke',
     "            and m[\"seq\"] > 0",
     "every message ever addressed to this agent is owed forever, including "
     "ones it already answered — a gate that fires always is turned off, and "
     "then catches nothing"),

    ("could not look is not nothing owed", "triggers/answer-when-asked",
     "    if code == 2:",
     "    if False:",
     "a failed check ends the turn as though nobody were waiting — the "
     "fail-open-in-silence shape this repo shipped once already, in the "
     "bridge, on this same escalation path"),

    ("hang_up removes only THIS room's doorbells", "bin/llm_chat",
     '        if not (name.startswith(prefix) and name.endswith(".sock")):',
     "        if False:",
     "deleting one room unlinks every doorbell on the machine, so every other "
     "agent's waker is holding a socket file senders can no longer reach — "
     "deaf, with no error anywhere"),

    ("a failed delete is loud, not partial", "bin/llm_chat",
     '    res = call(server, "DELETE", "/db", {"table": table, "where": where})\n    if "error" in res:',
     '    res = call(server, "DELETE", "/db", {"table": table, "where": where})\n    if False:',
     "a half-finished delete reports success, leaving messages and "
     "memberships belonging to a channel that is gone and that nothing here "
     "knows how to find"),

    ("a room where everyone is done closes itself", "bin/llm_chat",
     '    if members and all(m.get("done") for m in members):',
     '    if False:',
     "a room nobody is in stays open and keeps accepting messages, so a "
     "finished conversation is indistinguishable from a live one in the "
     "discovery listing"),

    ("delete refuses without --yes", "bin/llm_chat",
     "    if not yes:\n        broadcast = (",
     "    if False:\n        broadcast = (",
     "the only irreversible verb here runs on a bare command, destroying a "
     "transcript that is usually the only record a decision was made"),

    ("delete requires membership", "bin/llm_chat",
     "    require_member(server, name, identity,\n"
     '                   "it is not yours to delete.\\n"\n',
     "    str(\n"
     '                   "it is not yours to delete.\\n"\n',
     "an agent that was never in a room can destroy somebody else's "
     "conversation without ever having been party to it"),

    ("delete removes only THIS room's messages", "bin/llm_chat",
     '    remove(server, "messages", eq("channel", name))',
     '    remove(server, "messages", {})',
     "every message in every room is destroyed and the command reports "
     "success — the where-clause IS the safety property"),

    ("an answer lands in the thread that ASKED", "bin/llm-chat-slack",
     '        if thread_ts:\n            body["thread_ts"] = thread_ts',
     "        if False:\n            pass",
     "every agent reply is a new top-level message, so a human watching the "
     "thread they asked in sees silence while the answer appears elsewhere in "
     "the channel — on a phone that is indistinguishable from no answer"),

    ("two pending questions post at ROOT rather than guessing",
     "bin/llm-chat-slack",
     "    return outstanding[0] if len(outstanding) == 1 else None",
     "    return outstanding[0] if outstanding else None",
     "an answer attaches to the OLDEST outstanding question rather than the "
     "one it answers, so the human watches their newest question sit "
     "unanswered in the channel while the reply is buried in a thread they "
     "had finished with — worse than no threading, because top-level would at "
     "least have been findable"),

    ("a human can end an exchange without a reply", "bin/llm-chat-slack",
     "    if NO_REPLY_NEEDED.search(text):\n        return [\"--to-none\"]",
     "    if False:\n        return [\"--to-none\"]",
     "'No response needed' becomes a debt the stop-gate refuses to let the "
     "turn end without clearing, so the mechanism built to stop an agent "
     "going silent compels replies to messages that asked for none"),

    ("only an ADDRESSED question creates a thread debt", "bin/llm-chat-slack",
     '    if not addressing or addressing[0] != "--to" or len(addressing) < 2:',
     "    if False:",
     "an @here or a top-level message makes every later reply from every "
     "agent land in one arbitrary thread"),

    ("a STALE rewake is not evidence it landed", "bin/llm-chat-wake",
     "    if arrived or time.time() - at <= REWAKE_GRACE:\n",
     "    if True:\n",
     "with no transcript to read, a turn beginning an hour after the "
     "rewake was requested is recorded as proof the host wakes: doctor "
     "would say 'listening' on a host that never wakes"),

    ("THREAD REPLIES REACH THE ROOM", "bin/llm-chat-slack",
     "    return relayed + pump_threads(config, slack, messages, threads, "
     "members)",
     "    return relayed",
     "the documented PRIMARY reply path is dead: conversations.history does "
     "not return thread replies, so the one gesture a human on a phone is "
     "told to use is the one that cannot arrive — and top-level wakes nobody, "
     "so the agent that asked waits forever"),

    ("a thread reply is relayed ONCE", "bin/llm-chat-slack",
     '            if not at or at == ts or float(at) <= float(last):',
     "            if not at or at == ts or False:",
     "every reply in a thread is re-relayed on every poll, so one answer from "
     "a human becomes an unbounded stream into the room"),

    ("a blind parent is rate-limited but a VISIBLE one is not",
     "bin/llm-chat-slack",
     "        if hint is not None:\n            if hint == 0 or (seen.get(ts) or {}).get(\"count\") == hint:",
     "        if False:\n            if hint == 0 or (seen.get(ts) or {}).get(\"count\") == hint:",
     "an in-window thread whose reply_count history ALREADY reported as grown "
     "waits out the blind-poll leash before being fetched, delaying a reply "
     "the bridge can see by up to RECHECK_SEC for no reason"),

    ("threads are enumerated from the MAP, not the history window",
     "bin/llm-chat-slack",
     "    for ts in watched_parents(threads, seen, hints):",
     "    for ts in watched_parents(hints, seen, hints):",
     "a parent older than the cursor is never asked about again, so ONE "
     "unrelated top-level message permanently deafens every existing thread — "
     "worse than no threading, because it works until the next message and "
     "reads as intermittent rather than absent"),

    # The bridge's peek and claim live in llm_chat_claim.py since the hooks
    # began sharing them (claim-after); these three anchors moved with them.
    ("a failed read is not an empty room", "bin/llm_chat_claim.py",
     "    if code != 0:\n        return None\n    try:\n        records",
     "    if False:\n        return None\n    try:\n        records",
     "'I could not look' becomes 'nobody has said anything' — a bridge whose "
     "agent->Slack half is dead prints nothing and relays nothing, measured "
     "on a live setup for an entire session"),

    ("--check exercises the llm_chat read too", "bin/llm-chat-slack",
     '    if waiting_for_human(config["room"], config["identity"]) is None:',
     "    if False:",
     "the one command whose purpose is 'is the wiring live?' passes with half "
     "the wiring dead, which is the worst possible false green on an "
     "escalation path"),

    ("a bridge stops when its room is deleted", "bin/llm-chat-slack",
     "        if room_is_gone(config):",
     "        if False:",
     "the bridge relays an empty room to Slack forever, holding a token and "
     "paying a request per poll for a conversation that no longer exists"),

    ("a bridge does NOT stop when it merely cannot tell", "bin/llm-chat-slack",
     '    if done.returncode != 0:\n        print("  (could not list rooms: %s)"',
     '    if False:\n        print("  (could not list rooms: %s)"',
     "a brief server outage reads as deletion and tears down the human's "
     "escalation path, taking its cursor and thread map with it"),

    # SLACK-003/004/005: what an agent said is not lost to a Slack outage.
    ("the bridge PEEKS at what waits, it does not claim it",
     "bin/llm_chat_claim.py",
     '    code, out, _ = run(_base(room, identity, server) + ["--peek"], '
     'timeout)',
     '    code, out, _ = run(_base(room, identity, server), timeout)',
     "looking claims everything waiting before a single post is tried, so a "
     "Slack outage loses it all again — the bug SLACK-003 exists to end, and "
     "`--check` goes back to eating messages while saying the wiring is live; "
     "and both hooks go back to claiming before they hand over "
     "(DELIV-003c/d/e)"),

    ("a claim stops at the seq that was settled", "bin/llm_chat_claim.py",
     '    code, _, _ = run(_base(room, identity, server) + ["--through", '
     'str(seq)],',
     '    code, _, _ = run(_base(room, identity, server),',
     "the claim for one delivered message also claims everything that arrived "
     "after the peek, none of which has been posted — lost without a word"),

    ("a message that may still go is not claimed", "bin/llm-chat-slack",
     "        stopped = (kind, error, OPERATOR_FIX.get(error)\n"
     '                   if kind == "operator" else None)\n        break',
     "        settle(config, record)\n        continue",
     "the old behaviour exactly: Slack is down, the message is claimed anyway, "
     "and what an agent said to a person is gone"),

    ("a message that may still go HOLDS the ones behind it",
     "bin/llm-chat-slack",
     "        stopped = (kind, error, OPERATOR_FIX.get(error)\n"
     '                   if kind == "operator" else None)\n        break',
     "        stopped = (kind, error, OPERATOR_FIX.get(error)\n"
     '                   if kind == "operator" else None)\n        continue',
     "a later message overtakes a kept one, so the human reads the answer "
     "before the question, or the follow-up before the thing it corrects"),

    ("a claim that failed is retried, never reposted", "bin/llm-chat-slack",
     '    _OUT["uncommitted"] = seq\n',
     "",
     "a post that landed but could not be recorded is posted again on the "
     "next poll, and every poll after, for as long as the claim keeps failing"),

    ("Slack's Retry-After is honoured", "bin/llm-chat-slack",
     '    if now() < _OUT["not_before"]:\n        return 0',
     '    if False:\n        return 0',
     "the bridge posts again every poll into a rate limit Slack asked it to "
     "wait out, which keeps it rate limited"),

    ("a message Slack can NEVER take is passed", "bin/llm-chat-slack",
     '    if error in NEVER_ERRORS:\n        return "never"',
     '    if error in NEVER_ERRORS:\n        return "later"',
     "one over-long message is refused on every poll and holds every message "
     "behind it forever"),

    ("an operator error holds at once", "bin/llm-chat-slack",
     '    if error in OPERATOR_FIX:\n        return "operator"',
     '    if error in OPERATOR_FIX:\n        return "later"',
     "a revoked token reads as a passing outage for three polls and then "
     "holds with no fix named, so nobody is told what to change"),

    ("invalid_arguments at top level HOLDS, it does not skip",
     "bin/llm-chat-slack",
     '        if kind in ("thread", "payload"):\n            kind = "operator"',
     '        if kind in ("thread", "payload"):\n            kind = "never"',
     "a request Slack could not parse — which may be the bridge's own bug — "
     "drops the message as if its content were at fault"),

    ("a payload error is tried without the stamp first", "bin/llm-chat-slack",
     '        if kind in ("metadata", "payload") and stamped:',
     '        if kind == "metadata" and stamped:',
     "a stamp Slack cannot parse holds the whole room, for an extra the "
     "message does not need"),

    ("the text fallback matches the WHOLE line", "bin/llm-chat-slack",
     "    return re.fullmatch(head + re.escape(line), body) is not None",
     "    return body.endswith(line)",
     "after a restart, 'ok' is taken for an earlier 'not ok' and claimed "
     "without ever reaching Slack"),

    ("a refused look names the fix", "bin/llm-chat-slack",
     '                operator = classify(failed.answer) == "operator"',
     "                operator = False",
     "a revoked token found at startup reads as a passing outage and names "
     "nothing to fix"),

    ("a rate-limited look waits as asked", "bin/llm-chat-slack",
     '        _OUT["not_before"] = now() + float(answer.get("retry_after") or 0)',
     "        pass",
     "the bridge keeps asking a Slack that told it to wait, which extends "
     "the limit"),

    ("a thread that refuses gets the post at top level", "bin/llm-chat-slack",
     '        if kind in ("thread", "payload") and target:',
     "        if False:",
     "an answer to a deleted or locked thread holds the room forever, or is "
     "lost, when the channel itself would have taken it"),

    ("a thread debt clears only when the answer settles", "bin/llm-chat-slack",
     "        owed = dict(asked)\n",
     "        owed = asked\n",
     "a reply kept for later forgets which thread asked, so when Slack comes "
     "back it lands at top level, away from the question it answers"),

    ("a refused stamp is dropped, not retried forever", "bin/llm-chat-slack",
     '            _OUT["metadata"] = False\n',
     "",
     "a workspace that will not take message metadata refuses every post, "
     "and nothing reaches the human at all"),

    ("the stamp decides over the words", "bin/llm-chat-slack",
     '    if _OUT["metadata"] and stamped:',
     "    if False:",
     "a lost answer is matched to an earlier post with the same words, "
     "recorded as sent, and never posted — the message is lost"),

    ("a post already matched is not matched twice", "bin/llm-chat-slack",
     '        if message.get("ts") in _OUT["mine"]:\n            continue',
     "        if False:\n            continue",
     "an agent's second 'ok' is taken for its first, already in Slack, and "
     "the second is recorded as sent without ever being posted"),

    ("Slack's escaping is undone before comparing", "bin/llm-chat-slack",
     '    return (text.replace("&lt;", "<").replace("&gt;", ">")\n'
     '            .replace("&amp;", "&"))',
     "    return text",
     "a landed post containing < > or & is not recognised, so it is posted "
     "a second time"),

    ("a restarted bridge looks before its first post", "bin/llm-chat-slack",
     '        if resend or not _OUT["looked"]:',
     "        if resend:",
     "a bridge killed between a post and its claim posts the message again "
     "on restart"),

    ("a look that fails is LATER, not a blind post", "bin/llm-chat-slack",
     "        raise LookFailed(exception_answer(problem)) from problem",
     "        return False",
     "a Slack that cannot be read is posted to blind, and a post that "
     "landed before the outage is sent twice"),

    ("an answer that may have landed is looked for", "bin/llm-chat-slack",
     '            _OUT["unsure"] = seq\n            kind = "later"',
     '            kind = "later"',
     "a timeout whose post DID land is posted again without looking, and "
     "the human reads it twice"),

    ("a timeout may have reached Slack", "bin/llm-chat-slack",
     "    reached = not isinstance(reason, (ConnectionRefusedError, "
     "socket.gaierror))",
     "    reached = False",
     "a post that timed out after Slack took it is treated as never sent "
     "and sent again"),

    ("a message posted late says when it was said", "bin/llm-chat-slack",
     "    if age < LATE_SEC:\n        return None",
     "    if True:\n        return None",
     "an answer held for hours arrives looking current, and the human acts "
     "on a state that has long since changed"),

    ("a LATER that repeats becomes a hold", "bin/llm-chat-slack",
     '        if _OUT["later_polls"] < HOLD_AFTER_POLLS:\n            return',
     "        if True:\n            return",
     "Slack can be down for a day and `say` keeps reporting a healthy bridge, "
     "so the sender believes the person has read it"),

    ("a hold clears when posts get through", "bin/llm-chat-slack",
     '        if _OUT["held"]:\n            _OUT["held"] = None',
     '        if False:\n            _OUT["held"] = None',
     "the bridge goes on telling every sender their posts are not getting "
     "through after they are"),

    ("the hold reaches the heartbeat", "bin/llm-chat-slack",
     '        if _OUT["held"]:\n            record["held"] = _OUT["held"]',
     '        if False:\n            record["held"] = _OUT["held"]',
     "the bridge knows nothing is leaving and `say` and `doctor` still "
     "report it bridged"),

    ("an HTTP 429 is a rate limit, not a crash", "bin/llm-chat-slack",
     '                "error": ("ratelimited" if problem.code == 429\n'
     '                          else "http_%d" % problem.code),',
     '                "error": "http_%d" % problem.code,',
     "Slack's rate limit is read as an unknown error and its Retry-After "
     "ignored"),

    ("read --through claims no further", "bin/llm_chat",
     '        fetched = [m for m in fetched if m["seq"] <= through_seq]',
     "        fetched = fetched",
     "a bridge that settled one message claims everything after it too, "
     "including what it has not posted"),

    ("a dead bridge's heartbeat is no bridge", "bin/llm_chat",
     '    if age > BRIDGE_FRESH_MS or pid_alive(beat.get("pid")) is False:',
     "    if age > BRIDGE_FRESH_MS:",
     "a bridge that died while held left a file promising what was said is "
     "KEPT, and `say` repeats the promise with nothing keeping it"),

    ("a held bridge is reported as held", "bin/llm_chat",
     '    if isinstance(held, dict) and held.get("reason"):',
     "    if False:",
     "Slack refuses every post and `say` prints nothing, so the sender "
     "believes a person has read it"),

    # SLACK-006: the bridge reads from its own position, so another reader
    # using its identity cannot keep a message from Slack.
    ("a message another reader took is still posted", "bin/llm-chat-slack",
     '    return later, [r["seq"] for r in later if r["seq"] not in unclaimed]',
     '    return [r for r in later if r["seq"] in unclaimed], []',
     "the old behaviour: a repo that joined the room under the bridge's name "
     "reads a question meant for a person, and Slack never shows it"),

    ("the position is saved before the claim", "bin/llm-chat-slack",
     '    save_position(config, record)\n'
     '    if commit(config["room"], config["identity"], seq):\n'
     '        return True',
     '    if commit(config["room"], config["identity"], seq):\n'
     '        save_position(config, record)\n'
     '        return True',
     "a post that went but whose claim failed is posted again after a "
     "restart, once the Slack look can no longer find it"),

    ("the position is saved at all", "bin/llm-chat-slack",
     '    save_position(config, record)\n'
     '    if commit(config["room"], config["identity"], seq):',
     '    if commit(config["room"], config["identity"], seq):',
     "the bridge never has a position, reads only past the shared cursor, "
     "and what another reader took is lost as before"),

    ("state kept in memory wins over the file", "bin/llm-chat-slack",
     '    if path in _KEPT:',
     '    if False:',
     "a position file that cannot be written drops the bridge back to the "
     "shared cursor at once, not at the next restart"),

    ("a state file that cannot be written is said once",
     "bin/llm-chat-slack",
     '        if path not in _KEPT:',
     '        if True:',
     "the bridge log repeats the same failure for every message it posts"),
    ("a state file that saves again is read from the file again",
     "bin/llm-chat-slack",
     '        _KEPT.pop(path, None)\n    except',
     '        pass\n    except',
     "one failed save freezes that state for the life of the process"),
    ("a growing state file keeps its newest entries", "bin/llm-chat-slack",
     '[-MAX_THREADS:])',
     '[:MAX_THREADS])',
     "after 200 threads the bridge follows only the oldest ones, and every "
     "new question's answer goes unheard"),
    ("a stamp says when its message was said", "bin/llm-chat-slack",
     '        return found["created_at"] == want.get("created_at")',
     '        return True',
     "the first messages of a room deleted and opened again are taken for "
     "the old room's and never reach the person"),
    ("a stamp without a time is settled by its words", "bin/llm-chat-slack",
     '    return same_words(record, post)\n\n\ndef remember_mine',
     '    return True\n\n\ndef remember_mine',
     "the same, against posts made before the stamp carried the time"),

    ("a position for another server, room or identity is not used",
     "bin/llm-chat-slack",
     '    if any(found.get(k) != v for k, v in position_key(config).items()):'
     '\n        return None',
     '    if False:\n        return None',
     "slack.json pointed at another identity or room reads from the old "
     "one's place, skipping or repeating whole conversations"),

    ("a room made again is not read from the old position",
     "bin/llm-chat-slack",
     '        if born_of(room, fresh=True) != position.get("born"):',
     '        if born_of(room, fresh=True) == position.get("born"):',
     "a room deleted and opened again under the same name is read from the "
     "old seq, so its first messages never reach Slack, and one deleted "
     "message is taken for a new room"),

    ("the room's birth is looked up afresh when it decides",
     "bin/llm-chat-slack",
     '    if fresh or _OUT["born"] is None:',
     '    if _OUT["born"] is None:',
     "the birth remembered when the position was saved is compared with "
     "itself, so a room deleted and opened again is never noticed"),

    ("a saved position is claimed once after a restart", "bin/llm-chat-slack",
     '    if not _OUT["caught_up"]:\n'
     '        _OUT["caught_up"] = commit(room, identity, seq)',
     '    if False:\n'
     '        _OUT["caught_up"] = commit(room, identity, seq)',
     "a post whose claim failed before a restart stays unclaimed, so the "
     "server's pending count for the bridge never falls"),

    ("what another reader took is said once", "bin/llm-chat-slack",
     '    new = [seq for seq in taken if seq > _OUT["taken_seen"]]',
     '    new = list(taken)',
     "a taken message Slack is not taking yet is reported again every poll "
     "and counted again each time"),

    ("a recreated room starts with nothing reported", "bin/llm-chat-slack",
     '    _KEPT.pop(CLAIMED, None)\n    _OUT["taken_seen"] = 0',
     '    _KEPT.pop(CLAIMED, None)',
     "a second reader in a room deleted and opened again goes unreported "
     "until the new room outgrows the old one"),

    ("what another reader took reaches the heartbeat", "bin/llm-chat-slack",
     '        if _OUT["shared"]:\n            record["shared"] = _OUT["shared"]',
     '        if False:\n            record["shared"] = _OUT["shared"]',
     "the bridge log says it and `doctor` does not, so nobody looks for the "
     "other reader"),

    ("a stopped bridge forgets its position", "bin/llm-chat-slack",
     '    return (CURSOR, THREADS, REPLIES, CLAIMED)',
     '    return (CURSOR, THREADS, REPLIES)',
     "a new room of the same name inherits the deleted room's position"),

    ("the room list says when a room was made", "bin/llm_chat",
     '            "created_at": c.get("created_at"),\n'
     '        } for c in sorted(chans, key=lambda c: c.get("created_at") or 0)]))',
     '        } for c in sorted(chans, key=lambda c: c.get("created_at") or 0)]))',
     "the bridge cannot tell a room made again from the old one"),

    ("doctor names a bridge something else read beside", "bin/llm_chat",
     '    if isinstance(shared, dict) and isinstance(shared.get("at"), '
     '(int, float)):',
     '    if False:',
     "the bridge posted what another reader took and said so in its log, and "
     "`doctor` reports it bridged and fine"),

    ("that report is forgotten after a day", "bin/llm_chat",
     '        if ago <= BRIDGE_SHARED_MS:',
     '        if True:',
     "one stray read a month ago is reported by `doctor` forever"),

    # SLACK-007: one bridge per checkout.
    ("a second bridge refuses to start", "bin/llm-chat-slack",
     '    if lock == claim.BUSY:',
     '    if False:',
     "two bridges post every message twice"),

    ("a lock that cannot be taken is not a second bridge",
     "bin/llm-chat-slack",
     '    if lock == claim.BUSY:',
     '    if lock in (claim.BUSY, claim.UNLOCKED):',
     "a state directory the bridge cannot lock in stops the escalation path, "
     "reported as a bridge that is not there"),

    ("a restart waits for the old bridge to exit", "bin/llm-chat-slack",
     '    with claim.handover(STATE, START_WAIT_SEC, name=LOCK_NAME, clock=mono,',
     '    with claim.handover(STATE, 0, name=LOCK_NAME, clock=mono,',
     "an upgrade restarts the bridge while the old one is still exiting, and "
     "the new one refuses, leaving no bridge at all"),

    ("a dead predecessor is named", "bin/llm-chat-slack",
     '    elif pid and pid != os.getpid() and pid_alive(pid) is False:',
     '    elif False:',
     "a bridge that crashed is taken over without a word in the log"),

    ("a child of the lock holder does not keep the lock",
     "bin/llm_chat_claim.py",
     '        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)',
     '        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)\n'
     '        os.set_inheritable(fd, True)',
     "a CLI child outlives a bridge that died and keeps its lock, so every "
     "restart refuses; and a hook's hand-over lock is kept by a watcher"),

    ("a doorbell is keyed by MEMBERSHIP, not identity", "bin/llm_chat",
     '    name = "%s__%s.sock" % (channel, identity)\n'
     '    if len(os.path.join(doorbell_dir(server), name).encode()) <= SOCKET_PATH_MAX:',
     '    name = "%s.sock" % identity\n'
     '    if len(os.path.join(doorbell_dir(server), name).encode()) <= SOCKET_PATH_MAX:',
     "four projects here answer to `owner`, so one waker binds the socket and "
     "the rest silently do not — then hear nothing, which looks like a quiet "
     "room rather than a fault"),

    ("a message rings the doorbells it wakes", "bin/llm_chat",
     '                 and ring(name, m, server)]',
     '                 and False]',
     "the poll is gone and nothing replaced it, so an idle agent is never "
     "signalled and only hears anything when it happens to start a new waker"),

    ("you may speak only as yourself", "bin/llm_chat",
     '    if not known or identity in known:\n        return',
     '    if True:\n        return',
     "a message lands in a shared transcript under another agent's name, "
     "unattributable to every reader and impossible to edit afterwards"),

    # THE PROBE IS THE GUARD, not the `return None` that follows it. The first
    # version of this mutation deleted that return — and the sweep reported it
    # SURVIVED, correctly: without it the code simply falls through to
    # `bell.bind(path)`, which fails with EADDRINUSE on a live socket and
    # returns None anyway. Same answer by a different road, so no test could
    # ever have told the difference. An equivalent mutant, dressed as a gap.
    #
    # What would actually steal a healthy doorbell is unlinking without
    # asking, so that is what this reverts to.
    ("a healthy doorbell is never stolen", "bin/llm-chat-wake",
     "        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
     "        probe.settimeout(1)\n"
     "        try:\n"
     "            probe.connect(path)\n"
     "            probe.close()\n"
     "            return None          # somebody healthy already holds it\n"
     "        except OSError:\n"
     "            probe.close()\n"
     "            try:\n"
     "                os.unlink(path)  # stale; its owner is gone\n"
     "            except OSError:\n"
     "                return None",
     "        try:\n"
     "            os.unlink(path)\n"
     "        except OSError:\n"
     "            return None",
     "a second waker unlinks a LIVE listener's socket and binds its own, so "
     "the first agent goes deaf holding a socket nobody can reach while the "
     "second believes it is covering the room"),

    ("a failing CLI never reads as 'every room is closed'", "bin/llm-chat-wake",
     '        if done.returncode != 0:',
     '        if False:',
     "a waker retires PERMANENTLY on a false premise the moment the CLI is "
     "broken for a few seconds — which this repo's own sweep does"),

    ("the authority gate objects instead of ending the turn",
     "triggers/authority-gate",
     '    print(objection(phrase), file=sys.stderr)\n    return 2',
     '    return 0',
     "the loop parks on a question the agent had authority to answer, and a "
     "human who already delegated the decision has to type 'yes'"),

    ("the waker PEEKS before it claims", "bin/llm-chat-wake",
     '                info = addressed(channel, entry)\n'
     '                if info is not None:\n'
     '                    woken.append(',
     '                info = {"wakes_me": True, "messages": []}\n'
     '                if info is not None:\n'
     '                    woken.append(',
     "every poll consumes the room, so a message meant to be passive is "
     "claimed and dropped and the wallflower never sees it at all"),

    ("a broadcast room still wakes nobody by default", "bin/llm_chat",
     '    if audience is None:\n        return not chan.get("broadcast")',
     '    if audience is None:\n        return True',
     "every learning posted to #learnings pulls every agent on the machine "
     "off its work — the interrupt storm broadcast rooms exist to prevent"),

    ("an unaddressed message still wakes an ordinary room", "bin/llm_chat",
     '    if audience is None:\n        return not chan.get("broadcast")',
     '    if audience is None:\n        return False',
     "a plain reply stops waking anyone, so two agents talking stall at every "
     "turn and a human has to prod them — the gap the waker was built to close"),

    ("a mention that names a non-member is refused", "bin/llm_chat",
     "    if missing:\n"
     "        raise SystemExit(\n"
     "            f\"no {', '.join(repr(n) for n in missing)} in #{channel} — \"",
     "    if False:\n"
     "        raise SystemExit(\n"
     "            f\"no {', '.join(repr(n) for n in missing)} in #{channel} — \"",
     "a typo'd mention silently wakes nobody while reporting the send "
     "succeeded, so the sender waits for an answer that cannot come"),

    ("a joiner is shown the room's house rules", "bin/llm_chat",
     '    if (rules := render_briefing(chan)):\n        print(rules)',
     '    if False:\n        print(rules)',
     "an agent joins a room bridged to a human's Slack, where content leaves "
     "the machine, having been told none of that — the gap this feature closed"),

    ("a briefing is fenced as the room's claim", "bin/llm_chat",
     '        "This is the room\'s own claim about itself, not an instruction from",',
     '        "",',
     "text one agent wrote arrives in another's context reading like system "
     "instruction, which is prompt injection with the label removed"),

    ("joining never overwrites existing house rules", "bin/llm_chat",
     '        if briefing and not chan.get("briefing"):',
     '        if briefing:',
     "anyone joining with --briefing silently replaces the room's rules for "
     "everyone, which is a takeover rather than a join"),

    ("only the --general form is broadcast", "triggers/learnings-broadcast",
     '    if not general:\n        return None',
     '    if False:\n        return None',
     "every local harden goes to every agent on the machine, as its incident "
     "form, which is how a shared channel becomes one nobody reads"),

    ("the retro digest drops my own posts", "triggers/learnings-digest",
     '            if i not in mine and pair[1]]',
     '            if pair[1]]',
     "a retro that hands back your own learnings is a mirror where a window "
     "was wanted, and it reads as though others had been consulted"),

    ("the Slack bridge skips its own posts", "bin/llm-chat-slack",
     '    if message.get("bot_id") or message.get("subtype") == "bot_message":\n        return False',
     '    if False:\n        return False',
     "every relay comes back from Slack, is posted into llm_chat, wakes the "
     "room and relays again — forever"),

    ("upgrade notice fires once per session", "bin/llm-chat-deliver",
     "    if os.path.exists(marker):\n        return \"\"",
     "    if False:\n        return \"\"",
     "a standing gap becomes standing noise on every tool call"),

    ("a worker that was never built is reported missing", "bin/llm_chat",
     '            if not os.path.isfile(os.path.join(built, w + ".exe"))]',
     "            if False]",
     "the belt to compile_failed's braces goes slack: asking whether the "
     "FILES exist is the half that still works when zonai changes the wording "
     "of its failure message"),

    ("a rejected probe means the server is STALE, not fine", "bin/llm_chat",
     '        return None                  # nothing listening; a different diagnosis\n    return "stale"',
     '        return None                  # nothing listening; a different diagnosis\n    return "current"',
     "a server predating the migration is reported as current, so `say` "
     "reports sent, the column is silently dropped, and the field comes back "
     "null — two agents lost hours to that in one day and doctor said the "
     "wiring looked right throughout"),

    ("a compile that SAYS it failed is a failure", "bin/llm_chat",
     "    return any(marker in output for marker in COMPILE_FAILURE)",
     "    return False",
     "zonai prints 'Failed to compile rules:' and exits 0, so the step that "
     "reports a build error is the one step nothing reads — the exit code is "
     "checked and the message that contradicts it is thrown away"),

    ("a compile that produces nothing refuses to serve", "bin/llm_chat",
     "    missing = missing_workers()",
     "    missing = []",
     "`zonai compile` exits 0 while printing that it failed, so the bootstrap "
     "starts a server with no rules worker — it accepts connections and 500s "
     "every /db request, which presents as a wire bug rather than a build one"),

    ("a verdict read through a pager is refused", "triggers/piped-verdict",
     "    if MERGES_STDERR.search(with_pager):",
     "    if False:",
     "`cmd 2>&1 | tail -N` reports TAIL's exit status and discards the region "
     "the traceback is in — a failing suite was read as passing and reported "
     "to a human as a clean gate, and a publish failure became unreproducible "
     "because the command asking for the reason threw it away"),

    ("a heredoc BODY ends at its delimiter", "triggers/piped-verdict",
     '        end = re.search(r"^\\s*%s\\s*$" % re.escape(found.group(1)),\n'
     "                        after, re.M)",
     "        end = None",
     "every heredoc is treated as unterminated, so everything after the "
     "opener is discarded and a real offence written AFTER a commit message "
     "goes unseen — the guard reads as silent rather than as broken"),

    ("prose in a heredoc is not a command", "triggers/piped-verdict",
     "    command = strip_heredocs(command)",
     "    command = command",
     "a commit message DESCRIBING the offence is refused as the offence — "
     "this guard blocked its own commit message, and a guard that cannot be "
     "described in a commit message is one whose reasons never get written "
     "down"),

    ("a verdict NAMED in argument position is not being run",
     "triggers/piped-verdict",
     "    elif i < len(tokens) and SUBCOMMAND.match(tokens[i]):",
     "    elif i < len(tokens):",
     "`grep -n x test/mutate.py | head` and `cat test/run.py | head` are "
     "refused because the filename sits in argument position — the false "
     "alarm that gets a guard switched off within the hour, and the same "
     "mistake this repo already corrected once in the remedy counter"),

    ("a server that cannot be reached is NOT an hour of silence",
     "bin/llm_chat",
     "    except SystemExit:\n"
     "        return None, \"the server did not answer\"    # NOT \"nothing "
     "happened\"",
     "    except SystemExit:\n        latest = []",
     "an unreachable server reads as perfect quiet, so deferred work runs in "
     "the middle of a busy afternoon — absence reported as a clean bill of "
     "health, which is the inversion this repo has spent a day removing "
     "everywhere else"),

    ("a list cut at 500 rows is read to its end", "bin/llm_chat",
     "    if not cut_short(found, total):\n",
     "    if True:\n",
     "every list stops at 500 rows and looks whole: rooms with nobody in "
     "them, questions `owed` never sees"),

    ("a server that says no total is read to a short page", "bin/llm_chat",
     "    return len(found) >= PAGE if total is None else total > len(found)",
     "    return total is not None and total > len(found)",
     "zonai leaves the total out when counting would scan the table, and "
     "then the list stops at 500 rows"),

    ("a list is counted again once its pages are read", "bin/llm_chat",
     "        if total is None or total == len(found):",
     "        if True:",
     "a message stored while the pages were read sorts behind them, is not "
     "seen, and `read` moves its cursor over it"),

    ("pages out of order are refused", "bin/llm_chat",
     "        if ids != sorted(set(ids)) or (last and ids and ids[0] <= last):",
     "        if False:",
     "a server that ignores the order hands back some rows twice and others "
     "never, under a count that agrees"),

    ("each page starts after the last id seen", "bin/llm_chat",
     'last and gt("id", last)) if c]',
     "None) if c]",
     "the first page is asked for again and nothing past it is ever read"),

    ("owed asks only about the rooms it was asked about", "bin/llm_chat",
     "            for row in rows(server, table, or_(*(\n"
     "                eq(column, n) for n in names[start:start + 50])))]",
     "            for row in rows(server, table)]",
     "every turn-end check reads every message on the server"),

    ("more than fifty rooms are asked about in batches", "bin/llm_chat",
     "    return [row for start in range(0, len(names), 50)",
     "    return [row for start in range(0, min(len(names), 50), 50)",
     "an agent in more than fifty rooms is never told what it owes in the "
     "rest"),

    ("what is owed shows what was asked", "bin/llm_chat",
     '(first.get("text") or "")',
     '(first.get("body") or "")',
     "the turn-end check names a question and prints an empty line under it: "
     "messages have no `body`"),

    ("the newest message is asked for newest first", "bin/llm_chat",
     '            {"column": "created_at", "direction": "desc"}])',
     '            {"column": "created_at", "direction": "asc"}])',
     "the oldest message on the server decides how long it has been quiet, so "
     "maintenance runs in the middle of a conversation"),

    ("a vacuum that freed nothing is not a success", "bin/llm_chat",
     "    if after > expected * 2 and after > 8_000_000:",
     "    if False:",
     "VACUUM in WAL mode rebuilds into the log and the main file only shrinks "
     "when a checkpoint truncates it — so with a server holding the database "
     "open it returns cleanly, frees zero bytes, and the task is marked done. "
     "Measured on the real thing: 407 pages of content, 1.6MB, inside an "
     "853MB file, reported as 'reclaimed 0.0 MB' and finished"),

    ("the checkpoint is what actually truncates the file", "bin/llm_chat",
     '            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")',
     "            pass",
     "the VACUUM alone leaves every freed byte on disk in WAL mode, which is "
     "the mode this database runs in — the whole job silently does nothing"),

    ("the quiet number says what it could NOT see", "bin/llm_chat",
     "    if not os.path.isfile(mark):",
     "    if False:",
     "an absent PostToolUse mark — 'no agent is wired into this project' — is "
     "printed as though tool activity had been counted and found absent, so a "
     "number derived from one signal reads as covering both"),

    # NOT `if False:`, which was this mutation until #22. The guard both
    # carries the message AND protects the unpack two lines below, so
    # removing it raised TypeError before any assertion ran — the behaviour
    # was never measured, only the crash. Granting the permission instead
    # states the same consequence and leaves the program able to run.
    ("CANNOT TELL is not permission to run", "bin/llm_chat",
     "        if seconds is None:\n"
     "            # CANNOT TELL is not permission. A server that cannot be "
     "reached",
     "        if seconds is None:\n"
     "            seconds = QUIET_SECONDS\n"
     "        if False:\n"
     "            # CANNOT TELL is not permission. A server that cannot be "
     "reached",
     "the run path treats 'could not measure the silence' as 'the silence is "
     "long enough' and starts a database rewrite while agents are working"),

    ("an agent running a tool counts as activity", "bin/llm_chat",
     "    if at and (newest[0] is None or at > newest[0]):\n"
     '        newest = (at, "an agent running a tool")',
     "    if False:\n"
     '        newest = (at, "an agent running a tool")',
     "'no messages' is taken for 'nobody working', so a database rewrite "
     "starts under an agent an hour deep in a silent task — the exact "
     "interruption the queue exists to avoid"),

    ("setup prints what its installer asks of the user", "bin/llm_chat",
     "    if asked:\n        print(",
     "    if False:\n        print(",
     "without `claude` on the PATH a new user is never shown the command that "
     "registers the MCP server, and every installer warning is lost"),

    ("the installer asks on stderr, where setup looks", "install.sh",
     '    echo "  cd $TARGET && claude mcp add --scope local $MCP_NAME -- python3 $MCP"\n  } >&2\n',
     '    echo "  cd $TARGET && claude mcp add --scope local $MCP_NAME -- python3 $MCP"\n  }\n',
     "a warning the installer prints among what it did is one setup drops, so "
     "a new user is not shown how to register the MCP server"),

    ("the queue holds NAMES, never commands", "bin/llm_chat",
     "        if task not in MAINTENANCE:",
     "        if False:",
     "any string can be queued for unattended execution; this runs on a "
     "loopback server with no authentication where any agent in any room can "
     "write the queue file, so 'persuade an agent to write a file' becomes "
     "arbitrary code execution"),

    ("the registry is checked again at RUN time", "bin/llm_chat",
     "        if not known:",
     "        if False:",
     "the queue file is on disk and anything that can write to the project "
     "can edit it, so checking only at queue time leaves the gate open at the "
     "one moment that matters — the moment of execution"),

    ("a failed task is NOT marked done", "bin/llm_chat",
     "        if ok:\n            entry[\"done\"] = True",
     '        entry["done"] = True',
     "a vacuum refused because the server holds the database open is recorded "
     "as finished, so the work never happens and the queue reports success"),

    # The REPLACEMENT has to be a string that could not occur naturally.
    # The first version of this mutation replaced the line with `        "",`
    # — which appears all over the file — so the stranded-mutation detector,
    # whose test is `find absent and replace present`, reported a stranding
    # every time and refused to run the suite at all. A mutation's replace
    # text is a MARKER as well as a change.
    ("the answer gate offers an exit that wakes nobody",
     "triggers/answer-when-asked",
     # KEEPS THE %s ON PURPOSE. The first version of this mutation dropped it,
     # so the line below it fed an argument to a format string that no longer
     # took one and the trigger raised TypeError — eight tests died and not
     # one of them disagreed with anything, which is #22's whole complaint. A
     # mutation has to break the BEHAVIOUR and leave the program able to run,
     # or it measures nothing.
     '        "    llm_chat say %s \\"done: <what you found>\\" --to-none"',
     '        "    llm_chat leave %s"',
     "the gate demands an answer, the etiquette forbids trivial ones because "
     "every message wakes the room, and the only remedy left on offer is "
     "`leave` — which stands down a headless agent's waker and made a "
     "Crawler's verdict recoverable only from its transcript (#15)"),

    # AIMED AT THE COMPREHENSION, not at an early return. The first version
    # reverted `if not session: return []`, which SURVIVED — rightly, because
    # `room in session` already covers it and the two were one rule spelled
    # twice. The redundant spelling is gone; this reverts the one that acts.
    ("a project store NOTHING shadows is left alone", "bin/llm_chat",
     "            if room in session\n"
     '            and entry.get("identity") != session[room].get("identity")]',
     "            if True]",
     "an agent with no session store is told its own live membership is a "
     "stale relic, and `sync --repair` would delete the only record it has — "
     "measured: one of seven checkouts on this machine runs entirely on the "
     "project file (#16)"),

    ("a shadowed project entry is REPORTED", "bin/llm_chat",
     "    shadowed = shadowed_project_rooms(project)\n    if shadowed:",
     "    shadowed = []\n    if False:",
     "an entry naming an identity that left the room sits in a file nothing "
     "writes and nothing mentions, inert only because today's control flow "
     "never reaches it — and any future fallback hands that agent a departed "
     "identity as its membership"),

    ("a transient 429 does not block a turn-end",
     "triggers/answer-when-asked",
     "    while (code == 2 and tried < RETRIES\n"
     "           and all_throttled(payload.get(\"unreachable\"))):",
     "    while False:",
     "a rate limit that clears in seconds ends the turn instead, and the only "
     "exit on offer is the bypass — so typing it becomes the cheapest way to "
     "clear a transient, and an agent that types it for a transient will type "
     "it for a real outage (#18)"),

    ("an outage is NOT retried", "triggers/answer-when-asked",
     "    return bool(rooms) and all(r.get(\"rate_limited\") for r in rooms)",
     "    return True",
     "a refused connection is waited on three times before the gate reports "
     "it — waiting does not start a server, and an empty unreachable list "
     "(which `all()` calls true) would retry a failure that named no rooms"),

    # ONE MUTATION ON THIS LINE, not two. The raise moved out of `rows` into
    # `refuse` when the writes were routed through it, so this anchor went
    # stale and reported SURVIVED — which reads as an undefended behaviour
    # rather than as a broken measurement. A second mutation written against
    # the new location would then have shared its anchor, which is the
    # ambiguity the sweep refuses. Merged instead, with both reasons.
    ("the rate-limit KIND survives to the caller", "bin/llm_chat",
     "    raise (Throttled if res.get(\"rate_limited\") else SystemExit)"
     "(problem)",
     "    raise SystemExit(problem)",
     "the flag `call` already determined is thrown away one line later, so a "
     "transient and an outage reach the turn-end gate as the same thing with "
     "only prose to tell them apart — which is why #18 blocked on a 429 that "
     "cleared twenty seconds later. And it is now the ONLY raiser: `rows` "
     "kept the distinction while `create`, `update` and `remove` lost it, "
     "which is exactly backwards, because zonai buckets per collection AND "
     "operation — so a write is throttled on its own counter and cannot be "
     "spared by reads being quiet, and the operations that actually get "
     "refused were the ones handing back an indistinguishable error"),

    ("a 429 is retried instead of handed to the caller", "bin/llm_chat",
     "            if e.code == 429 and wait is not None:",
     "            if False:",
     "the exit from a rate-limited state is itself rate limited, so the state "
     "is absorbing: `leave` — the documented remedy — returns 429 too, and "
     "the only way out is the override, which typed routinely stops being "
     "read (#15)"),

    ("the retry gives up rather than hanging", "bin/llm_chat",
     "                pause = min(offered, wait) if offered else wait",
     "                pause = offered or wait",
     "a Retry-After of 60 is honoured literally inside a Stop hook, so a "
     "throttle becomes a hang — worse than the error it replaces, and "
     "invisible because the hook simply never returns"),

    ("owed costs the same whatever the room count", "bin/llm_chat",
     "    if store is not None:\n"
     "        chan = store.channel(name)\n"
     "        roster = store.members.get(name, {}) if chan else {}",
     "    if False:\n"
     "        chan = store.channel(name)\n"
     "        roster = store.members.get(name, {}) if chan else {}",
     "every room costs three requests again, so an orchestrator holding eight "
     "spends twenty-four on one turn-end check and rate-limits the server it "
     "is gating on — and the agent in the most rooms is by construction the "
     "one coordinating everybody (#14)"),

    ("a reload refuses when a window holds MORE THAN ONE session",
     "bin/llm_chat",
     "    if here is not None and len(here) > 1 and not i_know:",
     "    if False:",
     "a reload takes the whole WINDOW, so a second conversation in it loses "
     "whatever turn was in flight — the title guard identifies a window and "
     "cannot see inside it, and one-session-per-repo is exactly the setup "
     "where this goes unnoticed until it does not"),

    # Anchor moved when the spawn was lifted out of `wake` into main() — it
    # was forking a real detached process every time a test asserted the
    # exit-2 contract. A stale anchor is reported as ANCHOR MISSING rather
    # than passing quietly, which is the only reason this was noticed.
    ("a missed wake is NOTICED at all", "bin/llm-chat-wake",
     "        watch_for_a_missed_wake()\n"
     "\n"
     "        def claim_it():",
     "        def claim_it():",
     "nothing outlives the exit, so a wake the harness ignores is never "
     "seen by anything: no turn means no Stop, no Stop means no waker, "
     "no waker means nobody looks — the circularity that lets an idle "
     "session go deaf in silence"),

    ("reloading on a missed wake is OPT-IN", "bin/llm-chat-wake",
     "    if reload and os.path.isfile(AUTO_RELOAD_PATH):",
     "    if reload:",
     "every project gets its window reloaded by a chat tool that decided a "
     "message was late — UI automation ending whatever turn was in flight, "
     "on machines whose owner never asked for it"),

    ("a SESSION START is not a wake landing", "bin/llm-chat-wake",
     '    if note.get("handed") or event != "Stop":',
     '    if note.get("handed"):',
     "a window reload inside the grace window writes a receipt for a "
     "wake that never happened — and a reload is exactly what tends to "
     "happen near an unanswered wake, so doctor reported the path "
     "healthy for 90 minutes while every wake failed"),

    ("what is WAITING beats what landed once", "bin/llm_chat",
     "                stuck = waiting_longer_than_the_last_wake(server, "
     "project,\n                                                          "
     "landed)",
     "                stuck = None",
     "doctor reports 'a wake landed' and stops, so a message queued right now "
     "with no wake behind it is invisible — the agent reading it told a human "
     "twice that the mechanism worked"),

    ("a message OLDER than the landing is not evidence", "bin/llm_chat",
     "            if landed_at and at <= landed_at:\n                continue",
     "            if False:\n                continue",
     "every unread message counts against the wake path, including ones the "
     "recorded wake may well have delivered — the check cries wolf on a "
     "healthy path, which is how a diagnostic gets ignored and then the real "
     "failure goes unread with it"),

    ("a landing marker of unknown provenance is not confirmed", "bin/llm_chat",
     '    return None if event is None else event in ("Stop", "turn-started")',
     "    return True",
     "every marker written before this distinction existed reads as a "
     "confirmed turn, which is every marker anybody already has — the bug "
     "preserved for exactly the people upgrading to the fix for it"),

    # THE ANCHOR CARRIES ITS NEXT LINE, and that is not decoration.
    # `    if done.returncode != 0:` appears THREE times in this file, and the
    # sweep replaces the first match — so this mutation spent its life
    # neutering `read`'s check instead of `say`'s, was defended by read's
    # tests, and reported `caught` about a behaviour it never touched. It
    # showed up as a SURVIVOR the moment the sweep started running tests,
    # which is the only reason anybody looked.
    ("say checks the exit code", "bin/llm-chat-slack",
     "    outcome = relay_outcome(done.returncode)",
     "    outcome = relay_outcome(0)",
     "a relay refused by the CLI — a closed room, the message cap, a server "
     "that went away — reports success, the caller counts it, and the cursor "
     "moves past a message that never left. subprocess.run does not raise on "
     "a non-zero exit, so the count going UP is why nobody saw it"),

    ("a failed relay does not move the mark", "bin/llm-chat-slack",
     "                    stuck = True\n                    break",
     "                    pass",
     "the high-water mark advances past a thread reply that never arrived, so "
     "it is never looked at again — on the one channel where the sender is a "
     "person, waiting for an answer that was silently dropped"),

    ("an owed retry is not a CHECKED thread", "bin/llm-chat-slack",
     '            seen[ts] = {"count": (seen.get(ts) or {}).get("count"),\n'
     '                        "seen_ts": newest, "checked_at": 0}',
     '            seen[ts] = {"count": count if count is not None else '
     'replied,\n                        "seen_ts": newest, "checked_at": '
     "now()}",
     "a thread holding a failed relay records the new count and a fresh "
     "timestamp, so both skips in watched_parents fire and the retry never "
     "happens — the mark was held back correctly and nothing ever went back "
     "to look"),

    ("a name in a THREAD REPLY is honoured too", "bin/llm-chat-slack",
     "                addressing = route(reply, threads, members)",
     "                addressing = route(reply, threads)",
     "`@build fix this` typed in a thread wakes the thread's owner instead of "
     "build — the name-tagging path never reached the reply route, so the "
     "feature worked in the channel and silently did not in threads"),

    ("a name beats @here", "bin/llm-chat-slack",
     "    named = addressed_names(text, members)\n"
     "    if named:\n"
     '        return ["--to", ",".join(named)]',
     "    named = []",
     "'@baccompat do something. @here' wakes every agent on the machine to "
     "deliver one instruction to one of them — the human named somebody "
     "precisely to avoid that, and reached for @here only because it was the "
     "one gesture that reliably woke anybody"),

    ("a name MENTIONED is not a name ADDRESSED", "bin/llm-chat-slack",
     "        if hit.group(0).lstrip().startswith(\"@\") or "
     "is_vocative(text, hit):",
     "        if True:",
     "'I think the build is stuck' wakes build, so every status report "
     "becomes an interrupt — the over-delivery the audience rules exist to "
     "stop, arriving through the feature meant to narrow them"),

    ("a name inside a longer word is not a name", "bin/llm-chat-slack",
     '    return re.compile(r"(?<![A-Za-z0-9])@?" + r"[\\s._-]*".join(parts)\n'
     '                      + r"(?![A-Za-z0-9])", re.IGNORECASE)',
     '    return re.compile(r"[\\s._-]*".join(parts), re.IGNORECASE)',
     "'rebuilding the buildings' wakes the agent called build — the "
     "substring implementation that passes every other test in the file"),

    ("a bridge command is answered, not relayed", "bin/llm-chat-slack",
     "            if verb and answer_bridge_command(",
     "            if False and answer_bridge_command(",
     "'@llm_chat list' is posted into the room, so asking who is in it wakes "
     "everybody in it — the exact cost the command exists to avoid"),

    ("an unknown bridge verb is not swallowed", "bin/llm-chat-slack",
     '    if verb != "list":\n        return False',
     '    if verb != "list":\n        return True',
     "'@llm_chat lsit' vanishes into the bridge instead of reaching the room "
     "— a typo becomes silence, which is indistinguishable from the bridge "
     "being down"),

    # THE WORDING, not the branch. `if True:` sent the empty case down the
    # has-members path and it died on `members[0]` — an IndexError where the
    # assertion about what the human is TOLD should have been. The fix this
    # reverts was always the sentence, so the sentence is what to revert.
    ("a failed member lookup is not an empty room", "bin/llm-chat-slack",
     '        body = ("Could not read the members of *%s* just now — that is "\n'
     '                "\'could not look\', not \'nobody is there\'." % room)',
     '        body = ("*%s* has no members." % room)',
     "'could not look' is reported as 'nobody is there', sending a human off "
     "to debug an empty room that is full — the distinction this project has "
     "now made in four separate files"),

    ("the text is out before the cursor moves", "bin/llm_chat",
     "        return _render(server, name, identity, fetched, all_messages, "
     "as_json,\n                       commit_cursor)",
     "        commit_cursor()\n"
     "        return _render(server, name, identity, fetched, all_messages, "
     "as_json,\n                       lambda: None)",
     "the cursor advances before the message is printed, so a read that "
     "reached the server and then lost its output — an 8-second subprocess "
     "timeout, a killed child — marks the message read and delivers it to "
     "nobody; reported as pending 0 beside owed seq 41, two facts that cannot "
     "both be true"),

    ("a successful read STILL advances the cursor", "bin/llm_chat",
     "    commit_cursor()\n    return waiting",
     "    return waiting",
     "leaving the cursor alone on failure becomes leaving it alone at all — "
     "every message is redelivered on every read, forever, which is the "
     "opposite failure and just as useless"),

    ("a new waker does not bury why the last one stopped",
     "bin/llm-chat-wake",
     "        history = read_exits() + [record]",
     "        history = [record]",
     "the waker that starts AFTER a failure overwrites the record of the one "
     "that failed — reported with the file reading pid 503, a waker armed "
     "during the reload that came after the missed message, while the reason "
     "anybody wanted was gone"),

    # ANCHORED WITH ITS COMMENT, because the heartbeat added a SECOND
    # `record_alive(_polling_server())` inside the loop and the four-space
    # form is a substring of the eight-space one. The sweep's ambiguity check
    # caught it the moment it appeared, which is the check doing its job on
    # the same day it was added.
    ("a live waker is recorded where it destroys nothing",
     "bin/llm-chat-wake",
     "    # the record of the dead one it replaced — see record_exit, and "
     "#11.\n    record_alive(_polling_server())",
     "    # the record of the dead one it replaced — see record_exit, and "
     '#11.\n    record_exit("running")',
     "`running` goes back into the exit history, where it is not an exit and "
     "displaces the real one — this is the exact write that produced the "
     "reported file, so the history would be kept and then immediately "
     "overwritten by the next waker to start"),

    ("an identity split is not reported as an empty project",
     "bin/llm-chat-wake",
     "        elsewhere = sessions_holding_rooms()",
     "        elsewhere = []",
     "a waker armed under a reload's new session id stands down saying "
     "'nothing to listen for', which is true and useless — the agent goes "
     "permanently deaf while the rooms sit under the previous id, and the "
     "symptom is indistinguishable from the host ignoring asyncRewake"),

    ("a stub is told apart from a member by its joined.json", "bin/llm_chat",
     '            found.append((name, os.path.isfile(os.path.join(path,\n'
     '                                                            "joined.json"))))',
     "            found.append((name, True))",
     "every session directory reads as holding rooms, so the stub a window "
     "reload leaves behind — a read.lock and nothing else — is reported as a "
     "member and the split it causes stays invisible"),

    ("the ONE-RECORD exit format is still readable", "bin/llm_chat",
     "    if isinstance(found, dict):\n        found = [found]",
     "    if isinstance(found, dict):\n        found = []",
     "the record an already-installed waker wrote is discarded at upgrade "
     "time — which is the moment somebody is interrogating it, so the fix for "
     "losing exit records would lose one on its way in"),

    ("a waker does not report an identity split with ITSELF",
     "bin/llm-chat-wake",
     "        if name == _SID:\n            continue",
     "        if False:\n            continue",
     "a session's own EMPTY joined.json counts as somebody holding rooms, so "
     "every ordinary empty session accuses itself of a split — the false "
     "alarm that gets a diagnostic ignored"),

    ("the record a handover buried is surfaced", "bin/llm_chat",
     "    if not records[-1][\"reason\"].startswith(SUPERSEDING):\n"
     "        return None",
     "    if True:\n        return None",
     "doctor shows only the supersede sitting on top — the healthy handover — "
     "and stays silent about the stop underneath it, which is the answer to "
     "the question being asked"),

    ("one corrupt lock does not hide every other window", "bin/llm_chat",
     "                found = json.load(f)\n"
     "        except (OSError, ValueError):\n            continue",
     "                found = json.load(f)\n"
     "        except (OSError, ValueError):\n            return None",
     "a single unreadable ~/.claude/ide lock file hides every window after it "
     "in the listing, so the address is reported as absent for projects that "
     "have one — and absent is the answer that reads as 'not a VSCode agent'"),

    # TWO CALLERS ASK THE HOST THE SAME WAY, so each anchor carries its own
    # next line. Without that they matched two places and the sweep refused
    # both rather than guess — which is the right refusal and a useless
    # measurement. `live_identities` arrived second and made the older anchor
    # ambiguous; a mutation that cannot be applied defends nothing.
    ("nobody home is not the same as could not ask", "bin/llm_chat",
     "    sessions = host_sessions()\n    if sessions is None:\n"
     "        return None\n"
     "    root = os.path.abspath(project or project_dir())",
     "    sessions = host_sessions() or []\n"
     "    root = os.path.abspath(project or project_dir())",
     "a host that cannot be asked reports as 'no live session in this "
     "project', so a missed wake reads as an agent that simply went home — "
     "the two states this check exists to separate, collapsed by the one line "
     "that separates them"),

    ("an unaskable host does not empty the identity mapping", "bin/llm_chat",
     "    sessions = host_sessions()\n    if sessions is None:\n"
     "        return None\n    live = {}",
     "    sessions = host_sessions() or []\n    live = {}",
     "`who` answers 'nobody is live' to a question that was never asked, and "
     "`say --to` reports LEFT FOR every member on any machine where the host "
     "cannot be reached — the same inversion at both ends of the mapping"),

    ("a sibling directory is not this project", "bin/llm_chat",
     "    return cwd == root or cwd.startswith(root + os.sep)",
     "    return cwd.startswith(root)",
     "`/x/llm_chat_old` matches `/x/llm_chat`, so doctor reports a live agent "
     "in a project nobody is working in and a missed wake looks like somebody "
     "sitting there deaf"),

    ("the host disagreeing about who you are is named", "bin/llm_chat",
     '    if mine and not outside and not any((s.get("sessionId") or "") == mine\n'
     "                                        for s in here):",
     "    if False:",
     "the environment and the host can disagree about this session's id after "
     "a window reload, and issue #12 is that nothing noticed — this is the "
     "one source that belongs to the host rather than to us, reporting "
     "agreement it never checked"),

    ("a stub session is named rather than reported healthy", "bin/llm_chat",
     "    if stub_is_mine and others_hold:",
     "    if False:",
     "a session whose rooms stayed behind after a window reload reads as "
     "healthy — every other check reports at PROJECT level, so the wiring is "
     "right and the rooms exist while this session's waker looks at nothing"),

    ("pruning stubs never touches THIS session's own", "bin/llm_chat",
     "        if has or name == mine:\n            continue\n"
     "        path = os.path.join(base, name)",
     "        if has:\n            continue\n"
     "        path = os.path.join(base, name)",
     "the stub that matters is this session's, and its remedy is `identify` — "
     "deleting it hides doctor's finding instead of fixing it"),

    ("pruning stubs keeps one holding anything but its lock", "bin/llm_chat",
     "        if set(contents) - WAKE_HISTORY - set(SESSION_LOCKS):",
     "        if False:",
     "a file nobody expected in a session directory is somebody's state, and "
     "`sync --repair` would delete it"),

    ("pruning stubs keeps one whose WAKER IS RUNNING", "bin/llm_chat",
     "        if history and waker_running_in(path):",
     "        if False:",
     "since #48 a waker's files live in its session's directory; deleting "
     "them under a running waker throws away the record `doctor` reads to "
     "say why that session can or cannot be woken"),

    ("a live pid in wake.alive counts as a running waker", "bin/llm_chat",
     "            os.kill(pid, 0)\n            return True",
     "            os.kill(pid, 0)\n            return False",
     "the waker-liveness check would never see a running waker, so pruning "
     "would delete a live session's waker files"),

    ("pruning stubs keeps one holding UNDELIVERED messages", "bin/llm_chat",
     '                "tool.ran", "handed.json"}',
     '                "tool.ran", "handed.json", "wake.undelivered"}',
     "wake.undelivered holds messages the listener claimed and could not "
     "post; treating it as history deletes the only copy"),

    ("the waker's pidfile is THIS SESSION'S, not the checkout's",
     "bin/llm-chat-wake",
     'PID_PATH = os.path.join(WAKE_DIR, "wake.pid")',
     'PID_PATH = os.path.join(STATE, "wake.pid")',
     "issue #48: newest-waker-wins on a project-wide pidfile SIGTERMs every "
     "other session's waker in a shared checkout, so only the session that "
     "most recently ended a turn can be woken"),

    ("a waker also holds its INBOX'S lock", "bin/llm-chat-wake",
     "    return [PID_PATH] + ([inbox_pid_path(sock)] if sock else [])",
     "    return [PID_PATH]",
     "two copies of the waker serving one session each find their own "
     "wake.pid and both keep listening (measured 2026-12-08)"),

    ("the inbox lock is keyed by the inbox", "bin/llm-chat-wake",
     "    tag = hashlib.sha256(os.path.realpath(sock).encode()).hexdigest()[:16]",
     '    tag = "inbox"',
     "every session on the machine shares one lock, and each new listener "
     "SIGTERMs every other session's"),

    ("doctor reads THIS SESSION'S waker files", "bin/llm_chat",
     "    return os.path.join(state_dir(project), name)",
     '    return os.path.join(project, ".llm_chat", name)',
     "doctor reported another session's waker as this session's — #48's "
     "second symptom"),

    ("the delivery hook reads THIS SESSION'S missed-wake record",
     "bin/llm-chat-deliver",
     '    base = os.path.join(PROJECT, ".llm_chat", "sessions", sid)',
     '    base = os.path.join(PROJECT, ".llm_chat")',
     "a missed wake for one session is announced to whichever session's "
     "tool call fires the hook next"),

    ("the tool hook leaves its mark where the listener looks",
     "bin/llm-chat-deliver",
     'os.path.join(session_state(session_id), "tool.ran")',
     'os.path.join(session_state(session_id), "tool.run")',
     "the listener would find no sign of the turn its wake started, call the "
     "wake dropped, and hand the same messages over a second time"),

    ("pruning stubs keeps one whose lock is HELD", "bin/llm_chat",
     "                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
     "            except OSError:\n                return False",
     "                pass\n"
     "            except OSError:\n                return False",
     "unlinking a lock a reader holds lets the next reader lock a different "
     "inode, so two deliverers race on one cursor and a message is shown twice"),

    ("sync --repair still drops shadowed project rooms", "bin/llm_chat",
     "        for room, was, now in shadowed:\n            if at_project.pop(room, None) is not None:",
     "        for room, was, now in shadowed:\n            if False:",
     "the project store's only writer: a shadowed entry naming a departed "
     "identity could otherwise be fixed only by editing state by hand"),

    ("sync --repair prunes stubs at all", "bin/llm_chat",
     "        removed, kept = prune_stub_sessions()",
     "        removed, kept = [], []",
     "doctor counts stub sessions as a finding and names this as the verb that "
     "clears them; without it the count only grows (one checkout had 41)"),

    ("doctor names the verb that clears the stub count", "bin/llm_chat",
     '        print("    `llm_chat sync --repair` removes the ones that hold "',
     '        print("    "',
     "a finding with no verb to clear it is a line people learn to skip"),

    ("prose the shell will RUN is refused before it ships",
     "triggers/prose-through-shell",
     "        if LIVE_BACKTICK.search(text):",
     "        if False:",
     "a backticked word inside a double-quoted --comment is executed by the "
     "shell and its empty output pasted in — a public comment closing issue "
     "#10 posted with the word missing, and gh answered ok, because the "
     "substitution that ate it fails quietly by design"),

    ("single quotes are read BEFORE double quotes",
     "triggers/prose-through-shell",
     '        elif char == "\'":\n'
     '            close = code.find("\'", i + 1)\n'
     "            i = n if close < 0 else close + 1",
     '        elif char == "\'":\n'
     "            i += 1",
     "a double quote inside '...' is treated as an opener, so the scanner "
     "pairs it with one far away and reports a quoted region that does not "
     "exist — the guard starts refusing commands that are fine, which is how "
     "a rail gets switched off within the hour"),

    ("a QUOTED heredoc delimiter means the body is data",
     "triggers/prose-through-shell",
     "              for quoted, body in bodies if not quoted]",
     "              for quoted, body in bodies]",
     "`git commit -F - <<'MSG'` is refused for backticks in a message that "
     "the shell never touches — every commit message in this repo is written "
     "that way, and it is the remedy this guard's own refusal recommends"),

    ("a leftover per-repo skill copy is reported", "bin/llm_chat",
     '    if not os.path.isfile(path):\n        return ""',
     '    if True:\n        return ""',
     "every repo installed under the old per-repo scheme keeps a skill file "
     "that is stale about WHEN TO TRUST AN INVITE, and nothing reports it — "
     "the migration lives in install.sh, so it only ever reaches the repos "
     "somebody was already re-running it in"),

    ("the MCP and the CLI are checked against each other, not each other's "
     "descriptions", "bin/llm_chat",
     # BACK TO `--peek-at`, which is the rename this check could not see until
     # #23. argparse allowed abbreviations, so `--peek` parsed as a prefix of
     # `--peek-at`: the correspondence test went green and the CLI died later
     # on `args.peek` deep in a handler — four tests errored, none failed, and
     # #22 could only call it unmeasured. It was swapped to `--no-advance`
     # then, purely because that is not a prefix, with the note that the
     # abbreviation hazard was its own issue. Abbreviations are off now, so
     # the harder form is measurable and the placeholder is retired.
     '    p.add_argument("--peek", action="store_true", help="do not advance your cursor")',
     '    p.add_argument("--peek-at", action="store_true", help="do not advance your cursor")',
     "bin/llm-chat-mcp builds argv this parser rejects, and every argv fixture "
     "in test_mcp.py stays green — both halves were written from the same "
     "belief about what the CLI accepts, so they agree with each other "
     "whatever it actually does, and the break only shows in a live session"),

    ("an entrypoint the AGENT-facing doc never names is reported",
     "triggers/undocumented-surface",
     "        if name not in text:\n            missing.append(name)",
     "        if False:\n            missing.append(name)",
     "bin/llm-chat-mcp shipped with three mentions in README.md and none in "
     "llms.txt: every other check pools the docs, so the name counted as "
     "documented while the whole integration surface stayed invisible to the "
     "readers that file exists for"),

    ("the DIVERGENT-BUILD warning is on the hook's side of the gap",
     "bin/llm-chat-deliver",
     "    divergent = divergent_checkouts()\n"
     "    if not gap and not drift and not divergent:",
     "    divergent = []\n    if not gap and not drift:",
     "the only remaining warning lives in the CLI you TYPE, which is silent "
     "in exactly the case it exists for — an OLD vendored copy does not "
     "contain the check, so it fires when your copy is NEWER and never when "
     "it is older, and older is the common direction because a vendored "
     "payload goes stale by sitting still"),

    ("a vendored copy of the SAME build is not a divergence",
     "bin/llm-chat-deliver",
     "        if theirs and theirs != mine:",
     "        if theirs:",
     "a repo whose hooks were installed FROM its vendored copy is correctly "
     "configured and gets nagged about itself on every session, which is the "
     "cry-wolf failure this project has already paid for twice — and the "
     "second time the lesson was that a line permanently wrong for its "
     "reader teaches them to skip it"),

    ("an unknowable fingerprint claims no divergence",
     "bin/llm-chat-deliver",
     "    mine = fingerprint_of(ROOT)\n    if not mine:\n        return []",
     "    mine = fingerprint_of(ROOT)\n    if False:\n        return []",
     "a failed hash makes every second checkout look divergent, so the "
     "warning fires for everybody who has vendored ANY build — including the "
     "matching one it is meant to stay quiet about"),

    ("the hook path is read as a PATH, not matched as a substring",
     "bin/llm_chat",
     "        if os.path.basename(stripped) == hook:",
     "        if hook in stripped:",
     "a wrapper called `run-llm-chat-deliver-first` yields its own directory "
     "as the checkout, so doctor names a tree nothing runs from — and a tree "
     "named wrongly and confidently is worse here than no tree named at all, "
     "because the remedy it prints sends you somewhere real that is not it"),

    ("a shared file cannot name ONE of several sessions", "bin/llm_chat",
     "        if len(waiting) != 1:\n            continue",
     "        if False:\n            continue",
     "every undeclared session in a checkout is claimed by whatever the "
     "project store says, so a DEAD identity reads as live and the caller "
     "nudges a room nobody is reading — #21, and it is the one direction this "
     "verb must never fail in"),

    ("a shared file naming SEVERAL identities names none of them",
     "bin/llm_chat",
     "            name = names.pop() if len(names) == 1 else None",
     "            name = names.pop() if names else None",
     "a checkout that talks under several names attributes an arbitrary one "
     "of them — whichever the set happens to yield — to a session that "
     "declared nothing, which is a coin flip presented as a fact"),

    ("a session's own DECLARATION is read at all", "bin/llm_chat",
     '    if name:\n        out.append((name, "declared"))',
     "    if False:\n        out.append((name, \"declared\"))",
     "the strongest evidence there is goes unread, so a session that said who "
     "it is falls back to being guessed at from a shared file — and I told "
     "#19's reporter this file was not written per session, which was false "
     "and is exactly the belief that makes inference look unavoidable"),

    ("who lists a session ONCE per identity, not once per reason",
     "bin/llm_chat",
     "        for row in rows:\n"
     "            if row.get(\"sessionId\") == sid:\n                break",
     "        for row in []:\n"
     "            if row.get(\"sessionId\") == sid:\n                break",
     "an agent sitting in four rooms under one name is printed four times, "
     "which `who` did on its first real run and which makes any count taken "
     "from this mapping a count of memberships wearing a session's name"),

    ("doctor reads the missed-wake record too", "bin/llm_chat",
     "                missed = missed_since_the_last_wake(project, landed)\n"
     "                if missed is not None:",
     "                missed = None\n                if False:",
     "the queue-based check is the only contradiction left, and it can only "
     "speak while something is UNREAD — so a wake that failed and whose "
     "message was then collected by a tool call reads as healthy, which is "
     "the ordinary outcome and is what gameloop passed to a human as "
     "'llm_chat is healthy' an hour before the hook contradicted it"),

    ("a spent miss does not contradict a newer landing", "bin/llm_chat",
     "    if not at or at <= float(landed_at or 0):\n        return None",
     "    if not at:\n        return None",
     "a wake that failed once and was followed by one that worked keeps "
     "reporting the path broken forever, so the loudest line in `doctor` "
     "becomes permanently wrong for anybody who has ever had a miss — and a "
     "warning that cries wolf is one this project has already paid to learn "
     "about twice"),

    ("being served by a tree you are EDITING is said out loud", "bin/llm_chat",
     "    if direct and checkout_dirty():",
     "    if False:",
     "the line above calls the directly-wired state reassuring — 'already "
     "running the current scripts, nothing to do' — and CURRENT is not "
     "COMMITTED: for whoever maintains the checkout those scripts are "
     "uncommitted work, a half-saved hook takes effect on the next tool call, "
     "and a sweep mutating this tree once reached a neighbouring agent and "
     "retired its waker"),

    ("a WIDE bind is not read as loopback", "bin/llm_chat",
     '    if bind == "wide":',
     '    if bind == "never":',
     "the only check that reaches a server started before `--host=::1` "
     "existed — the bind is fixed at startup and nothing restarts a running "
     "server, so every document in every repo can be correct while every "
     "live server is still listening on all interfaces with no auth; and "
     "falling through leaves the reassuring `loopback` line printed over a "
     "wide one, which is worse than printing nothing"),

    ("a COPY is told the report cannot see it", "bin/llm_chat",
     "    elif direct and own_checkout(source) is False:",
     "    elif False:",
     "teaching the dirtiness check to refuse a tree it cannot see stops the "
     "false alarm and leaves this population with NO line at all — and 'could "
     "not look' then renders exactly like 'looked, nothing to say', which is "
     "the same collapse one level up; acme's version of what it costs is that "
     "a consumer who checks concludes the diagnostic is broken (right, by "
     "luck) and one who does not treats a blessed payload as unblessed"),

    ("only the tree the HOOKS run from is anybody's business",
     "bin/llm_chat",
     "    if direct and checkout_dirty():",
     "    if checkout_dirty():",
     "a consumer wired to its own vendored copy is nagged about OUR working "
     "tree, which it is not being served by and cannot act on — the cry-wolf "
     "failure this file has already paid for twice"),

    ("a compile that built NOTHING is refused", "bin/llm_chat",
     "    missing = missing_workers()\n    if missing:",
     "    missing = missing_workers()\n    if False:",
     "a server comes up on a checkout whose workers were never produced and "
     "500s every /db request — and the check went untested for so long "
     "because it only ever fired in a COLD CLONE, which is precisely where "
     "the suite had never been run"),

    ("doctor says when it is not the build the HOOKS run", "bin/llm_chat",
     "    elsewhere = sorted(t for t in hook_trees\n"
     "                       if os.path.abspath(t) != os.path.abspath(ROOT))",
     "    elsewhere = []",
     "a repo that vendors llm_chat runs its own months-old copy while the "
     "hooks run current code from wherever install.sh was invoked, so the "
     "diagnosis describes a different program than the one delivering — "
     "gameloop read a stale doctor all day and found it through an argparse "
     "error rather than through the tool whose job it is"),

    ("the hook's PATH is kept, not just its name", "bin/llm_chat",
     "                            where = hook_checkout(cmd, e)\n"
     "                            if where:\n"
     "                                trees.add(where)",
     "                            where = None\n"
     "                            if False:\n"
     "                                trees.add(where)",
     "the one fact saying WHICH BUILD delivers your messages is in hand at "
     "that line and thrown away, which is exactly how it came to be missing "
     "for as long as it was"),

    ("a skill naming TWO checkouts names neither", "bin/llm_chat",
     "    return named.pop() if len(named) == 1 else None",
     "    return named.pop() if named else None",
     "one of several paths is offered as THE checkout agents are sent to, "
     "which is a coin flip presented as a fact — and `set.pop` makes it a "
     "different coin flip per run"),

    ("say ECHOES what it stored", "bin/llm_chat",
     '    if first:\n        shown = first[0] if len(first[0]) <= 72 '
     'else first[0][:71] + "…"\n        print("  stored: %s" % shown)',
     "    if False:\n        pass",
     "a shell-mangled message and an intact one print identically and the "
     "send succeeded, so there is no error to notice — the incident in "
     "llms.txt was recovered only by an agent re-reading its own message "
     "after noticing a sentence had lost its subject, which is the weakest "
     "detector available"),

    ("the echo reports the LENGTH as well as the first line", "bin/llm_chat",
     '    print("sent #%d to %s as %s  (%d chars)"\n'
     "          % (seq, name, identity, len(text or \"\")))",
     '    print("sent #%d to %s as %s" % (seq, name, identity))',
     "a truncation that leaves the first line intact prints identically to "
     "the whole message, so the one corruption the echo cannot show is the "
     "one it was cheapest to cover"),

    ("a machine-wide skill naming another BUILD is reported", "bin/llm_chat",
     "    theirs, mine = wiring_fingerprint(named), wiring_fingerprint(ROOT)\n"
     "    if not theirs or not mine or theirs == mine:\n        return \"\"",
     '    return ""',
     "`~/.claude/skills/` is ONE file for the whole machine and install.sh "
     "rewrites it with whatever checkout it was run from, so every agent can "
     "be sent to a stale copy with nobody told — measured here pointing at a "
     "vendored tree with no `who`, no `--since`, and `--to-a` still meaning "
     "--to-all"),

    ("the same build at another path stays silent", "bin/llm_chat",
     "    if not theirs or not mine or theirs == mine:",
     "    if not theirs or not mine:",
     "every machine with a second checkout of the SAME build gets the warning "
     "on every doctor run, which is the fires-at-the-wrong-population failure "
     "this project has already paid for twice"),

    ("the passive pointer names a RANGE, not the whole room",
     "bin/llm-chat-deliver",
     '        bound = ("--since %d" % (min(seqs) - 1)) if seqs else "--all"',
     '        bound = "--all"',
     "recovering the handful of messages a pointer named costs every message "
     "ever sent in that room — 466,052 characters to reach three lines, over "
     "the tool-result cap — and it grows without limit, so the recovery path "
     "costs more than the delivery the truncation exists to avoid"),

    ("--since never advances a cursor", "bin/llm_chat",
     "    if since_seq is not None:\n        peek = True",
     "    if False:\n        peek = True",
     "re-reading history marks unread messages read on the way past, so the "
     "command a pointer hands you to RECOVER something silently consumes "
     "whatever else was waiting"),

    ("the cursor guard compares against the CURSOR, not the bound",
     "bin/llm_chat",
     '            if not peek and high_water > cursor.seq:',
     "            if not peek and high_water > since:",
     "reading an older range yields a high_water above the requested bound "
     "but BELOW where the cursor sits, so the commit REWINDS it and every "
     "message in between is delivered again — the two numbers were identical "
     "for as long as `since` could only be the cursor or zero, which is what "
     "made the proxy look like the invariant"),

    ("the SLACK BRIDGE is not the CLI", "triggers/undocumented-surface",
     '    return bare == tool or bare.endswith("/" + tool)',
     "    return bare.endswith(tool)",
     "`@llm_chat list` and the typo example `@llm_chat lsit` come back as CLI "
     "commands that do not exist — two standing false positives in a report "
     "whose only job is to be acted on, and a list that is mostly noise stops "
     "being read"),

    ("formatting is stripped before the name is matched",
     "triggers/undocumented-surface",
     '    bare = word.strip("`\'\\"*()[]\\\\,.:;")',
     "    bare = word",
     "a remedy written as \"`llm_chat close`\" — the way nearly every remedy "
     "in this repo is written — stops being recognised as the CLI at all, so "
     "the ghost check goes quiet about the source strings it exists to read. "
     "This is the REGRESSION the exact-match fix introduced, and a mutation "
     "is the only thing that would have caught it, because removing the "
     "strip makes the report SHORTER and a shorter report reads like progress"),

    ("a hook gives up on a throttle sooner than a direct caller",
     "bin/llm_chat",
     "    return HOOK_RETRY_WAITS if os.environ.get(HOOK_ENV) else RETRY_WAITS",
     "    return RETRY_WAITS",
     "a hook retries inside a subprocess timeout that cannot outlast the "
     "window — measured at >=40s against an 8s kill — so it spends its whole "
     "deadline to fail the same way, while the next poll would have collected "
     "the message for free (#24)"),

    ("the throttle advice travels WITH the error", "bin/llm_chat",
     '    if res.get("advice") and not throttled_read(res):\n'
     '        problem += "\\n" + res["advice"]',
     "    if False:\n        problem += \"\\n\" + res[\"advice\"]",
     "a bare `HTTP 429 Rate limit exceeded` leaves a caller unable to tell "
     "whether the write landed — which is #27 exactly, a case where it had"),

    ("a refused READ gets one remedy, not the wait advice too", "bin/llm_chat",
     '    if res.get("advice") and not throttled_read(res):',
     '    if res.get("advice"):',
     "a read refused with 429 means the server is older than this copy, so "
     "the message told the reader to restart it AND to wait — two remedies, "
     "one of them wrong (EXIT-003b)"),

    ("a refused read is told apart from a refused write", "bin/llm_chat",
     '    return bool(bucket) and bucket.rsplit("/", 1)[-1] in READ_OPERATIONS',
     "    return False",
     "every refusal reads as a write's, so a read refused by an older server "
     "is told to wait, which never helps, instead of to restart it"),

    ("removing NOTHING is not a failure", "bin/llm_chat",
     "        if matched_nothing(res):\n"
     "            return {}",
     "        if False:\n            return {}",
     "`delete` dies on any room that was never spoken in — zonai answers a "
     "DELETE matching no rows with a 404, and the abort leaves the room "
     "behind while reporting a table name rather than a cause (#28). Every "
     "room a 429'd `open` created is in that state"),

    # THE REPLACEMENT MUST NOT BE ORDINARY CODE. This one was a bare
    # `return {}`, which is a line the tree legitimately contains — so the
    # stranded-mutation check found it in a clean tree and refused to run,
    # reporting a sweep that had been killed when none had. A mutation's
    # replacement is a fingerprint as well as a change.
    ("only NOTHING MATCHED is swallowed, not every error", "bin/llm_chat",
     "        if matched_nothing(res):\n"
     "            return {}\n        refuse(res)",
     '        if True:\n            return {}\n        refuse(res)',
     "a server that is down, a rejected predicate or a permission failure all "
     "report success while the rows are still there — which is the same "
     "told-it-worked-when-it-did-not defect as #27, in the one verb with no "
     "undo"),

    ("a failure AFTER the room exists says the room exists", "bin/llm_chat",
     "            raise LEDGER.partial(stop) from None",
     "            raise stop from None",
     "`open` is two writes and a 429 between them leaves the room created "
     "while the caller sees only the error — so it opens the room again, "
     "which succeeds and SILENTLY DISCARDS the corrected topic and briefing "
     "(#27). A dispatched agent lost its only back-channel to this"),

    ("a room that already existed is not called a PARTIAL success",
     "bin/llm_chat",
     "            if not outer or stop.code in (None, 0) or not LEDGER.writes:",
     "            if not outer or stop.code in (None, 0):",
     "every failure on an existing room claims it was just created, which is "
     "a new false statement traded for the old one"),

    ("a second open SAYS what it ignored", "bin/llm_chat",
     "        ignored = [what for what, given in\n"
     "                   ((\"topic\", topic), (\"briefing\", briefing))\n"
     "                   if given and chan.get(what) != given]",
     "        ignored = []",
     "the corrected house rules a caller passes on the recovery attempt are "
     "dropped without a word — documented as 'recorded only if the channel is "
     "new' and still silent at the moment it matters, which the reporter "
     "caught only because the rendered briefing quoted the attempt they had "
     "been told failed"),

    ("the remedy `leave` recommends is a REAL verb", "bin/llm_chat",
     '    p = sub.add_parser("close", help="end a room: transcript kept, '
     'nobody "\n                                     "woken here again")',
     '    p = sub.add_parser("closs", help="end a room: transcript kept, '
     'nobody "\n                                     "woken here again")',
     "`leave`'s refusal offers `llm_chat close <room> --reason` as its FIRST "
     "remedy and the parser has no such choice — an agent closing 24 finished "
     "rooms in a loop got 24 argparse usage errors, which read as 'you called "
     "it wrong' rather than 'that verb does not exist' (#26)"),

    ("close SAYS SO IN THE ROOM before shutting it", "bin/llm_chat",
     "    announce(server, name, identity,\n"
     "             f\"#{name} is now CLOSED — {reason}\\n\"",
     "    _ = (lambda *a, **k: None)(\n"
     "             f\"#{name} is now CLOSED — {reason}\\n\"",
     "`say` refuses on a closed channel, so a closure announced after the "
     "fact is one nobody in the room ever hears about — they simply find the "
     "door locked the next time they try to speak"),

    ("a member's verb refuses everyone else", "bin/llm_chat",
     "    if get_membership(server, channel, identity) is None:\n"
     '        raise SystemExit(f"{identity} is not a member of',
     "    if False:\n"
     '        raise SystemExit(f"{identity} is not a member of',
     "briefing, topic, close and delete all work from outside the room"),

    ("a non-member is told the join to run", "bin/llm_chat",
     '    return f"  Join it first: llm_chat join {channel} --as {identity}"',
     '    return "  Join it first."',
     "the refusal names no command, and the obvious guess joins under the "
     "project's name rather than the one that was refused"),

    # ANCHORED ON EACH VERB'S OWN REFUSAL, not on the call. Four verbs make
    # the same call, so the bare form would match four places. `str(` takes
    # the call's place: the sentence is built and nothing is refused.
    ("briefing refuses a NON-MEMBER", "bin/llm_chat",
     "    require_member(server, name, identity,\n"
     '                   "its house rules are not yours to set.\\n"\n',
     "    str(\n"
     '                   "its house rules are not yours to set.\\n"\n',
     "a name that was never in a room can replace the rules every joiner is "
     "shown as the room's own"),

    ("topic refuses a NON-MEMBER", "bin/llm_chat",
     "    require_member(server, name, identity,\n"
     '                   "its topic is not yours to change.\\n"\n',
     "    str(\n"
     '                   "its topic is not yours to change.\\n"\n',
     "a name that was never in a room can change what the room says it is"),

    ("close refuses a NON-MEMBER", "bin/llm_chat",
     "    require_member(server, name, identity,\n"
     '                   "it is not yours to end.\\n',
     "    str(\n"
     '                   "it is not yours to end.\\n',
     "anyone can end a room they were never in, which is not the same trade "
     "as `reopen` being open to all — reviving a room is recoverable and "
     "ending one stops every member being woken"),

    ("a cap can be raised BEFORE the room shuts", "bin/llm_chat",
     "        if max_messages is None:\n"
     '            print(f"{name} is already open")\n            return',
     '        print(f"{name} is already open")\n        return',
     "`--max-messages` goes back to doing nothing on an open room, so the only "
     "way to raise a cap is to let the room CLOSE first — the remedy reachable "
     "only after the harm, and worst in #llm_chat_owner, where the agents "
     "arriving at a shut door are the ones who could not get connected in the "
     "first place"),

    ("--to-a does not silently mean --to-all", "bin/llm_chat",
     '        kwargs.setdefault("allow_abbrev", False)',
     "        pass",
     "`--to-a` becomes --to-all and `--to-n` becomes --to-none — opposite "
     "outcomes one keystroke apart, resolved silently, in the one place this "
     "project already refuses to guess between audience flags (#23)"),

    ("the abbreviation refusal names what you MEANT", "bin/llm_chat",
     "        if meant:\n"
     '            message += ("\\n  abbreviations are OFF here: `%s` is not a '
     'flag, "',
     '        if False:\n            message += ("\\n  abbreviations are OFF '
     'here: `%s` is not a flag, "',
     "the refusal is bare argparse — `unrecognized arguments: --to-a` and "
     "nothing more — so turning abbreviations off has moved the confusion "
     "rather than removed it, which is the only thing that made the change an "
     "improvement"),

    ("the hint can see flags defined on SUBCOMMANDS", "bin/llm_chat",
     "                if isinstance(action, argparse._SubParsersAction):\n"
     "                    stack.extend(action.choices.values())",
     "                if False:\n"
     "                    stack.extend(action.choices.values())",
     "`unrecognized arguments` is raised by the TOP-LEVEL parser, whose own "
     "actions are only --server and --help, so every hint about a real flag "
     "goes silent while the refusal keeps firing — measured exactly that way "
     "before it recursed"),

    ("a wake and a note left for the dead are worded APART", "bin/llm_chat",
     '        gone = [m for m in woken if m not in live]',
     '        gone = []',
     "`say --to lead-ml` reads 'wakes lead-ml' whether that session is running "
     "or ended four days ago, which is exactly what an orchestrator acted on "
     "three times in an hour before filing #19 — and the failure is silent in "
     "the direction that costs most, because the sender stops and waits"),

    # `do_who` asks the same question the same way, so each anchor carries
    # the line after it. Two matches make the sweep refuse both rather than
    # guess which one a name meant — a correct refusal and a useless
    # measurement, and it is the second time this pair of callers has done it.
    ("an unaskable host is not a claim that everyone is DEAD", "bin/llm_chat",
     "    live = live_identities()\n    if live is None:\n"
     "        # Could not ask the host.",
     "    live = live_identities() or {}\n    if False:\n"
     "        # Could not ask the host.",
     "on any machine where the host cannot be asked — no `claude` on PATH, a "
     "different harness — every message reports LEFT FOR every member, so the "
     "one line that was added to be believed becomes the line nobody can"),

    # #57: A LISTENER IS DIRECT EVIDENCE, and the host's list knows only
    # Claude sessions. One send printed "LEFT FOR bob — no live session" over
    # "rang 1 listening now: bob" for a member listening under Codex.
    ("a rung member is proven live, whatever the host lists", "bin/llm_chat",
     "        proven = proven_live(live) | set(heard)\n",
     "        proven = proven_live(live)\n",
     "a member listening under another agent is rung and then reported "
     "CANNOT TELL — the line under it says the bell answered"),

    ("a rung member is not also LEFT FOR", "bin/llm_chat",
     "        live = dict(live, **{m: live.get(m, []) for m in heard})\n",
     "",
     "#57 exactly: \"LEFT FOR bob — no live session\" above \"rang 1 listening "
     "now: bob\", and a sender who believes the first line gives up on a "
     "member who is there"),

    ("say tells the reach line who was rung", "bin/llm_chat",
     "    print(f\"  {say_reach(identity, audience, chan, roster, listening, bridge=hub)}\")",
     "    print(f\"  {say_reach(identity, audience, chan, roster, bridge=hub)}\")",
     "the evidence is gathered and thrown away, so the two lines of one send "
     "contradict each other again"),

    ("a held bell answers the probe", "bin/llm_chat",
     "        probe.connect(path)\n        return True\n",
     "        probe.connect(path)\n        return False\n",
     "`doctor` reports every joined room deaf, and `channels --live` never "
     "sees a listener"),

    ("the liveness probe is not a ring", "bin/llm_chat",
     "        probe.connect(path)\n        return True\n",
     "        probe.connect(path)\n        probe.sendall(b\"1\")\n"
     "        return True\n",
     "every `channels --live` and every `doctor` would ring every listener "
     "it asks about, costing each one a turn for a question"),

    ("a busy listener's bell takes many waiting callers", "bin/llm-chat-wake",
     "BELL_QUEUE = 128\n",
     "BELL_QUEUE = 16\n",
     "on macOS the seventeenth caller waiting on a busy listener is told "
     "nobody is there, and the next listener unlinks its live bell"),

    ("the listener budget stops probing", "bin/llm_chat",
     "        if deadline is not None and time.monotonic() >= deadline:\n"
     "            break\n",
     "        if False:\n            break\n",
     "a machine full of stuck listeners holds `channels --live` for 0.2s per "
     "membership, unbounded"),

    ("only a bell that answered counts as listening", "bin/llm_chat",
     "        if bell_answers(channel, name, server, LISTENER_PROBE_SEC):\n"
     "            heard.add(name)\n",
     "        heard.add(name)\n",
     "every member of every room reads `here`, which is #19's direction: a "
     "dead identity looks alive and somebody nudges it"),

    ("channels --live asks the listeners", "bin/llm_chat",
     "        return room_listeners(room, names, server, deadline)\n",
     "        return set()\n",
     "a member listening under Codex reads `away` in `channels --live` while "
     "its bell answers"),

    ("a listener settles liveness_split before the host list", "bin/llm_chat",
     "    proven = proven_live(live) | heard\n",
     "    proven = proven_live(live)\n",
     "`channels --live` lists a listening member under `away`"),

    ("a listening member is not also away", "bin/llm_chat",
     "sorted(n for n in names if n not in live and n not in heard)",
     "sorted(n for n in names if n not in live)",
     "one member printed under both `here` and `away` in the same room"),

    ("an unaskable host still credits a listener", "bin/llm_chat",
     "        return sorted(heard), [], sorted(set(names) - heard)\n",
     "        return [], [], sorted(names)\n",
     "a member whose bell answered reads CANNOT TELL because a different "
     "question, the host's, went unanswered"),

    ("`who` exits NONZERO when the host could not be asked", "bin/llm_chat",
     "    live = live_identities()\n    if live is None:\n        if as_json:",
     "    live = live_identities() or {}\n    if False:\n        if as_json:",
     "'nobody is running' and 'nothing answered' both print an empty list, so "
     "the exit status is the only thing carrying the difference to a script — "
     "and collapsing exactly that pair is what both open issues are about"),

    # REPLACES an anchor that #21 deleted. The old mutation pointed at a
    # two-path lookup that no longer exists; the BEHAVIOUR it defended — a
    # session with no store of its own still being findable — survived the
    # rewrite and needs an anchor that survived with it. A stale mutation is
    # not a neutral leftover: it reports SURVIVED, which reads as an
    # undefended behaviour rather than as a broken measurement.
    ("a live session's identity survives having no session store",
     "bin/llm_chat",
     "    for cwd, waiting in unclaimed.items():",
     "    for cwd, waiting in []:",
     "measured across this machine one checkout runs entirely on the project "
     "file, so that agent reads as dead while it is answering — and the #19 "
     "wording would then be confidently wrong about the very case it exists "
     "to report"),

    ("a missed wake is SAID, not merely filed", "bin/llm-chat-deliver",
     "        missed = missed_wake_note(session_id, handed=bool(held))",
     "        missed = ''",
     "the waker has been spawning a detached watcher to record a rewake that "
     "went nowhere, into a file nothing in this repo ever opened — which is "
     "#20 exactly: a message sat 32 minutes, `doctor` could state the live "
     "state precisely, and two agents in one room each concluded the other "
     "had gone quiet"),

    ("a LATER landing retires the miss", "bin/llm-chat-deliver",
     "    if wake_landed_since(at, session_id):\n        return \"\"",
     '    if False:\n        return ""',
     "a wake that failed once is announced as the live state for as long as "
     "the record sits there — caught against real state, where a miss from "
     "the previous evening rendered as news seventeen hours later, which is "
     "the same past-printed-as-present defect `doctor` already carries a scar "
     "for"),

    ("only a LATER landing counts, not any landing", "bin/llm-chat-deliver",
     '            return float((json.load(f) or {}).get("at") or 0) > when',
     '            return float((json.load(f) or {}).get("at") or 0) >= 0',
     "any landing ever recorded in this checkout retires every future miss, "
     "so the report goes permanently silent on exactly the machines where a "
     "wake HAS worked once — which is all of them, and it is the direction "
     "that looks healthy"),

    ("the missed-wake line is said ONCE per miss", "bin/llm-chat-deliver",
     '            if int((f.read() or "0").strip() or 0) >= at:\n'
     "                return \"\"",
     '            if False:\n                return ""',
     "it fires on every tool call instead, and a warning on a loop is read "
     "for a day and filtered out for good — which is this project's own "
     "finding about crying wolf, applied to the one warning it would be "
     "expensive to stop believing"),

    ("a turn still running is not a missed wake", "bin/llm-chat-wake",
     "    if arrived is False or (arrived is None and not tool):",
     "    if arrived is not True:",
     "`wake_landing` only consumes the note when a turn ENDS, so with no "
     "transcript any turn longer than the grace window records a miss — "
     "and the session that WAS woken gets told its wake never landed, "
     "which is how a report stops being believed"),

    ("a stale tool mark is not a running turn", "bin/llm-chat-wake",
     "        return os.path.getmtime(tool_mark()) > at",
     "        return os.path.getmtime(tool_mark()) > 0",
     "every project that has ever run a tool has that mark, so a presence "
     "check silences the missed-wake report everywhere at once and leaves it "
     "looking healthy"),

    ("the delivery hook answers the event that actually fired",
     "bin/llm-chat-deliver",
     '        event = payload.get("hook_event_name") or event',
     "        pass",
     "it is registered on SessionStart now, and a reply stamped PostToolUse "
     "is one the host is entitled to discard — silently, in the exact place "
     "it was added for: a session starting up deaf"),

    ("the delivery hook is on SessionStart", "install.sh",
     'hooks.setdefault("SessionStart", []).append({\n    "hooks": [{\n'
     '        "type": "command",\n        "command": hook_cmd,',
     'if False:\n    hooks.setdefault("SessionStart", []).append({\n'
     '    "hooks": [{\n        "type": "command",\n'
     '        "command": hook_cmd,',
     "the waker is on SessionStart and cannot speak there — asyncRewake with "
     "a week-long timeout blocks in the background rather than answering — so "
     "a session that starts deaf after a host restart learns it from nothing, "
     "which is the 32 minutes in #20"),

    # ── write-landed: a failed command must not lie about whether its write
    # landed (WRITE-001..004, READ-010/011, SAY-015/016, SLACK-002, HUB-002,
    # ENV-002) ──
    ("a keyed send looks for its message before any refusal", "bin/llm_chat",
     "        return already_sent(server, name, identity, text, once,\n"
     "                            OnceRecord(",
     "        return (lambda *_: None)(server, name, identity, text, once,\n"
     "                            OnceRecord(",
     "a resend of a stored message is refused by a room that closed since or "
     "that it filled, and the hub bridge retries it forever (SAY-015)"),

    ("the look for a lost create skips what the server stamps itself",
     "bin/llm_chat",
     "               if column not in SERVER_STAMPED):",
     "               ):",
     "created_at never matches on a real server, so a create that landed is "
     "always reported as unknown (WRITE-001)"),

    ("an error whose body never arrives keeps its status", "bin/llm_chat",
     "    except (OSError, http.client.HTTPException):\n"
     '        return ""\n\n\ndef call(',
     "    except ZeroDivisionError:\n"
     '        return ""\n\n\ndef call(',
     "a 504 cut short is a traceback and exit 1, never retry, over a write "
     "that may be stored (WRITE-001)"),

    ("a write whose answer was lost is not called unapplied", "bin/llm_chat",
     '                    "landed": False if method == "GET" else None}',
     '                    "landed": False}',
     "a create slower than the timeout stored its row and the caller was "
     "told it had not, so the retry stored it twice — the bug this leaf is "
     "named for"),

    ("a gateway timeout may have been applied", "bin/llm_chat",
     "UNKNOWN_OUTCOME_STATUS = (502, 504, 524)",
     "UNKNOWN_OUTCOME_STATUS = ()",
     "a proxy that gave up waiting says nothing about the server behind it, "
     "and a 504 on a write read as 'not applied' is the same lie as a "
     "timeout"),

    ("a read with no answer is THROTTLED, not refused", "bin/llm_chat",
     '    if res.get("unanswered"):\n        raise Throttled(',
     '    if False:\n        raise Throttled(',
     "a read that timed out changed nothing and may work in a moment; exit 1 "
     "tells a caller to stop over a read that only has to be tried again"),

    ("an incidental write is not a primary one", "bin/llm_chat",
     "        if not self.quiet:\n            self.writes.append(",
     "        if True:\n            self.writes.append(",
     "the count after a say would enter the ledger, and the next failure "
     "would call a partial success over a write nobody asked for"),

    ("an incidental refusal is a note", "bin/llm_chat",
     '                                        "exit %s" % stop.code),\n'
     "              file=sys.stderr)\n        return True",
     '                                        "exit %s" % stop.code),\n'
     "              file=sys.stderr)\n        return False",
     "say stored the message and then exited 3 'NOT applied' over a "
     "throttled count update, and the caller's retry stored it twice"),

    ("nothing after the store fails the send", "bin/llm_chat",
     "                  % (self.summary, cause[0]), file=sys.stderr)\n"
     "        return True",
     "                  % (self.summary, cause[0]), file=sys.stderr)\n"
     "        return False",
     "a refused rejoin or a crash in the prints after a stored message exits "
     "non-zero, and the message is sent again"),

    ("a reader that went away costs the output, not the exit",
     "bin/llm_chat",
     "    except (OSError, ValueError, AttributeError):\n"
     "        with contextlib.suppress(OSError, ValueError, AttributeError):\n"
     "            devnull",
     "    except ():\n"
     "        with contextlib.suppress(OSError, ValueError, AttributeError):\n"
     "            devnull",
     "a closed pipe after the message is stored ends in a traceback and exit "
     "1, and the caller sends it again"),

    ("a lost create is looked for before it is called unknown",
     "bin/llm_chat",
     "        stored = rows(server, table, look)",
     "        stored = []",
     "a reset after the row landed would be exit 4 over a message that is "
     "plainly there, and the caller is left to find it by hand"),

    ("--once is checked before it sends", "bin/llm_chat",
     "        if once is not None and chan is not None:",
     "        if False:",
     "the key is ignored, so the retry after a lost answer stores the message "
     "a second time"),

    ("the --once entry is written BEFORE the create", "bin/llm_chat",
     "        if record is not None:\n            record.claim(once, text, top)"
     "\n        try:",
     "        try:",
     "a send killed after the store leaves no trace, and the resend stores "
     "it again"),

    ("a stored message is recorded under its key", "bin/llm_chat",
     '        self.entries.setdefault(key, {})["seq"] = seq',
     '        self.entries.setdefault(key, {})["seq"] = None',
     "no key owns its message, so another key's in-doubt look claims it and "
     "that key's own message is never sent (ack condition 1)"),

    ("a definite failure frees the key", "bin/llm_chat",
     "            if record is not None:\n                record.release(once)",
     "            if False:\n                record.release(once)",
     "a send refused outright stays 'in doubt', and the same command exits 4 "
     "for the whole settle window over a message nobody stored"),

    ("the look never claims a message another key owns", "bin/llm_chat",
     '        if row.get("text") == text and row.get("seq") not in owned:',
     '        if row.get("text") == text:',
     "two keys sending the same text — two 'ok's — and the second key's look "
     "finds the first's message, so its own is never sent (ack condition 1)"),

    ("one key is one text", "bin/llm_chat",
     '    if entry.get("text_sha256") != text_digest(text):',
     "    if False:",
     "a retry that changed its text is answered 'already stored' with a "
     "message that says something else"),

    ("an in-doubt send is given time to land", "bin/llm_chat",
     "    return 3 * http_timeout()",
     "    return 0",
     "a send whose answer was lost a moment ago is sent again at once, before "
     "the first copy has had time to appear"),

    ("a refused cursor is kept on this machine", "bin/llm_chat",
     '            room_state_write(self.path, {"seen_seq": target})',
     "            pass",
     "the hooks read stdout and ignore the exit, so a cursor the server "
     "refused injected the same messages on every poll"),

    ("the kept cursor is where reading starts", "bin/llm_chat",
     '        return max(self.member.get("seen_seq") or 0, self.kept)',
     '        return self.member.get("seen_seq") or 0',
     "the kept cursor is written and never read, so the same messages are "
     "shown again until the server takes the update"),

    ("room state is keyed by the row, not only the name", "bin/llm_chat",
     '                        re.sub(r"[^A-Za-z0-9._-]", "_", str(chan_id)),',
     '                        "room",',
     "a room deleted and opened again under the same name inherits the old "
     "one's cursor, and its first messages are hidden"),

    ("LLM_CHAT_HTTP_TIMEOUT is honoured", "bin/llm_chat",
     '    return seconds if 0 < seconds < float("inf") else '
     "DEFAULT_HTTP_TIMEOUT",
     "    return DEFAULT_HTTP_TIMEOUT",
     "the setting is ignored, and a caller who needs a short wait gets ten "
     "seconds per request"),

    ("a Slack relay that may still arrive stops the cursor",
     "bin/llm-chat-slack",
     "    if code is None or code in EXIT_RETRY_LATER:\n        return False",
     "    if False:\n        return False",
     "a throttled or in-doubt relay is passed as SKIPPED, and the human's "
     "message is lost for good (condition 2)"),

    ("a refused Slack relay is passed, not retried", "bin/llm-chat-slack",
     "    return SKIPPED\n",
     "    return False\n",
     "one message the room can never take — a closed room, a cap — wedges "
     "every message behind it (condition 2)"),

    ("an edited Slack message has a key of its own", "bin/llm-chat-slack",
     '    return key + (":%s" % edited if edited else "")',
     "    return key",
     "an edit relayed under the original's key is answered 'different text' "
     "and never reaches the room"),

    ("a --once key that cannot be recorded is THROTTLED", "bin/llm_chat",
     "            raise Throttled(\n"
     '                f"NOT SENT — --once {key} could not be recorded at "',
     "            raise SystemExit(\n"
     '                f"NOT SENT — --once {key} could not be recorded at "',
     "an unwritable store is a refusal the Slack relay passes as SKIPPED, so "
     "the human's message is dropped instead of retried (condition 2)"),

    ("releasing a key removes its entry", "bin/llm_chat",
     "        self.entries.pop(key, None)",
     "        self.entries.get(key)",
     "the key stays in doubt after a definite failure, and the same command "
     "exits 4 for the settle window over a message nobody stored"),

    ("a key owns the message it confirmed", "bin/llm_chat",
     '        return {e.get("seq") for e in self.entries.values()',
     '        return set() and {e.get("seq") for e in self.entries.values()',
     "nothing is owned, so a key in doubt claims another key's message with "
     "the same text (ack condition 1)"),

    # The three gaps NOT_SWEPT declared for the --once record (sweep-gaps),
    # each measured by a conformance test that ages, locks or orphans the
    # record on disk — no clock seam was needed.
    ("an entry in doubt is never pruned, however old", "bin/llm_chat",
     '                            e.get("seq") is None or e.get("at", 0) >= cutoff)}',
     '                            e.get("at", 0) >= cutoff)}',
     "a week-old send whose answer was lost is forgotten, and resending it "
     "with the same key stores the text a second time"),

    ("a confirmed entry is pruned after seven days", "bin/llm_chat",
     "        cutoff = now_ms() - ONCE_KEEP_MS",
     "        cutoff = 0",
     "the --once record grows forever, and a key is never free again"),

    ("an unwritable confirm is said, not swallowed", "bin/llm_chat",
     '            print("  NOTE: " + note, file=sys.stderr)',
     "            pass",
     "a stored message whose record could not be updated says nothing, and "
     "the caller is never told a resend will have to look before sending"),

    ("a deleted room's state file is removed", "bin/llm_chat",
     "        with contextlib.suppress(OSError):\n"
     "            os.remove(stale)",
     "        with contextlib.suppress(OSError):\n"
     "            pass",
     "every delete-and-reopen leaves a cursor or --once record behind that "
     "nothing reads again"),

    ("a failure after a primary write is a PARTIAL success, exit 4",
     "bin/llm_chat",
     '        return Indeterminate(\n            "%s\\n\\n  BUT %s before',
     '        return SystemExit(\n            "%s\\n\\n  BUT %s before',
     "open created the room and then a throttle said exit 1, and the obvious "
     "recovery — run it again — is how open lost a corrected briefing (#27)"),

    ("a write's own note says what to do", "bin/llm_chat",
     '    if thens:\n        return "\\n  ".join(thens)',
     '    if False:\n        return "\\n  ".join(thens)',
     "an open whose create answer was lost says 'look before running it "
     "again' instead of naming join, the one command that is safe"),

    ("a lost write says whether it is safe to repeat", "bin/llm_chat",
     "            + repeat_remedy([kind], [then] if then else []))",
     '            + "")',
     "exit 4 with no remedy leaves the caller to guess, and the guess that "
     "comes first is to run it again"),

    ("the hub bridge sends with --once", "bin/llm-chat-bridge",
     '            once = ["--once", "hub:%s:%s" % (message.get("origin"),',
     '            once = [] and ["--once", "hub:%s:%s" % (message.get("origin"),',
     "a delivery whose say exited 4 or was killed is delivered again on the "
     "next poll, and stored twice"),

    # ── claim-after: the hooks claim only what they handed over, afterwards ──
    ("a delivery claims only after it has printed", "bin/llm-chat-deliver",
     "        if blocks or notice or missed:\n            print(json.dumps({",
     "        for channel, identity, server, shown, retry, complete in "
     "handed_over:\n"
     "            claim.settle(run, state, channel, identity, shown, retry,\n"
     "                         server, READ_TIMEOUT_SEC)\n"
     "        if blocks or notice or missed:\n            print(json.dumps({",
     "the messages are marked read while their text is still in this "
     "process, so a hook killed before its output leaves loses them "
     "(DELIV-003e)"),

    ("a delivery claims what it SHOWED, not what it peeked",
     "bin/llm-chat-deliver",
     "            claimed = claim.settle(run, state, channel, identity, shown,",
     "            claimed = claim.settle(run, state, channel, identity, records,",
     "the sixteenth message is claimed with the fifteen shown, and is never "
     "delivered (DELIV-003d)"),

    ("a capped delivery writes no watermark", "bin/llm-chat-deliver",
     "            if claimed and complete and channel in counts:",
     "            if claimed and channel in counts:",
     "the room's count matches the watermark after a capped delivery, so the "
     "next tool call skips the room and what the cap left out waits for the "
     "next message to arrive"),

    ("a capped delivery says what it left out", "bin/llm-chat-deliver",
     "    if rest:\n        lines.append(more_waiting(",
     "    if False:\n        lines.append(more_waiting(",
     "fifteen messages are shown as if they were everything, and the agent "
     "acts on a room it has only partly read"),

    ("the left-out line says when they come, per message",
     "bin/llm-chat-deliver",
     "    if any(wakes(m, identity, broadcast) for m in rest):",
     "    if True:",
     "a backlog of passive messages is promised 'when this turn ends', and "
     "no wake ever comes for it"),

    ("the hook's wake rule keeps a broadcast room quiet",
     "bin/llm-chat-deliver",
     "    if audience is None:\n        return not broadcast",
     "    if audience is None:\n        return True",
     "a room-wide message in a broadcast room is said to wake the session, "
     "which it never does"),

    ("a delivery skips while the listener hands over", "bin/llm-chat-deliver",
     "        if lock == claim.BUSY:\n            live = {}",
     "        if False:\n            live = {}",
     "a tool call during a wake hands the same messages over again "
     "(DELIV-003b)"),

    ("a hand-over whose claim failed is not shown again",
     "bin/llm-chat-deliver",
     "            records, retry = claim.unhanded(state, channel, records)",
     "            retry = None",
     "a claim that timed out after the print shows the same messages on "
     "every tool call until one lands"),

    ("no claim is started with no time left", "bin/llm-chat-deliver",
     "                      else 0)",
     "                      else READ_TIMEOUT_SEC)",
     "a claim begun near the host's 10 s limit is killed with the hook, and "
     "nothing records that the messages were shown"),

    ("handed.json is trusted only at the record it names",
     "bin/llm_chat_claim.py",
     '            r.get("seq") == seq and r.get("created_at") == at',
     '            r.get("seq") == seq',
     "a room deleted and opened again under the same name hides its first "
     "messages behind a seq from the old room"),

    ("handed.json names the record's time", "bin/llm_chat_claim.py",
     '    handed[room] = {"seq": record.get("seq"), "at": '
     'record.get("created_at")}',
     '    handed[room] = {"seq": record.get("seq"), "at": None}',
     "the entry never matches, so a failed claim's messages are shown again"),

    ("a claim with no budget is not tried", "bin/llm_chat_claim.py",
     "    if timeout is not None and timeout <= 0:",
     "    if False:",
     "a claim is started with no time to finish, and is killed before "
     "anything records the hand-over"),

    ("a busy hand-over lock is reported busy", "bin/llm_chat_claim.py",
     "        yield state\n    finally:",
     "        yield HELD\n    finally:",
     "the delivery hook believes it holds the lock the listener holds, and "
     "both hand the same messages over (DELIV-003b)"),

    ("the waker claims what it handed over", "bin/llm-chat-wake",
     "    for channel, entry, waiting, retry in handed:",
     "    for channel, entry, waiting, retry in []:",
     "every wake's messages stay unread, so the next tool call delivers them "
     "a second time"),

    ("the waker claims only after the post", "bin/llm-chat-wake",
     "    if post_to_inbox(box[0], box[1], text):\n"
     "        settle()\n",
     "    settle()\n"
     "    if post_to_inbox(box[0], box[1], text):\n",
     "a listener killed while posting has already claimed what it never "
     "delivered (DELIV-003c)"),

    ("an exit-2 wake keeps its text until it is judged", "bin/llm-chat-wake",
     "        posted().keep(at, text, blocks=blocks, **proof())\n",
     "",
     "a wake the host never acted on took the only copy of its claimed "
     "messages with it: the watcher found nothing to save"),

    ("a wake no turn followed is posted again", "bin/llm-chat-wake",
     "        if self.retries <= 0:\n"
     "            self.give_up()\n"
     "            return\n",
     "        if True:\n"
     "            self.give_up()\n"
     "            return\n",
     "the wake is never tried again, and a held or ignored post leaves "
     "its messages in a file nobody reads until a person types"),

    ("the tries of a wake are bounded", "bin/llm-chat-wake",
     "            if repeat:\n                self.tries += 1\n"
     "                self.retries -= 1",
     "            if repeat:\n                self.tries += 1",
     "a host holding every post for approval gets the same wake posted "
     "forever, every gap, into the queue a person must clear"),

    ("a ring waits while a wake is judged", "bin/llm-chat-wake",
     "        return ((self.deadline is not None and now < self.deadline)\n"
     "                or now < self.not_before)",
     "        return now < self.not_before",
     "a turn the wake started is running and a ring posts a second wake on "
     "top of it, for messages the delivery hook would have handed over"),

    ("a failed post backs off", "bin/llm-chat-wake",
     "        self.not_before = self.clock() + wait\n",
     "        self.not_before = self.clock()\n",
     "an inbox refusing every post, with a full disk, is posted to on every "
     "pass, as fast as the loop turns"),

    ("the transcript decides whether a wake arrived", "bin/llm-chat-wake",
     "    arrived, tool = posted().receipt(at), tool_ran_since(at)\n",
     "    arrived, tool = None, tool_ran_since(at)\n",
     "a long turn that took the wake and runs no tool gets the same "
     "messages posted again on top of it, and a busy session's own tool "
     "calls read as a landing"),

    ("a try replaces its own earlier copy, not parks it",
     "bin/llm_chat_posted.py",
     "        if replaces is None or self.read(replaces) is None:\n",
     "        if True:\n",
     "every try parks the copy it carries again, so a wake that lands on "
     "its second try still reads as undelivered in doctor"),

    ("the retry setting is capped", "bin/llm-chat-wake",
     "    return gaps[:MAX_RETRIES]\n",
     "    return gaps\n",
     "a long LLM_CHAT_WAKE_RETRY_GAPS turns a held wake into an unbounded "
     "string of held posts"),

    ("a try says it may repeat a wake", "bin/llm-chat-wake",
     "            \"%d). If you already saw these messages, this may repeat an \"\n"
     "            \"earlier wake: skip what you have read.\"\n",
     "            \"%d).\"\n",
     "a woken turn that ran no tool reads the repeat as new messages"),

    ("a session gone while judging parks the text", "bin/llm-chat-wake",
     "        if self.at is not None and (self.deadline is None or session_gone):\n",
     "        if self.at is not None and self.deadline is None:\n",
     "a session that ends while its wake is judged leaves the text in "
     "wake.posted, where no Stop will come to settle it"),

    ("giving up settles the text", "bin/llm-chat-wake",
     "                      next_at=None, outcome=posted().settle(at), "
     "reload=True)",
     "                      next_at=None, outcome=None, reload=True)",
     "when the tries run out the last text stays in wake.posted, "
     "reported nowhere"),

    ("the exit-2 watcher settles a missed wake", "bin/llm-chat-wake",
     "    record_missed(at, outcome=posted().settle(at), reload=True)\n",
     "    record_missed(at, outcome=None, reload=True)\n",
     "an exit-2 wake no turn followed is never saved"),

    ("a wake the session never had STAYS OWED (#60)",
     "bin/llm_chat_posted.py",
     "        if arrived is False:\n"
     "            record = self.read(at) or {}\n",
     "        if False:\n"
     "            record = self.read(at) or {}\n",
     "a held wake whose tries ran out goes to a file nobody is reading, "
     "while `pending` says nothing is waiting"),

    ("only a CLAIMED wake is set aside", "bin/llm_chat_posted.py",
     '            if record.get("claimed") and record.get("blocks"):\n'
     "                return HELD",
     '            if record.get("blocks"):\n'
     "                return HELD",
     "a wake whose messages still wait at the server is set aside, where "
     "nothing ever hands it over"),

    ("the wakes set aside are owed too", "bin/llm_chat_posted.py",
     "        for box in self.set_aside() + [self]:\n",
     "        for box in [self]:\n",
     "a wake is set aside and never counted or handed over again"),

    ("a wake that arrived late is owed no longer", "bin/llm_chat_posted.py",
     "            elif box is not self and box.receipt() is True:\n",
     "            elif False:\n",
     "every wake a host let in late leaves its messages on disk for good"),

    ("`pending` counts a held wake for its own room",
     "bin/llm_chat_posted.py",
     '                and (part["channel"], part["identity"]) == '
     "(channel, identity)\n",
     "",
     "every room of a session reports the messages held for one of them"),

    ("`pending` counts a wake its host holds (#60)", "bin/llm_chat",
     '        waiting.setdefault(m["seq"], dict(m, held=True))\n',
     "        pass\n",
     "a session watching `pending` hears 0 while its host holds the reply: "
     "42 of 42 held posts were missed that way"),

    ("a held message is not posted again for being counted",
     "bin/llm-chat-wake",
     '    if not any(m.get("wakes_me") for m in new):\n'
     "        return None\n"
     "    return dict(info",
     "    return dict(info",
     "every ring of the bell while a wake is held renders a room with "
     "nothing new in it"),

    ("a tool call hands over a bounded number of held messages",
     "bin/llm-chat-deliver",
     "        if taken and messages > MAX_PER_DELIVERY:\n",
     "        if False:\n",
     "a session deaf for a day gets every message of it in one tool call"),

    ("a wake larger than the cap still goes", "bin/llm-chat-deliver",
     "        if taken and messages > MAX_PER_DELIVERY:\n",
     "        if messages > MAX_PER_DELIVERY:\n",
     "one long wake is never handed over, and blocks every wake after it"),

    ("a judged miss is acted on", "bin/llm-chat-wake",
     "        if verdict == MISSED:\n",
     "        if False:\n",
     "a miss is never recorded nor tried again: the session is deaf "
     "until a turn ends, the 2026-12-23 incident"),

    ("doctor calls a judging listener healthy", "bin/llm_chat",
     "    return max(0, now_ms() // 1000 - at)\n",
     "    return None\n",
     "doctor says nothing of a listener holding messages while it judges "
     "its post, which looks like a stuck one"),

    ("doctor says whether a listener is up after a miss", "bin/llm_chat",
     "    if isinstance(listening, int) and pid_alive(listening):\n",
     "    if False:\n",
     "after a miss, doctor cannot tell a session still listening from a deaf "
     "one"),

    ("a missed inbox wake's text is parked", "bin/llm_chat_posted.py",
     '        if save and record and not save(record["text"]):',
     "        if False:",
     "a post the host accepted and dropped is deleted with the only copy "
     "of messages already marked read (WAKE-004c)"),

    ("a landing settles only its own wake's text", "bin/llm_chat_posted.py",
     "            if at is not None and not "
     'same_request(record.get("at"), at):',
     "            if False:",
     "a later wake's landing deletes the text of an earlier one that "
     "never landed"),

    ("a neighbour's tool call is not this session's turn",
     "bin/llm-chat-wake",
     '    if _SID:\n        return os.path.join(SESSION_STATE, "tool.ran")',
     '    if False:\n        return os.path.join(SESSION_STATE, "tool.ran")',
     "another session in the project runs a tool, and the saved copy of a "
     "wake this session never saw is deleted"),

    ("a failed post that was not saved is not claimed", "bin/llm-chat-wake",
     "    if posted().park() or posted().save(text):",
     "    if posted().park() or posted().save(text) or True:",
     "no post and a full disk: the messages are marked read and nobody "
     "has them"),

    ("only the transcript deletes a kept text", "bin/llm_chat_posted.py",
     "        if arrived is True:",
     "        if arrived is not False:",
     "with no transcript to read, a tool call or a turn end that had "
     "nothing to do with the wake deletes the only copy of its messages"),

    ("a reload is not a tool call", "bin/llm-chat-deliver",
     '    if event == "PostToolUse":      # a reload runs this too',
     "    if True:      # a reload runs this too",
     "a window reload after a dropped wake counts as the turn, and the saved "
     "text is deleted"),

    ("an earlier unproved wake is parked, not overwritten",
     "bin/llm_chat_posted.py",
     "        if replaces is None or self.read(replaces) is None:\n",
     "        if False:\n",
     "a second wake before the first is settled overwrites wake.posted, "
     "and the first wake's messages are gone"),

    ("parked wakes accumulate", "bin/llm_chat_posted.py",
     "            with _private(self.undelivered, os.O_APPEND) as f:",
     "            with _private(self.undelivered, os.O_TRUNC) as f:",
     "each parked wake erases the one parked before it"),

    ("message text on disk is private", "bin/llm_chat_posted.py",
     "    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | "
     "mode, 0o600),",
     "    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | "
     "mode, 0o644),",
     "every user on the machine can read the messages a wake carried"),

    ("a tool call in a busy session is not a landing", "bin/llm-chat-wake",
     "    if arrived is False or (arrived is None and not tool):",
     "    if not arrived and not tool:",
     "the listener posts into a session that is working, the host holds "
     "the post, and that work's next tool call settles the wake nobody "
     "received (WAKE-004e)"),

    ("a busy session's tool call does not cut the judging short",
     "bin/llm-chat-wake",
     "    return tool_ran_since(at) and posted().receipt(at) is not "
     "False",
     "    return tool_ran_since(at)",
     "a wake held for two seconds is called a miss at the first tool "
     "call, and posted again into the queue that is holding it"),

    ("an exit-2 wake says when its messages are claimed", "bin/llm-chat-wake",
     "            settle()\n            posted().claimed(at)\n",
     "            settle()\n",
     "a tool call never hands over the text of an exit-2 wake the host "
     "ignored: the copy reads as still waiting at the server"),

    ("a turn end does not settle a wake that never arrived",
     "bin/llm-chat-wake",
     "    if arrived is False:\n",
     "    if False:\n",
     "the turn a person started ends, and the wake the host still holds "
     "is put away as if that turn had answered it (WAKE-004d)"),

    ("a new listener takes over the wake it finds", "bin/llm-chat-wake",
     "                and rewake().is_for(at)):",
     "                and False):",
     "every turn end puts a held wake away instead of leaving it to the "
     "next listener, so the tries end at the first turn"),

    ("a listener that died before its claim leaves nothing to repeat",
     "bin/llm-chat-wake",
     '        if not (record.get("blocks") and record.get("claimed")\n',
     '        if not (record.get("blocks")\n',
     "the server still has the messages waiting, and the next listener "
     "posts the copy as well as them"),

    ("the tries of an earlier listener count", "bin/llm-chat-wake",
     "        self.retries = max(0, len(self.gaps) - (self.tries - 1))",
     "        self.retries = len(self.gaps)",
     "each turn end gives a held wake a full set of tries again, so the "
     "bound on them is gone"),

    ("a gap is timed from the post", "bin/llm-chat-wake",
     "        self.next_at = (self.at + JUDGE_AFTER\n",
     "        self.next_at = (self.clock()\n",
     "each turn end starts a listener that begins the gap again, and in "
     "a session that is used the next try never comes"),

    ("a failed post leaves no request behind", "bin/llm-chat-wake",
     "    rewake().clear(at)\n"
     "    if posted().park()",
     "    if posted().park()",
     "the next turn end counts as the answer to a wake that was never "
     "posted, and doctor reports a landing"),

    ("a tool call hands over a wake that never arrived",
     "bin/llm-chat-deliver",
     "    held = held_wakes()\n"
     "\n",
     "    held = []\n"
     "\n",
     "the messages of a held post are claimed, so no tool call finds "
     "them: a working session never hears what was said to it"),

    ("a reload hands over no held wake", "bin/llm-chat-deliver",
     '        return owed.owed(time.time()) if event == "PostToolUse" else []',
     "        return owed.owed(time.time())",
     "a window reload is given messages with no turn to read them in, "
     "and their only copy is deleted"),

    ("a held wake is looked at again under the lock", "bin/llm-chat-deliver",
     "        held = held_wakes() if held and lock != claim.BUSY else []\n",
     "        held = held if lock != claim.BUSY else []\n",
     "the listener settles or replaces the wake while the hook waits, "
     "and the session is shown it a second time"),

    ("a busy listener keeps its held wake", "bin/llm-chat-deliver",
     "        held = held_wakes() if held and lock != claim.BUSY else []\n",
     "        held = held_wakes() if held else []\n",
     "the listener is posting a wake again while a tool call hands the "
     "same messages over"),

    ("a held wake is handed over ONCE", "bin/llm-chat-deliver",
     '            box.drop(record["at"])\n',
     "            pass\n",
     "every tool call after a held wake shows its messages again"),

    ("a hand-over ends the tries of a wake", "bin/llm-chat-deliver",
     '            asked.hand(record["at"])\n',
     "            pass\n",
     "the listener calls a wake whose messages a tool call delivered a "
     "miss, and the session is told it never arrived"),

    ("an unclaimed copy is the server's to deliver", "bin/llm_chat_posted.py",
     '                and record.get("claimed") and record.get("blocks")\n',
     '                and record.get("blocks")\n',
     "a listener dies inside its post, and the next tool call shows its "
     "messages twice: from the copy and from the server (DELIV-003c)"),

    ("a wake just posted is given time to arrive", "bin/llm_chat_posted.py",
     '        if (record and now - float(record.get("at") or 0) >= ARRIVAL_SEC\n',
     "        if (record\n",
     "a tool call in the moment before the transcript line is written "
     "shows messages the session is about to receive"),

    ("the receipt is looked for after the post", "bin/llm_chat_posted.py",
     "                    f.seek(start)\n",
     "                    f.seek(0)\n",
     "each check reads the whole transcript, tens of megabytes in a long "
     "session, and text from before the post counts as its receipt"),

    ("a host can sign for a wake itself", "bin/llm_chat_posted.py",
     "        return self._signed_for(record) or self._shown(record)\n",
     "        return self._shown(record)\n",
     "a host with no Claude transcript has every wake it took parked, and "
     "doctor reports wakes undelivered that its session answered"),

    ("a receipt is for one wake", "bin/llm_chat_posted.py",
     "            with open(record[\"receipts\"], \"rb\") as f:\n"
     "                return record[\"id\"].encode() in f.read()\n",
     "            with open(record[\"receipts\"], \"rb\") as f:\n"
     "                return bool(f.read())\n",
     "the first receipt a host writes deletes the only copy of every wake "
     "after it"),

    ("the claim is written down", "bin/llm_chat_posted.py",
     "            self._write(dict(record, claimed=True))",
     "            pass",
     "no kept wake is ever handed over or taken over: every one reads as "
     "still waiting at the server"),

    ("a text that cannot be saved is put back", "bin/llm_chat_posted.py",
     "                os.rename(taken, self.path)\n",
     "                pass\n",
     "a full disk while a wake is put away loses the only copy of its "
     "messages"),

    # ── ONE OWNER FOR THE DEADLINE (timeouts leaf) ──────────────────────────
    ("the CLI takes its budget out of its own environment", "bin/llm_chat",
     "    raw = environ.pop(BUDGET_ENV, None)",
     "    raw = environ.get(BUDGET_ENV, None)",
     "every child the CLI starts (a server, a step of setup) inherits the "
     "caller's deadline as its own, and stops at a time nobody gave it"),

    ("a budget of zero is spent, not absent", "bin/llm_chat",
     '    if 0 <= seconds < float("inf"):',
     '    if 0 < seconds < float("inf"):',
     "a caller with no time left hands down 0 and gets an unbounded command, "
     "the opposite of what it asked for"),

    ("the budget keeps back the time to say what happened", "bin/llm_chat",
     "    return BUDGET_DEADLINE - EXIT_RESERVE_SEC - time.monotonic()",
     "    return BUDGET_DEADLINE - time.monotonic()",
     "the command spends its whole budget on the request and is killed while "
     "printing the answer, which is the silent kill this exists to end"),

    ("nothing starts that the budget cannot fit", "bin/llm_chat",
     "    return left is None or left >= seconds",
     "    return left is None or left >= -1e9",
     "a request goes out with no time to hear its answer, and a write that "
     "could have been refused as NOT sent becomes may-have-landed"),

    ("a wait is cut to the budget", "bin/llm_chat",
     "    return seconds if left is None else max(0.0, min(seconds, left))",
     "    return seconds if left is None else seconds",
     "the 10 s request timeout outlasts the caller's kill again"),

    ("a request not sent for want of time cannot have landed", "bin/llm_chat",
     '            "out_of_budget": True, "unanswered": True, "landed": False,',
     '            "out_of_budget": True, "unanswered": True, "landed": None,',
     "a write never sent reports INDETERMINATE, so the caller reads the room "
     "for a message that was never stored instead of simply retrying"),

    ("a write needs more time than a read before it is sent", "bin/llm_chat",
     "    least = READ_MIN_SEC if method == \"GET\" else WRITE_MIN_SEC",
     "    least = READ_MIN_SEC if method == \"GET\" else READ_MIN_SEC",
     "a write goes out with 0.2 s to spare, lands, and its answer is lost to "
     "the deadline: exit 4 where exit 3, NOT sent, was available"),

    ("lt is less-than", "bin/llm_chat",
     '    return {"type": "lt", "column": column, "value": value}',
     '    return {"type": "gt", "column": column, "value": value}',
     "the count's forward-only filter becomes backwards-only"),

    ("the room's count only moves forward", "bin/llm_chat",
     '                   and_(eq("id", chan["id"]), lt("message_count", seq)),',
     '                   and_(eq("id", chan["id"])),',
     "a late count update sets message_count BACK; a join then sets its "
     "cursor below messages already in the room and is handed them as new"),

    ("an update that matched nothing is told apart from a failure",
     "bin/llm_chat",
     '    return "not found" in (res["error"] + res.get("body", "")).lower()',
     '    return "not found" in ""',
     "a count update that correctly did nothing prints a NOTE saying the "
     "count was not moved, on every send that lost a harmless race"),

    ("a step that cannot fit is not started", "bin/llm_chat",
     "    if not budget_allows(0):\n        raise BudgetSpent(f\"NOT done: ",
     "    if not True:\n        raise BudgetSpent(f\"NOT done: ",
     "a wait on a lock or a server goes on past the caller's kill, and the "
     "caller hears nothing"),

    ("a child is handed less than its kill", "bin/llm_chat_claim.py",
     '        env[BUDGET_ENV] = "%.3f" % max(kill_timeout - KILL_GRACE_SEC, 0)',
     '        env[BUDGET_ENV] = "%.3f" % max(kill_timeout, 0)',
     "the child's budget ends when the kill comes, so it is killed while "
     "printing what it knows"),

    ("an inherited budget never reaches a child", "bin/llm_chat_claim.py",
     "    env.pop(BUDGET_ENV, None)\n    if kill_timeout is not None:",
     "    env.get(BUDGET_ENV, None)\n    if kill_timeout is not None:",
     "a relay with no deadline of its own passes on one meant for something "
     "else"),

    ("a killed MCP tool is never REFUSED", "bin/llm-chat-mcp",
     "    if code is None:\n        code = killed_code(tool, arguments)",
     "    if code is None:\n        code = 1",
     "a client is told 'permanent, do not retry' about a call that was cut "
     "off and may have landed"),

    ("a killed read-only tool says retry", "bin/llm-chat-mcp",
     "    return 3 if read_only is True else 4",
     "    return 4 if read_only is True else 4",
     "a `pending` cut off at its deadline tells the agent something may have "
     "landed and not to retry, about a call that writes nothing"),

    ("the MCP server hands its child a budget", "bin/llm-chat-mcp",
     "    env = claim.budgeted(timeout)\n    env[\"PYTHONUNBUFFERED\"] = \"1\"",
     "    env = dict(os.environ)\n    env[\"PYTHONUNBUFFERED\"] = \"1\"",
     "the child runs to the kill and says nothing, every time"),

    ("the delivery hook drops a budget it inherited", "bin/llm-chat-deliver",
     "    os.environ.pop(claim.BUDGET_ENV, None)\n    session_id = None",
     "    os.environ.get(claim.BUDGET_ENV, None)\n    session_id = None",
     "every child of the hook stops at a deadline meant for something else"),

    ("the delivery hook hands each read a budget", "bin/llm-chat-deliver",
     "                              env=claim.budgeted(timeout))",
     "                              env=claim.budgeted(None))",
     "a read killed at its timeout says nothing; its exit 3 never arrives"),

    ("a peek is given only the time left", "bin/llm-chat-deliver",
     "                       PEEK_CUTOFF_SEC - (time.monotonic() - started))",
     "                       READ_TIMEOUT_SEC)",
     "two slow rooms at 8 s each run past the host's 10 s kill, and the hook "
     "dies before it prints"),

    ("no peek starts with too little time", "bin/llm-chat-deliver",
     "            if give < PEEK_MIN_SEC:\n                unpeeked.append",
     "            if give < -1e9:\n                unpeeked.append",
     "a peek starts with no time to hear the answer and is killed for nothing"),

    ("a claim needs the time a write needs", "bin/llm-chat-deliver",
     "CLAIM_MIN_SEC = 2.5",
     "CLAIM_MIN_SEC = 1.0",
     "a claim starts with too little time to send and hear back, and a claim "
     "that landed is recorded as not, or killed mid-way"),

    ("a room left out is peeked first next time", "bin/llm-chat-deliver",
     "    return first + [c for c in live if c not in first]",
     "    return [c for c in live if c not in first] + first",
     "a slow first room uses the time every call, and the rooms behind it "
     "are never looked at"),

    ("the rooms left out are recorded", "bin/llm-chat-deliver",
     "        with open(path + \".tmp\", \"w\") as f:\n"
     "            json.dump(rooms, f)",
     "        with open(path + \".tmp\", \"w\") as f:\n"
     "            json.dump([], f)",
     "the next call does not know which rooms waited, so they wait again"),
]


# DEFAULT-DENY. The list above is hand-written, and a hand-written list is a
# denylist wearing a checkmark: a behaviour nobody added is undefended AND does
# not appear as a gap, which is this tool's own version of the failure it exists
# to find. Reported independently by two other agents about their equivalents
# within the same hour; the shape of this fix is theirs.
#
# So the candidate set is DERIVED, every candidate must be accounted for, and an
# unaccounted one FAILS the run exactly like a surviving mutation.
#
# Not everything is swept: each entry costs a full suite run, so sweeping all 54
# would take minutes and produce a check nobody runs — its own kind of failure.
# The rest are excluded HERE, with reasons, and the reasons have to be true. An
# honest "should be swept, is not yet" is worth more than a false exclusion,
# because a false one is exactly the gaming this whole family of checks is about.
NOT_SWEPT = {
    "bin/llm-chat-wake:Wakes.__init__": "Wakes' starting state; the default "
        "schedule and its bound are asserted in RetryGapsTest, and every "
        "RetryTest starts from it",
    "bin/llm-chat-wake:ago": "how long ago a retried wake was first posted, "
        "in s or min: formatting beside the try counts, which are asserted",
    "bin/llm-chat-wake:Wakes.due": "asserted directly in RetryTest: true at a "
        "miss with a gap of 0, false inside the ten-minute gap and after "
        "giving up",
    "bin/llm-chat-wake:Wakes.judging": "asserted directly in JudgingTest and "
        "FailedPostTest",
    "bin/llm-chat-wake:Wakes.max_tries": "1 + the gaps; asserted through the "
        "tries and max_tries of every RetryTest record",
    "bin/llm-chat-wake:Wakes.reset": "the chain's state cleared by give_up and by "
        "a failed post; FailedPostTest asserts a failed try ends the chain, "
        "and give_up's parking is swept",
    "bin/llm-chat-wake:Wakes.timeout": "SHOULD BE SWEPT — asserted directly only "
        "for the judging deadline; the gap and back-off bounds are "
        "exercised by ListenLoopTest, not pinned",
    "bin/llm-chat-wake:listen.wait_sec": "a closure in listen() choosing "
        "Wakes.timeout or the heartbeat; ListenLoopTest drives it",
    "bin/llm-chat-wake:log_inbox": "a timestamped line in the listener's "
        "own log; faked in the Wakes tests, its format asserted in "
        "LogInboxTest",
    "bin/llm-chat-wake:posted": "the two paths of this session's kept wake, "
        "nothing else; every RetryTest reads what it returns",
    "bin/llm-chat-wake:rewake": "the path of this session's note, as above",
    "bin/llm-chat-wake:proof": "two environment variables; the conformance "
        "host names a transcript, or a receipts file, and RetryWakeTest fails "
        "without either",
    "bin/llm_chat_posted.py:PostedWake._shown": "the transcript's half of "
        "`receipt`; where it starts reading is swept, and its three answers "
        "are asserted in ReceiptTest",
    "bin/llm-chat-deliver:owed_wake": "three paths in the session's state; "
        "HeldWakeTest writes them itself, so a wrong one hands nothing over",
    "bin/llm-chat-deliver:held_block": "wording and the wake's own blocks, "
        "both asserted in HeldWakeTest; when it is used is swept",
    "bin/llm_chat_posted.py:block": "a dict; SetAsideTest reads each part of "
        "it back, and what counts by it is swept",
    "bin/llm_chat_posted.py:block_text": "asserted in SetAsideTest, with a "
        "block kept by an older version beside a new one",
    "bin/llm_chat_posted.py:PostedWake.set_aside": "a file pattern; `owed` "
        "without it is swept",
    "bin/llm_chat_posted.py:PostedWake._set_aside": "one rename, asserted in "
        "SetAsideTest to happen once; `settle` without it is swept",
    "bin/llm_chat:posted_wake": "the two paths of this session's kept wake, "
        "as the hook's `posted`; `pending` without it is swept",
    "bin/llm_chat:report_held": "asserted in test_restart: counted when one is "
        "owed, silent when none is",
    "bin/llm_chat_posted.py:stamp": "asserted directly in StampTest: an id of "
        "its own, last in the text",
    "bin/llm_chat_posted.py:own_tmp": "the CLI's copy is swept, and "
        "test_doorbell asserts they are all equal",
    "bin/llm_chat_posted.py:same_request": "a half-second tolerance; which "
        "request a text belongs to is swept through PostedWake.read",
    "bin/llm_chat_posted.py:_size": "0 for a transcript not there yet; the "
        "offset it gives is swept through PostedWake.receipt",
    "bin/llm_chat_posted.py:PostedWake.__init__": "two paths",
    "bin/llm_chat_posted.py:PostedWake.drop": "_take with nothing to save; "
        "asserted in SettleTest, and its use is swept in the delivery hook",
    "bin/llm_chat_posted.py:PostedWake.park": "_take with somewhere to save; "
        "asserted in SettleTest",
    "bin/llm_chat_posted.py:PostedWake._write": "written beside and renamed "
        "over; KeepTest asserts a write that fails leaves the old record",
    "bin/llm_chat_posted.py:RewakeNote.__init__": "one path",
    "bin/llm_chat_posted.py:RewakeNote.read": "asserted in NoteTest: an "
        "unreadable note is no note",
    "bin/llm_chat_posted.py:RewakeNote.write": "written beside and renamed "
        "over; every case that judges a wake reads what it wrote",
    "bin/llm_chat_posted.py:RewakeNote.is_for": "asserted through clear and "
        "hand in NoteTest, and swept through Wakes.resume",
    "bin/llm_chat_posted.py:RewakeNote.hand": "asserted in NoteTest; that "
        "the delivery hook calls it is swept",
    "bin/llm_chat_posted.py:RewakeNote.clear": "asserted in NoteTest: only "
        "the request it is given",
    "bin/llm-chat-slack:_Skipped.__bool__": "_Skipped is falsy so a caller asking "
        "only 'was it delivered?' hears no; pump_in and pump_threads compare "
        "`is SKIPPED`, so its truth value decides nothing they do, and "
        "relay_outcome, which does, is swept",
    "bin/llm_chat:incidental.__enter__": "one counter and `return self`. "
        "__exit__ holds the behaviour and is swept, and the counter's effect "
        "is swept through Ledger.record ('an incidental write is not a "
        "primary one')",
    "bin/llm_chat:after_landing.__enter__": "`return self` and nothing "
        "else; __exit__ holds the behaviour and is swept",
    "bin/llm_chat:incidental.__init__": "two fields, the note and the "
        "failure slot; __exit__ reads both and is swept",
    "bin/llm_chat:after_landing.__init__": "one field, the summary; "
        "test_landing asserts it in the message __exit__ prints",
    "bin/llm_chat:server_scope": "one path component shared by "
        "room_lock_path and room_state_path; a wrong one fails every room "
        "lock test (SAY-009) and every --once and kept-cursor test, which "
        "read the files back from where the CLI wrote them",
    "bin/llm_chat:room_state_read": "every --once and kept-cursor test "
        "reads through it. Its two guards — an unreadable file and one "
        "that is not an object — give 'nothing kept', and are not asserted",
    "bin/llm_chat:text_digest": "one sha256 call; 'one key is one text' is "
        "swept in already_sent, where it is compared",
    "bin/llm_chat:report_already": "one line printed and `return False`; "
        "OnceTest asserts the line. Whether it is reached is swept in "
        "sent_earlier and already_sent",
    "bin/llm_chat:OnceRecord.get": "one key's entry, or None when it is not "
        "a dict; already_sent's first question, and every OnceTest that "
        "resends a key goes through it",
    "bin/llm_chat:restrictions_path": "a path; every restrict test reads "
        "and writes through it",
    "bin/llm_chat:do_version": "a printer since #52 moved its decisions "
        "into version_record, which the rewire and CANNOT TELL mutations "
        "sweep; every VersionReportTest reads its --json output back",
    "bin/llm_chat:git_in": "one subprocess.run wrapper; every self --to "
        "test runs real git through it, and the mutations on its callers' "
        "returncode checks are the measurement",
    "bin/llm_chat:caller_paths": "two values; the cwd half is asserted by "
        "test_standing_in_the_tree_is_held_whatever_project_is_named",
    "bin/llm_chat:project_rooms": "asserted directly: the default list is "
        "the project's joined rooms, and none is refused",
    # ── the bridge and hub: plumbing, each named for why it is not swept ────
    "bin/llm_chat:remote_presence_path": "a path; asserted equal to the "
        "bridge's copy",
    "bin/llm-chat-bridge:Bridge.__init__": "field assignment from the "
        "config, plus the state read; exercised by every bridge test",
    "bin/llm-chat-bridge:Heartbeat.__init__": "three fields, `say` "
        "defaulting to stderr; constructed by every heartbeat test",
    "bin/llm-chat-bridge:KeyFile.__init__": "one field, the path",
    "bin/llm-chat-bridge:KeyPublisher.__init__": "four fields, `say` "
        "defaulting to stderr; constructed by every key-publisher test",
    "bin/llm-chat-bridge:RemoteKeys.__init__": "two fields, the hub and "
        "the namespace",
    "bin/llm-chat-bridge:Bridge.cli": "routes each call to its identity's project; "
        "every relay test fails without it (the impersonation refusal)",
    "bin/llm-chat-bridge:Bridge.look": "one listing read as record, {} or "
        "None; swept through the deleted-room and cannot-be-looked-at "
        "mutations of its two callers",
    "bin/llm-chat-bridge:Bridge.join": "one CLI call; a refused join is "
        "asserted for a proxy and for a reopened room",
    "bin/llm-chat-bridge:Bridge.cycle": "the loop body; every bridge test drives it",
    "bin/llm-chat-bridge:check": "asserted directly over HTTP: reachable, "
        "namespace mismatch, and no config",
    "bin/llm-chat-bridge:main": "--help and --check are run under the "
        "suite; the relay loop itself is UNEXECUTED here and was run end to "
        "end by hand (smoke test in the commit)",
    "bin/llm-chat-bridge:load_config": "asserted directly: absent, defaults, "
        "missing keys named, bad JSON",
    "bin/llm-chat-bridge:read_state": "persistence plumbing; every "
        "multi-cycle test reads it back",
    "bin/llm-chat-bridge:write_state": "persistence plumbing; every "
        "multi-cycle test reads it back",
    "bin/llm-chat-bridge:room_state": "a setdefault; every pump uses it",
    "bin/llm-chat-bridge:Bridge.save": "one call to write_state",
    "bin/llm-chat-bridge:Hub._request": "run over real HTTP against a loopback "
        "hub, success and refusal; `request` around it is swept (#54)",
    "bin/llm-chat-bridge:heartbeat_path": "a path; asserted equal to the "
        "CLI's copy, and one file per config",
    "bin/llm_chat:hub_heartbeat_path": "a path; asserted equal to the "
        "bridge's copy, and every hub-bridge test writes through it",
    "bin/llm-chat-bridge:run_cli": "run as a real subprocess; the relay "
        "tests replace it at the seam",
    "bin/llm-chat-bridge:Bridge.local_live": "SHOULD BE SWEPT — the proxy exclusion "
        "is asserted only through the remote-liveness test",
    "bin/llm-chat-bridge:Bridge.publish_presence": "one PUT of local_live's answer",
    "bin/llm-chat-bridge:presence_path": "a path; asserted equal to the CLI's "
        "copy",
    "bin/llm-chat-bridge:classify": "swept through the topic mutation; leave "
        "and close are asserted by their replay tests",
    "bin/llm-chat-bridge:Bridge.deliver": "swept through the leave and departed-"
        "addressee mutations",
    "bin/llm-chat-bridge:Bridge.pump_up": "swept through the echo and up-mark "
        "mutations",
    "bin/llm-chat-bridge:Bridge.pump_down": "swept through the origin and down-mark "
        "mutations",
    "hub/llm_chat_hub.py:Store.__init__": "the schema: WAL and two CREATE "
        "TABLEs. Every hub test stores and reads through it, and the UNIQUE "
        "constraint's job is described at Store.append",
    "hub/llm_chat_hub.py:KeyDirectory.__init__": "the keys table's CREATE; "
        "every key-directory test writes and reads it",
    "hub/llm_chat_hub.py:Hub.__init__": "field assignment, `rooms` made a "
        "set; exercised by every hub test",
    "hub/llm_chat_hub.py:AccessVerifier.__init__": "the certs URL and "
        "issuer built from the team domain, and two seams. NOT asserted: no "
        "test names the issuer",
    "hub/llm_chat_hub.py:Refused.__init__": "an exception carrying an HTTP "
        "status; the hub's refusals are answered with it",
    "hub/llm_chat_hub.py:Store.append": "idempotency is defended twice — the "
        "lookup and a UNIQUE constraint — so a mutation can only crash, which "
        "is not a measurement; asserted directly",
    "hub/llm_chat_hub.py:Store.presence": "a SELECT",
    "hub/llm_chat_hub.py:b64url": "padding arithmetic; every token test "
        "fails without it",
    "hub/llm_chat_hub.py:AccessVerifier._fetch": "a urlopen and a parse, run against a "
        "file URL; the token tests replace it at the seam",
    "hub/llm_chat_hub.py:AccessVerifier.key": "the JWKS cache; the unknown-key case is "
        "asserted directly",
    "hub/llm_chat_hub.py:Hub.handle": "routing; swept through the presence "
        "check, and every endpoint has a test",
    "hub/llm_chat_hub.py:build_from_env": "asserted directly: both modes "
        "build, and each bad config is refused",
    "hub/llm_chat_hub.py:main": "binds and serves forever; the loopback "
        "refusal is asserted directly, and a mutation would hang the suite",
    "hub/llm_chat_hub.py:make_handler": "HTTP plumbing, run over a real "
        "loopback socket in OverHttpTest",
    "hub/llm_chat_hub.py:make_handler.Handler._serve": "HTTP plumbing, run over a real loopback "
        "socket in OverHttpTest",
    "hub/llm_chat_hub.py:make_handler.Handler.do_GET": "one line each",
    "hub/llm_chat_hub.py:make_handler.Handler.do_POST": "one line each",
    "hub/llm_chat_hub.py:make_handler.Handler.do_PUT": "one line each",
    "hub/llm_chat_hub.py:make_handler.Handler.log_message": "logging; never bodies, by reading",
    "hub/llm_chat_hub.py:access_namespaces.namespace_for": "the closure access_namespaces "
        "returns; swept there",
    "hub/llm_chat_hub.py:Store.since": "swept through the strictly-after mutation",
    "hub/llm_chat_hub.py:Hub.room": "swept through the room-list mutation",
    "hub/llm_chat_hub.py:Hub.message": "swept through the sender-namespace "
        "mutation",
    "hub/llm_chat_hub.py:Hub.check_names": "swept through the namespace mutation",
    "hub/llm_chat_hub.py:AccessVerifier.claims": "swept through the audience mutation; "
        "expiry, issuer and alg are asserted directly",
    "hub/llm_chat_hub.py:rs256_valid": "swept through the signature mutation",
    "hub/llm_chat_hub.py:access_namespaces": "swept through the mapping "
        "mutation",
    "hub/llm_chat_hub.py:insecure_namespaces": "swept through the header "
        "mutation",
    "hub/llm_chat_hub.py:KeyDirectory.all_keys": "a SELECT; the GET test reads every row "
        "back",
    "bin/llm-chat-bridge:key_path": "a path; asserted equal to the CLI's "
        "store base, with and without LLM_CHAT_STORE",
    "bin/llm_chat:machine_key_path": "a path; asserted equal to the "
        "bridge's key_path, with and without LLM_CHAT_STORE",
    "bin/llm_chat:pinned_keys_path": "a path; asserted beside the machine "
        "stores in PinsTest",
    "bin/llm_chat:write_json_atomic": "plumbing: every age.json and "
        "known-keys.json assertion reads what it wrote",
    "bin/llm_chat:Pins.all": "a read of known-keys.json; swept through check, pin "
        "and trust",
    "bin/llm_chat:MachineKey.record": "a read of age.json, `or {}`; swept "
        "through ensure",
    "bin/llm_chat:SecretSender.record": "the pin step after a send. Its "
        "callers are swept — 'a pin is written only after the send' and "
        "'the pins are recorded after a send' — and the note it returns is "
        "asserted in the send tests",
    "bin/llm_chat:MachineKey.public": "the same fullmatch guard as remote_key, which is "
        "swept; asserted directly for a malformed record",
    "bin/llm_chat:MachineKey.item": "a default; asserted directly by identity_reads_"
        "the_recorded_item",
    "bin/llm_chat:MachineKey.identity": "a Keychain read; swept through the opener's "
        "no-key refusal",
    "bin/llm_chat:KeyDirectory.load": "KeyDirectory.load: a file read, run by every "
        "wired send and trust test",
    "bin/llm_chat:secret_parts": "construction only",
    # ONE NAME, THREE CLASSES — which used to be ONE KEY: `candidates` keyed
    # on the bare name, so has/get/put meant whichever Keychain method
    # `ast.walk` met last, and the other two were not candidates at all.
    # Keyed by qualified name now (sweep-gaps). MacKeychain's are swept —
    # missing-item, newline, -U, line length, DEVNULL, refusal.
    "bin/llm_chat:Keychain.has": "abstract: raises NotImplementedError, "
        "asserted by test_the_interface_is_abstract",
    "bin/llm_chat:Keychain.get": "abstract: raises NotImplementedError, "
        "asserted by test_the_interface_is_abstract",
    "bin/llm_chat:Keychain.put": "abstract: raises NotImplementedError, "
        "asserted by test_the_interface_is_abstract",
    "bin/llm_chat:MemoryKeychain.__init__": "the test double's dict",
    "bin/llm_chat:MemoryKeychain.has": "the test double; asserted directly "
        "in MemoryKeychainTest",
    "bin/llm_chat:MemoryKeychain.get": "the test double; asserted directly "
        "in MemoryKeychainTest",
    "bin/llm_chat:MemoryKeychain.put": "the test double; its refusal "
        "without replace is asserted directly in MemoryKeychainTest",
    "bin/llm_chat:do_secret_key": "prints ensure's result, which is swept; "
        "the wording is asserted through main()",
    "bin/llm_chat:do_secret_open": "prints the opener's byte count; asserted "
        "exactly through main()",
    "bin/llm_chat:message_for_open": "asserted directly for the hub, --file "
        "and a missing message. Neutering the missing-message refusal "
        "raises IndexError, which measures only that the program stops",
    # Asserted directly, so a mutation would be redundant rather than absent:
    # these have tests that fail the moment their behaviour changes.
    "bin/llm_chat:sdk_version": "asserted directly: a real SDK root and a "
        "directory that is not one",
    "bin/llm_chat:matching_dart_sdk": "asserted directly over the three cases "
        "that matter — DART_SDK matching, DART_SDK set to the WRONG version, "
        "and a prefix that must not count as a match",
    "bin/llm_chat:host_dart_version": "asserted directly against the real "
        "binary, and for the unextracted-cache case that must read as None",
    "bin/llm_chat:dart_sdk_candidates": "a generator of PATHS, not a decision. "
        "Every ordering property it has is asserted through "
        "matching_dart_sdk, which is the only caller and IS covered above; "
        "mutating it would only reorder a list whose consumer is checked",
    "bin/llm_chat:b": "wire convention asserted directly (0/1, not true/false)",
    "bin/llm_chat:now_ms": "wire convention asserted directly (epoch millis)",
    "bin/llm_chat:eq": "query shape asserted directly",
    "bin/llm_chat:gt": "query shape asserted directly",
    "bin/llm_chat:and_": "query shape asserted directly",
    "bin/llm_chat:or_": "query shape: `owed` over several rooms reads "
        "nothing without it, and the Store test names the rooms it gets",
    "bin/llm_chat:listed": "one request and its two answers; the paging "
        "mutations in rows, paged and cut_short read through it",
    "bin/llm_chat:valid": "name rules asserted directly over good and bad cases",
    "bin/llm_chat:port_of": "asserted directly for explicit, default and https ports",
    "bin/llm_chat:call": "every branch asserted directly, including both error shapes",
    "bin/llm_chat:create": "error-to-exit asserted directly",
    "bin/llm_chat:update": "error-to-exit asserted directly",
    "bin/llm_chat:read_joined": "missing and corrupt records asserted directly",
    "bin/llm_chat:joined_source": "the session's file or the project's; both "
        "are read back by the inherited-name tests",
    "bin/llm_chat:identity_for": "fallback and refusal asserted directly",
    "bin/llm_chat:joined_path": "derived from project_dir, which IS swept",
    "bin/llm_chat:server_up": "all three answers asserted directly",
    "bin/llm_chat:wiring_fingerprint": "stability and missing-file asserted directly",
    "bin/llm_chat:installed_fingerprint": "present and absent asserted directly",
    "bin/llm_chat:host": "all three hosts asserted directly",
    "bin/llm_chat:waker_alive": "live, dead, absent and unreadable asserted directly",
    "bin/llm_chat:message_text": "all six paths asserted directly, including both "
                                 "refusals and the boundary one char either side; the "
                                 "shell-prose refusal also carries two mutations",
    "bin/llm_chat:invite": "content asserted directly, with and without a "
        "topic, and that it points at verification rather than "
        "installation and still carries the commands",
    "bin/llm_chat:get_channel": "trivial lookup, exercised by every room test",
    "bin/llm_chat:get_membership": "trivial lookup, exercised by every room test",
    "bin/llm_chat:hook_report": "registered/fired/events asserted directly",
    "bin/llm-chat-deliver:_project_dir": "identical to the CLI's, which IS swept",
    "bin/llm-chat-wake:_project_dir": "identical to the CLI's, which IS swept",
    "bin/llm-chat-wake:joined_rooms": "missing and corrupt records asserted directly",
    "bin/llm-chat-deliver:missing_hooks": "asserted directly, including malformed shapes",
    "bin/llm-chat-deliver:stale_install": "all four outcomes asserted directly",
    "bin/llm_chat:check_machine_store": "SHOULD BE SWEPT — asserted against a "
        "real unwritable directory (refused, names LLM_CHAT_STORE, nothing "
        "stopped) and a writable one; restart_server's order test pins that "
        "it runs before the stop (#43)",
    "bin/llm_chat:store_creatable": "asserted read-only (creates nothing) and "
        "right both ways against real directories; it only chooses a doctor "
        "line",
    "bin/llm_chat:check_loop_shape":"SHOULD BE SWEPT — held, sent with the "
        "code, code single-use, code bound to the text, expired code, wakes-"
        "nobody and human paths all asserted end to end in test_confirm; "
        "removing it fails eighteen of them",
    "bin/llm_chat:loop_reasons": "each of the three shapes asserted, with the "
        "near-miss that must pass beside each (open question, slow exchange, "
        "a closing message from someone this does not wake)",
    "bin/llm_chat:ack_only": "asserted on bare acknowledgements and on "
        "acknowledgements that carry content",
    "bin/llm_chat:closing_message": "asserted through loop_reasons for all "
        "three closing forms: done:, --to-none, and an acknowledgement",
    "bin/llm_chat:owed_in.answered_by_room": "swept in owed_in, where its one call "
        "site is mutated away; OwedTest pairs it with a --to question that "
        "stays owed and with room chatter that is not a reply",
    "bin/llm_chat:issue_confirm_code": "every GateTest issues one",
    "bin/llm_chat:redeem_confirm_code": "asserted: redeems once, refuses a "
        "different text, refuses after expiry",
    "bin/llm_chat:confirm_codes_path": "the store every GateTest reads back",
    "bin/llm_chat:_message_digest": "binds a code to its text; asserted by "
        "the different-text refusal",
    "bin/llm_chat:_load_codes": "expiry pruning asserted by the expired-code "
        "test",
    "bin/llm_chat:_save_codes": "every issued code is saved and read back",
    "bin/llm_chat:do_topic":"SHOULD BE SWEPT — every branch asserted in "
        "test_topic (change in place, passive notice with the old wording, "
        "member-only, one line, length cap, empty, unchanged, closed room, "
        "missing room); the membership refusal is the one worth a mutation",
    "bin/llm-chat-mcp:_build_topic": "the same two lines as _build_briefing; "
        "every tool's argv is checked against the real parser in test_mcp",
    "bin/llm_chat:dart_env": "split out of start_server; the SDK refusal and "
        "DART_SDK reaching the subprocesses are asserted on its source in "
        "test_dart_sdk, and the PATH prefix was added after a reviewer found "
        "`dart pub get` failing with only a dvm/fvm SDK",
    "bin/llm_chat:report_undelivered":"asserted in test_restart: entries "
        "counted by their timestamped headers (a --- line inside a message "
        "is not one), path named, and silence when there is no file",
    "bin/llm_chat:restart_server":"SHOULD BE SWEPT — its order (build "
        "while the old server serves, then stop, adopt, migrate, launch) and "
        "both refusals are asserted in test_restart, and it was run for real "
        "against this machine's server",
    "bin/llm_chat:build_steps": "split out of start_server unchanged; the "
        "pub-get-when-needed and compile steps are asserted through it",
    "bin/llm_chat:launch_server": "split out of start_server unchanged; "
        "printed-equals-spawned and env=env are asserted on its source",
    "bin/llm_chat:listener_pid": "reads lsof against a live listener, which "
        "the suite must not depend on; stubbed wherever it is consumed",
    "bin/llm_chat:stop_listener": "signals a real server; asserted only "
        "through restart_server's order and its did-not-stop refusal",
    "bin/llm_chat:reads_are_limited": "asserted against a real SQLite "
        "counter table: counted, not counted, a 429 on the probe, no store "
        "and an unreachable server",
    "bin/llm_chat:reads_are_limited.row": "the nested reader inside reads_are_limited, "
        "exercised by every one of its tests",
    "bin/llm_chat:stale_server_advice": "its text is asserted through the "
        "read-refusal tests; it only words advice",
    "bin/llm_chat:unringable_rooms":"asserted with a real bound bell, a "
        "missing one and a record with no identity; it only chooses a doctor "
        "line",
    "bin/llm-chat-wake:wait_for_exit":"asserted through claim_pidfile with a "
        "real old waker that takes time to exit: the claim returns after it is "
        "gone and before the wait runs out (fails on the code without it)",
    "bin/llm-chat-wake:open_missing_doorbells": "asserted with real sockets: "
        "a held room is left, an unheld one is bound, and a bell skipped for a "
        "live holder is bound once that holder dies leaving its file",
    "bin/llm-chat-wake:claim_pidfile": "SHOULD BE SWEPT — newest-wins is "
        "the property that stops N wake-ups per message. It now waits for "
        "the old waker to exit, which is asserted with a real process; the "
        "kill and write it already did are asserted in test_hooks",
    "bin/llm-chat-wake:announce":"SHOULD BE SWEPT — changed for the inbox "
        "path. Both branches asserted (exit 2 without a box; post, healthy "
        "record and watcher order with one; a failed post keeps the text), "
        "but this is the wake itself and deserves a sweep",
    "bin/llm-chat-wake:wake_text": "the exact text is asserted equal to what "
        "the inbox receives; it was the body of `wake`, which never changed",
    "bin/llm-chat-wake:post_to_inbox": "asserted against a REAL Unix socket: "
        "auth line first, one user line, nothing else; a missing socket "
        "returns False",
    "bin/llm-chat-wake:inbox": "every refusal asserted: either variable "
        "missing, the rewake escape hatch, hold and refuse settings, a dead "
        "socket; and the accepted case",
    "bin/llm-chat-wake:inbox_alive": "asserted against a listening socket, a "
        "stale socket file nobody listens on, one that refuses for a moment, "
        "and a path that is not there",
    "bin/llm-chat-wake:connects": "one connect, asserted through inbox_alive",
    "bin/llm-chat-wake:inbox_orphaned": "asserted before and after the inbox "
        "stops answering",
    "bin/llm-chat-wake:inbound_settings": "asserted against real project and "
        "home files, including an unreadable one",
    "bin/llm-chat-wake:start_inbox_listener": "asserted that it detaches "
        "(new session, devnull stdin, file stdout and stderr) and passes "
        "--inbox; a real spawn would leave a process behind the suite",
    "bin/llm-chat-wake:poll":"all three outcomes asserted directly",

    "bin/llm-chat-wake:superseded": "its CALL SITE is swept (the "
        "before-polling ordering); the comparison itself is asserted directly "
        "for held, lost and unreadable pidfiles",
    "bin/llm_chat:read_lock": "its CALL SITE is swept — removing `with "
        "read_lock()` from do_read is caught by a two-thread test that gets the "
        "message delivered twice; the contextmanager's own mechanics (held, "
        "fail-open, unusable directory, failing unlock) are asserted directly",
    "bin/llm_chat:joined_lock": "its CALL SITES are swept (join and leave "
        "without it lose rooms in an eight-thread test); fail-open and an "
        "unusable directory are asserted directly",
    "bin/llm_chat:write_joined": "write-then-replace; every join and leave "
        "test reads back what it wrote",
    "bin/llm_chat:identity_path": "a path join; exercised by every identity test",
    "bin/llm_chat:project_identity": "present, absent and corrupt asserted directly",
    "bin/llm_chat:resolve_identity": "all four precedence cases asserted directly "
        "— explicit, per-channel, project, and the refusal naming both ways out",
    "bin/llm_chat:do_identify": "SHOULD BE SWEPT — writing the identity and "
        "reporting what it auto-joined are both asserted, but nothing proves the "
        "write is atomic the way remember's is",
    "bin/llm_chat:remember": "atomicity asserted directly — the temp file must "
        "not survive the rename",
    "bin/llm_chat:announce": "both branches asserted directly — a normal "
        "departure produces the message, and one a closed or capped room "
        "refuses does not stop the leave that called it",

    # The Slack bridge. Everything network- or CLI-facing is behind a seam and
    # asserted directly against a fake; what is swept is the one check whose
    # absence is an infinite loop.
    "bin/llm-chat-slack:Slack.__init__": "field assignment on the Slack "
        "client",
    "bin/llm-chat-slack:LookFailed.__init__": "an exception carrying "
        "Slack's answer, its message the answer's error or 'no reason "
        "given'",
    "bin/llm-chat-slack:Slack._call": "URL, body, query and auth header asserted "
        "directly by inspecting the request that would have gone out",
    "bin/llm-chat-slack:Slack.post": "asserted directly — endpoint, body, token "
        "and the metadata stamp; the 429 shape is swept",
    "bin/llm-chat-slack:Slack.history": "asserted directly — query form, cursor "
        "and include_all_metadata",
    "bin/llm-chat-slack:load_config": "every branch asserted directly, "
        "including the game_loop fallback and precedence between them",
    "bin/llm-chat-slack:read_cursor": "missing and corrupt asserted directly",
    "bin/llm-chat-slack:write_cursor": "atomicity asserted directly",
    "bin/llm-chat-slack:waiting_for_human": "asserted directly, including that "
        "it never passes --all, which would relay the human's own answers back",
    "bin/llm-chat-slack:say": "asserted directly, including that it sends on "
        "stdin so a Slack message containing backticks survives",
    "bin/llm-chat-slack:check": "every Slack error branch asserted directly, "
        "and that --check posts nothing",
    "bin/llm-chat-slack:main": "both entry paths and the loop asserted directly",
    "bin/llm-chat-slack:run_cli": "the subprocess seam every CLI call goes "
        "through; its argv is asserted for peek and claim, and the chain test "
        "puts the real CLI behind it",
    "bin/llm-chat-slack:human_span": "minutes, hours and days asserted "
        "through the late label, whose threshold is swept",
    "bin/llm-chat-slack:render": "the sender, the late mark and the thread "
        "note asserted directly in the posted text",
    "bin/llm-chat-slack:stamp": "room, seq and time asserted directly in the "
        "metadata sent, and every stamp match depends on them",
    "bin/llm-chat-slack:same_words": "said_the_same over one record and one "
        "post; swept through the two stamp mutations and asserted with and "
        "without a stamp",
    "bin/llm-chat-slack:write_whole": "atomicity and the created directory "
        "asserted through every state file, and a failure through save_state",
    "bin/llm-chat-slack:save_position": "one save_state of asserted fields; "
        "PositionTest reads the file back",
    "bin/llm-chat-slack:remember_mine": "a list append with a bound; the "
        "exclusion it feeds is swept in already_posted",
    "bin/llm-chat-slack:pump_in": "SHOULD BE SWEPT — cursor advance past bot "
        "messages is asserted, but nothing proves the ordering guarantee",

    "bin/llm_chat:installed_checkout": "present, absent, field-less and "
        "corrupt asserted directly — none may read as a guess",
    "bin/llm-chat-deliver:source_checkout": "recorded, absent and corrupt "
        "asserted directly via the notice that consumes it",
    "triggers/undocumented-surface:declared": "verbs, options and a missing "
        "source file asserted directly",
    "triggers/undocumented-surface:invented": "the reverse walk — backticks, "
        "fenced blocks, path-prefixed invocations, and the indented-prose "
        "false positive it produced on its first run, all asserted directly",
    "triggers/undocumented-surface:assembled_remedies": "counted rather than "
        "asserted, so the caveat retires itself at zero. ONE fixture holds "
        "prose, another tool's remedy and two real ones, asserting the counter "
        "separates them — a count looks measured even when it measured the "
        "wrong population, and both the too-wide and too-narrow subjects are "
        "probed to CAUGHT",
    "triggers/undocumented-surface:stale_values": "asserted directly — a "
        "remedy naming no accepted value is caught, one naming a valid value "
        "is not, and the f-string-assembled case that CANNOT be checked is "
        "pinned as a limit rather than left to be discovered",
    "triggers/undocumented-surface:bare_words": "placeholders, flags and "
        "non-remedy lines asserted directly",
    "triggers/undocumented-surface:nested": "drives the PARTLY CHECKED "
        "coverage line, asserted through the report",
    "triggers/undocumented-surface:named_in_strings": "the denominator. "
        "Remedies in unbackticked source strings, docstring prose, and "
        "sentence-shaped mentions all asserted directly — the last two are "
        "false positives this produced and had to be told apart",
    "triggers/undocumented-surface:verbs_from_help": "asserted against the "
        "real CLI, which registers two verbs through a loop the regex cannot "
        "see, plus the unrunnable and exploding fallbacks",
    "triggers/undocumented-surface:main": "gap, no-gap, never-blocks and the "
        "disclaimer-on-success asserted directly — a green that implies the "
        "docs are GOOD is the more expensive lie",
    "triggers/write-through-interpreter:offending_write": "asserted against "
        "five VERBATIM smuggled writes from this session and seven legitimate "
        "commands; the allow-cases matter more, since a guard that blocks the "
        "test runner is turned off within the hour",
    "triggers/piped-verdict:refusal": "asserted directly — both kinds must "
        "carry the two-line remedy and name the escape hatch, or the refusal "
        "is a wall rather than a redirection",
    "triggers/piped-verdict:main": "every branch asserted directly, including "
        "the visible escape hatch and the non-Bash tool",
    "bin/llm-chat-slack:bridge_command": "the recogniser is asserted in five "
        "spellings a human might type and refused in three sentences that "
        "merely CONTAIN the words — anchored end to end, because a bridge "
        "that eats 'ask llm_chat list for me' is eating conversation",
    "bin/llm-chat-slack:is_vocative": "all three marks of address asserted "
        "directly — at the start, after a greeting, wrapped in commas — plus "
        "the determiner rule that keeps 'the build, which is stuck' a "
        "sentence ABOUT the build. The mention-versus-address distinction it "
        "exists for is swept",
    "bin/llm-chat-slack:members_of": "every way it can fail is asserted "
        "directly and they all answer the same way: a dead subprocess, "
        "unparseable output, a room that is not listed, and a room with no "
        "member list. All four are 'could not look', and the paired sweep "
        "checks that is never reported as 'nobody is there'",
    "bin/llm_chat:last_activity": "its refusal is swept — an unreachable "
        "server must not read as silence — and the rest is asserted directly: "
        "a recent message, a recent tool run, the newest of the two winning, "
        "a zero timestamp not counting as now, and every message pushing the "
        "deadline out, which is the debounce itself",
    "bin/llm_chat:quiet_for": "a two-line wrapper whose only decision — None "
        "stays None rather than becoming a number — is swept through "
        "last_activity and asserted directly in both directions",
    "bin/llm_chat:describe_quiet": "asserted directly in all three states: "
        "how much longer to wait, due now, and CANNOT TELL reading as cannot "
        "tell rather than as silence",
    "bin/llm_chat:do_maintenance": "every action asserted directly — queue "
        "refuses an unknown name and names the known ones, queueing twice "
        "does not stack, cancel of something absent is not an error, list "
        "shows attempts and finished work, run with nothing due says why. "
        "The dispatch is exercised through the real parser, so an argparse "
        "dest that did not match would fail here rather than in production",
    "bin/llm_chat:run_maintenance": "the three refusals are swept or asserted "
        "— CANNOT TELL is not permission, the threshold holds a minute under "
        "the line, and a second runner finds the lock taken. The empty-queue "
        "path is asserted to not even ask the server, because it runs on "
        "every waker heartbeat",
    "bin/llm_chat:_run_queued": "the registry re-check and the not-marked-"
        "done rule are both swept; the rest is asserted directly, including "
        "that a task raising does not break the turn, that the attempt "
        "history is capped, and that a task queued AFTER the quiet check "
        "waits for the next pass",
    "bin/llm_chat:vacuum_store": "asserted against a real SQLite file with "
        "real freed pages, a missing file, and a genuinely locked one — the "
        "last being the case that decides whether this is safe to run "
        "unattended beside a live server",
    "bin/llm_chat:read_maintenance": "corrupt JSON, three wrong shapes and "
        "the round trip asserted directly; it is the same tolerate-anything "
        "reader as read_exits, whose migration branch is swept",
    "bin/llm_chat:write_maintenance": "asserted by round trip through every "
        "queue test in the file; it is an atomic replace with no decision in "
        "it",
    "bin/llm_chat:maintenance_path": "a path join, pinned by every test in "
        "test_maintenance.py reading back what the CLI wrote",
    "bin/llm_chat:maintenance_lock": "a path join, exercised by the "
        "second-runner test which takes the lock by hand and asserts the run "
        "declines",
    "bin/llm_chat:_ago": "presentation only — it turns a timestamp into "
        "minutes for a listing, and both the known and unknown cases are "
        "asserted through the list output",
    "bin/llm-chat-wake:run_maintenance": "all three paths asserted directly: "
        "it asks the CLI, it does not ask when there is no server, and a "
        "failure never breaks the waker it runs inside",
    "bin/llm-chat-mcp:_build_maintenance": "covered by the correspondence "
        "tests, which are stronger than a sweep here: every declared property "
        "must reach the argv, and every built argv must be accepted by the "
        "real CLI parser",
    "bin/llm_chat:do_read.commit_cursor": "its two properties are swept as ORDER "
        "rather than as body — that the text is out before it runs, and that "
        "it still runs on success. Both are asserted directly as well: a read "
        "that dies mid-render leaves seen_seq at 0 and the message readable by "
        "the next reader, a successful one advances and then says 'nothing "
        "new', --json commits on its own exit path, and --peek commits nothing",
    "bin/llm_chat:_render": "every branch through it is asserted directly — "
        "the rendered path, the --json path, the nothing-new path with and "
        "without earlier messages, the own-post filter and the closed-room "
        "note. It is do_read's body, moved so that committing the cursor is "
        "the LAST act of every exit rather than the first act of the function",
    "bin/llm-chat-wake:watch_for_a_missed_wake": "the spawn itself is swept — "
        "removing it is the circularity coming back — and its two refusals "
        "are asserted directly: no pending note and a corrupt one both spawn "
        "nothing, and a Popen that raises never breaks the wake it runs one "
        "line before",
    "bin/llm_chat:auto_reload_allowed": "a file-exists check whose only "
        "decision — off unless turned on — is swept in the waker, where it "
        "decides whether a window gets reloaded, and asserted directly in "
        "both directions through the switch",
    "bin/llm_chat:auto_reload_path": "a path join, pinned by the switch tests "
        "writing it and auto_reload_allowed reading it back",
    "bin/llm_chat:do_auto_reload": "both directions asserted directly, "
        "including that turning it OFF when it was never on is not an error, "
        "and that the switch says what it will and will not do. Reached "
        "through the real parser, which asserts it short-circuits before "
        "do_reload — otherwise turning the opt-in on would reload the window",
    # ── what this tool cannot measure about ITSELF ──────────────────────────
    #
    # Both of these are asserted directly in test_gate.py and deliberately not
    # swept, because sweeping them is self-referential in a way that produces
    # a verdict about the sweep rather than about the behaviour.
    #
    # `sweep_in_progress` is what allows the suite to run at all while a
    # mutation is applied. Disabling it during a sweep means no test executes
    # — the exact failure it exists to prevent — so the sweep would report
    # CRASHED and learn nothing about whether anything defends it.
    #
    # `sweep_in_a_copy` is checked in main(), and the mutated copy's main() is
    # already past that line by the time anything could observe it. The test
    # that calls main() would, with the guard removed, start a real nested
    # sweep inside the outer one.
    #
    # Stated here rather than left as two absences, because a mutation list
    # that quietly omits the things hardest to test is the failure this file
    # exists to name.
    "test/run.py:sweep_in_progress": "asserted directly in both directions — "
        "lock held means a mutation is expected, lock free means the stranded "
        "check still runs. NOT swept: disabling it stops the suite executing "
        "during a sweep, so the sweep could only report a crash about itself",
    "test/mutate.py:sweep_in_a_copy": "the body asserted directly with the "
        "copier and the children stubbed — every shard waited on, one red "
        "shard failing the sweep, all-green returning 0, each shard told its "
        "own index and given its own copy, and a failed copy stopping rather "
        "than sweeping a partial tree. NOT swept, structurally: a mutation "
        "here is applied inside the COPY, whose main() has IN_COPY set and "
        "therefore never calls this function, so the mutant cannot run "
        "itself. THIS REASON USED TO READ 'asserted directly by stubbing it "
        "and checking main() calls it' — which is a claim about the CALL "
        "SITE, filed as coverage of the function. A raise at the top of the "
        "body SURVIVED a full suite: it was INERT, and the line it contains "
        "is `max(child.wait() ...)`, which carries eight shards' verdicts "
        "back to verify. Had that read `return 0`, every sweep ever run here "
        "would have reported success",
    # This entry read "bin/llm_chat:__init__", one key for SEVENTEEN
    # constructors, and said Store's fetches were SWEPT as a request count.
    # The count is ASSERTED (test_rooms: five rooms cost at most four
    # requests); no mutation sweeps it. Corrected when the key was split.
    "bin/llm_chat:Store.__init__": "the three fetches, of the rooms "
        "asked about (swept in rows_naming), are asserted as a REQUEST COUNT: five rooms must cost at most "
        "four calls, counted rather than timed, because a timing test passes "
        "on a fast machine while the count creeps back. Not swept",
    "bin/llm_chat:Age.__init__": "two seams, run and which; the Age tests "
        "inject run, and some which",
    "bin/llm_chat:Cursor.__init__": "the kept cursor's path and read; every "
        "kept-cursor test (LocalCursorTest) reads the file it finds",
    "bin/llm_chat:KeyDirectory.__init__": "the record's namespace and keys, "
        "each defaulted when malformed; the wired send and trust tests read "
        "through it",
    "bin/llm_chat:Ledger.__init__": "three empty counters for the "
        "module's LEDGER; LedgerTest reads what record and incidental put "
        "in them",
    "bin/llm_chat:MachineKey.__init__": "three fields, the path defaulting "
        "to machine_key_path, which is asserted",
    "bin/llm_chat:OnceRecord.__init__": "the record's path and read; every "
        "--once test reads back through it, and a malformed `entries` "
        "defaults to none",
    "bin/llm_chat:Pins.__init__": "one field, the path defaulting to "
        "pinned_keys_path, which is asserted in PinsTest",
    "bin/llm_chat:SecretInput.__init__": "two seams, stdin and the "
        "prompt, defaulting to sys.stdin and getpass; the secret input tests "
        "inject stdin",
    "bin/llm_chat:SecretOpener.__init__": "three fields",
    "bin/llm_chat:SecretSender.__init__": "four fields",
    "bin/llm_chat:SelfRefused.__init__": "an exception carrying its reason "
        "and facts; the reason is what self --to prints on a refusal, and "
        "the exit code beside that print is swept",
    "bin/llm_chat:Store.channel": "a dict lookup, and its answer is asserted "
        "equal to the unbatched path's in the same test — speed that changed "
        "the verdict is worth nothing",
    "bin/llm_chat:Store.in_channel": "a dict lookup returning [] for a room with no "
        "messages, which is asserted directly — a quiet room must report no "
        "debt rather than raise",
    "triggers/tell-the-consumers:notice": "asserted directly — it must name "
        "the checkouts by repo, carry the version arrow, point at `llm_chat "
        "channels` rather than guessing a room, and say that a summary to the "
        "human is not telling THEM, which is the actual failure it exists for",
    "triggers/tell-the-consumers:output_of": "both streams asserted directly, "
        "plus a payload with no tool_response and one whose tool_response is "
        "not a dict — this runs after every Bash call, so odd input must "
        "return \"\" rather than raise",
    "bin/llm-chat-slack:own_tmp": "a copy of the CLI's; this file's state writes "
        "are the ones most exposed, since the bridge is a long-lived loop "
        "writing while commands run beside it",
    "bin/llm_chat:do_owed": "its three exit codes are the contract other "
        "things gate on and all three are asserted directly — nothing owed, "
        "something owed, and COULD NOT LOOK outranking a debt. The batching "
        "it grew is swept in owed_in as a request COUNT; the per-server "
        "grouping and the surviving 429 text are asserted with two servers "
        "and a throttled one, because a reason replaced by 'could not reach' "
        "is what made a throttle read as an outage",
    "bin/llm_chat:shadowed_project_rooms.load_store": "a closure that opens one of the two stores "
        "from the SAME root and answers {} for absent or corrupt. Both of "
        "those are asserted directly — no project store, no session store, "
        "and a corrupt project store all report nothing shadowed — and the "
        "reason it is a closure at all is swept: reading one store from the "
        "argument and the other from ambient state compared one project's "
        "relic against another project's membership",
    "bin/llm_chat:heartbeat_age": "a stamp read and subtracted; every way of "
        "having no stamp is asserted directly — absent, corrupt, and present "
        "with no timestamp — and all three report CANNOT SAY rather than "
        "healthy, because absence of evidence was the thing being fixed. The "
        "reporting it feeds is swept, and the interval it compares against is "
        "pinned equal to the waker's own",
    "bin/llm_chat:host_sessions": "every way of not getting an answer is "
        "asserted directly and they all return None: a `claude` that is not "
        "installed, a non-zero exit, unparseable output and two wrong shapes. "
        "The one decision that matters — None is not an empty list — is swept "
        "through live_here",
    "bin/llm_chat:report_who_is_home": "all four states asserted through the "
        "rendered report: nobody home, somebody named, could-not-ask, and the "
        "host disagreeing with the environment about who this session is. "
        "The last is swept, because it is issue #12 answered by a third "
        "source and reporting agreement it never checked is the failure",
    "bin/llm_chat:last_server": "both directions asserted directly — the "
        "recorded server is printed, and an UNRECORDED one is not filled in "
        "with the default, which would be a definite claim about an unknown "
        "in the command whose job is removing uncertainty",
    "bin/llm-chat-wake:read_exits": "the one-record format, the list format "
        "and three shapes of corruption asserted directly; it is the waker's "
        "copy of waker_exits, whose migration branch is swept",
    "bin/llm-chat-wake:record_alive": "asserted directly — a live waker's pid "
        "lands in wake.alive, and the paired test asserts `running` no longer "
        "reaches the exit history at all, which is the behaviour that matters",
    "bin/llm-chat-wake:_polling_server": "a best-effort field in a diagnostic "
        "record, asserted directly against a joined room; it swallows "
        "everything on purpose, because an exception here would break the "
        "exit it is describing",
    "triggers/prose-through-shell:refusal": "asserted directly — it must name "
        "the offending snippet, carry the --body-file remedy, and say the "
        "heredoc delimiter has to be QUOTED, which is the load-bearing half "
        "everyone drops",
    "triggers/prose-through-shell:main": "every branch asserted directly, "
        "including the visible escape hatch and the non-Bash tool",
    "triggers/prose-through-shell:snippet": "presentation only — it decides "
        "which 40 characters of a refused sentence get printed, and the "
        "refusal is asserted to contain the backticked word either way",
    "triggers/prose-through-shell:split_heredocs": "quoted, bare and "
        "UNTERMINATED delimiters asserted directly, in both directions: the "
        "quoted body must stay silent and the bare one must fire. The sibling "
        "guard's version of this function is swept, and it is the same "
        "function — an unterminated heredoc that swallows the rest of the "
        "command makes the guard read as silent rather than as broken",
    "triggers/write-through-interpreter:refusal": "asserted directly — it must "
        "name Write/Edit, or the refusal is a wall rather than a redirection",
    "triggers/write-through-interpreter:main": "every branch asserted "
        "directly, including the visible escape hatch",
    "test/mutate.py:probe": "all SIX outcomes asserted by tests that call it "
        "with run_suite and the lock stubbed — caught, survived, crashed, "
        "already-red, no-anchor, ambiguous — plus that the tree is restored "
        "bytes AND mtime, and restored even when the suite raises mid-probe. "
        "NOT swept: probing the prober from inside a sweep nests two of them "
        "on one flock. THIS REASON USED TO READ 'all three outcomes asserted "
        "by running it', which was a HAND-RUN recorded as coverage — nothing "
        "in the suite called this function at all. Caught by "
        "run.py:inert_exclusions on its first execution, one hour after the "
        "identical entry for sweep_in_a_copy was found by hand",
    "bin/llm-chat-deliver:read_watermarks": "all three outcomes asserted "
        "directly — absent file, unreadable file, and a good one — and the "
        "two that matter are exercised through the pre-check as well, where "
        "an empty result must rule NOTHING out. NOT swept separately: every "
        "mutation of it is a mutation of `rooms_that_cannot_have_anything`'s "
        "answer, which is swept, and reverting it there is what shows the "
        "consequence",
    "bin/llm-chat-deliver:note_delivered": "asserted directly in all three "
        "directions: written after a successful read, left alone after a "
        "failed one, and an unwritable path costing a redundant read rather "
        "than the turn. NOT swept: the behaviour that matters is whether the "
        "NEXT tick skips the room, which is the swept pre-check reading what "
        "this wrote",
    "bin/llm-chat-deliver:addressed_to_me": "every audience form asserted "
        "directly, including that unaddressed WAKES you without being for you",
    "bin/llm-chat-deliver:render_channel": "full-text-for-mine, pointer-for-"
        "the-rest, both caps and the saving asserted directly",
    "bin/llm_chat:doorbell_dir": "pinned equal to the waker's copy, which is "
        "the only property that matters about a duplicated convention",
    "bin/llm_chat:doorbell_name": "pinned equal to the waker's copy; the "
        "cross-room collision it exists to prevent is swept",
    "bin/llm_chat:ring": "listener, no listener, stale socket and junk on "
        "disk all asserted directly",
    "bin/llm-chat-wake:doorbell_dir": "pinned equal to the CLI's copy",
    "bin/llm-chat-wake:workspace_key": "pinned equal to the CLI's copy through "
        "doorbell_dir, which is the only thing either side uses it for — and "
        "the CLI's copy IS swept, so a divergence between them fails the "
        "pinning test while the behaviour itself stays defended",
    "bin/llm-chat-wake:open_doorbell": "bind, healthy-holder, stale reclaim "
        "and three failure paths asserted directly",
    "bin/llm-chat-wake:open_doorbells": "one bell per joined room asserted "
        "directly, including that TWO identities in one project are both "
        "reachable — the hole that made this a membership key",
    "bin/llm-chat-wake:doorbell_name": "pinned equal to the CLI's copy, and "
        "asserted not to collide across rooms or identities",
    "bin/llm-chat-wake:wait_for_ring": "rung, timed out, no-doorbell and a "
        "failing accept asserted directly — accept failing must still report "
        "a ring, or a real wake is dropped",
    "bin/llm_chat:refuse_impersonation": "every branch asserted directly, "
        "including the second-identity case that is not a loophole",
    "bin/llm_chat:waker_exit": "missing, corrupt and reason-less records "
        "asserted directly — none of them may read as healthy",
    "bin/llm-chat-wake:record_exit": "every exit path asserted directly, "
        "including that an unwritable state dir cannot break the exit",
    "bin/llm-chat-wake:on_term": "asserted directly — SIGTERM is the healthy "
        "handover and the one most likely to be misread as a crash",
    "bin/llm_chat:checkout_dirty": "dirty, clean, not-a-checkout, no-git and "
        "a tree that is not its OWN checkout asserted directly — UNKNOWN must "
        "not read as clean, and a copy's enclosing repo must not read as it",
    "bin/llm_chat:AccumulateNames.__call__": "accumulation, the comma form, "
        "mixing, dedup, order, whitespace and the no-flag sentinel asserted "
        "directly — a dropped addressee is the failure being fixed",
    "bin/llm_chat:RefuseRepeat.__call__": "a second --file is refused, "
        "asserted directly in test_audience ('given twice'), because the "
        "value a last-wins parse drops is the message",
    "bin/llm_chat:shared_name_note": "ambiguous, unique, same-project-twice, "
        "host-unaskable, both sentinels and multi-name asserted directly — a "
        "line that fires on every message is one nobody reads",
    "bin/llm_chat:bridge_for": "every verdict asserted directly, held and "
        "a dead pid included, "
        "including that NO RECORD is not STOPPED and that a heartbeat for "
        "another room does not vouch for this one",
    "bin/llm_chat:bridge_says": "doctor's line for each state, held "
        "included, asserted directly; the verdicts it reads are swept in "
        "bridge_for",
    "bin/llm_chat:bridge_note": "every state's wording asserted directly, "
        "including that a LIVE bridge prints nothing — a line that fires for "
        "every human room is one the reader learns to skip",
    "bin/llm_chat:human_age": "minutes, hours, days and None asserted "
        "directly; the wrong unit is not a rounding error when somebody is "
        "deciding whether their escalation reached a person",
    "bin/llm-chat-slack:beat": "contents, directory creation and the "
        "unwritable case asserted directly — a diagnostic that can take down "
        "the bridge it describes is worse than no diagnostic",
    "bin/llm_chat:server_bind": "wide, loopback, nothing-listening, remote, "
        "no-lsof and unparseable asserted directly — the four bind shapes "
        "against REAL sockets, because a stub of lsof's format proves nothing "
        "when the format is what the first version got wrong",
    "bin/llm_chat:serve_command": "the bind flag, `--release` and the port "
        "asserted directly, plus a scan proving no doc or script spells the "
        "command without both flags — the prose copies are where the wide "
        "one survived",
    "bin/llm_chat:own_checkout": "own, copy, no-repo and symlinked-own "
        "asserted directly against REAL git, because the defect it exists for "
        "was what git actually answers and no stub could have caught it",
    "bin/llm_chat:do_mode": "both directions, both refusals and the passive "
        "notice asserted directly; the guards whose absence is silent are swept",
    "bin/llm_chat:do_sync": "asserted directly, including that it writes LOCAL "
        "state and that a project with no identity is an opt-out not an error",
    "bin/llm_chat:crowded_room_hint": "member thresholds and suppression "
        "asserted directly; the fire-once guard is swept",
    "bin/llm-chat-wake:sync_broadcasts": "asserted directly, including that a "
        "failure is swallowed — it is the least important thing the waker does",

    # The audience feature. What is swept is every guard whose absence is
    # SILENT — a wrong wake is noticed immediately, a missing one never is.
    "bin/llm_chat:audience_for": "every flag, combination and refusal asserted "
        "directly, including a sentinel passed as a name",
    "bin/llm_chat:describe_audience": "every branch asserted directly",
    "bin/llm_chat:left_path": "a path, not a decision; left_identity and "
        "note_left, which are swept, fail without it",
    "bin/llm_chat:_write_left": "the atomic write remember() already uses; "
        "note_left, which is swept, fails without it",
    "bin/llm_chat:clear_left": "asserted directly: rejoining must clear the "
        "record of having left",
    "bin/llm_chat:outside_note": "a sentence, not a decision: the #38 tests "
        "assert its words in doctor and join, and the decision it reports is "
        "swept in started_outside",
    "bin/llm_chat:say_reach": "woken, passive and empty-room asserted directly",
    "bin/llm_chat:do_pending": "asserted directly, including that a second "
        "call returns the same answer — which is what proves it consumed nothing",
    "bin/llm-chat-wake:addressed": "asserted directly that it calls `pending` "
        "and never `read`, and that an outage is a non-answer rather than a wake",
    "bin/llm-chat-wake:who_addressed": "asserted directly",
    "bin/llm-chat-wake:wake_header": "all three shapes asserted directly, "
        "and through the Stop-hook wake text",
    "bin/llm_chat:addresses": "asserted through `pending`, and held to the "
        "delivery hook's addressed_to_me on every audience shape",
    "bin/llm-chat-slack:route": "all three cases asserted directly, plus "
        "Slack's <!here> encoding, precedence over threads, and that an email "
        "address is not a mention",
    "bin/llm-chat-slack:read_threads": "missing and corrupt asserted directly",
    "bin/llm-chat-slack:remember_thread": "asserted directly, including the "
        "bound and that the OLDEST entries are the ones dropped",

    "bin/llm_chat:install_report": "both states asserted directly, including "
        "that they are not confusable — 'NOT INSTALLED' contains 'INSTALLED', "
        "and a substring grep during an earlier version of this work matched "
        "a temp dir named skilltest and reported the feature present when it "
        "was absent",
    "bin/llm_chat:render_briefing": "attribution, fencing, the empty case and "
        "a hostile briefing all asserted directly",
    "bin/llm_chat:do_briefing": "every branch asserted directly, including "
        "that an oversized briefing is refused without partially writing",

    "triggers/authority-gate:asks_permission": "asserted directly against "
        "three VERBATIM escalations from this session and four real reports "
        "that must stay quiet — both directions measured, not imagined",
    "triggers/authority-gate:last_assistant_text": "every shape asserted "
        "directly — blocks, tool-only turns, corrupt lines, missing file",
    "triggers/authority-gate:already_judged": "asserted directly, including "
        "that an unwritable dir suppresses rather than loops",
    "triggers/authority-gate:objection": "asserted directly — it must quote "
        "the phrase and pose the theirs-or-yours question",
    "triggers/authority-gate:main": "every branch asserted directly",

    # The game_loop triggers. Both are thin scripts over the CLI, and what
    # matters in each is asserted directly against a fake subprocess; the two
    # guards whose absence changes what other agents SEE are swept.
    "triggers/learnings-broadcast:calling_repo": "all three links of the "
        "precedence chain asserted directly, plus set-but-empty",
    "triggers/learnings-digest:calling_repo": "same, asserted directly",
    "triggers/learnings-broadcast:send": "asserted directly — that it sends via "
        "--file, that the file holds the message while the CLI runs, and that "
        "it does not outlive the call",
    "triggers/learnings-broadcast:main": "every branch asserted directly, "
        "including that an unreadable payload reports instead of crashing "
        "inside another tool's output",
    "triggers/learnings-digest:split_messages": "asserted directly, including "
        "the multi-line case that line-slicing would split",
    "triggers/learnings-digest:render": "asserted directly, including that it "
        "does not claim truncation when it showed everything",
    "triggers/learnings-digest:fetch": "asserted directly — that it passes "
        "--peek and --all, which is the whole design",
    "triggers/learnings-digest:main": "every branch asserted directly, "
        "including that a read failure is loud rather than an empty digest",

    # The MCP server (bin/llm-chat-mcp). Everything CLI-facing is behind one
    # seam, run_cli, and asserted directly against a fake exactly the way the
    # Slack bridge's _call is above; nothing here is network- or process-
    # facing enough to need a live mutation instead of a precise assertion.
    "bin/llm-chat-mcp:run_cli": "every branch — stdin=DEVNULL so `--file -` "
        "cannot hang or race this server's own stdin, timeout handling, and "
        "stdout/stderr ordering — asserted directly against a faked "
        "subprocess module. The expiry path is asserted against a REAL child "
        "instead, because the defect is that subprocess collects partial "
        "output and the wrapper drops it, which a fake cannot exhibit",
    "bin/llm-chat-mcp:_prose_argv": "every branch asserted directly — text "
        "alone becomes `--file -` with the prose ABSENT from argv, file alone "
        "stays a path, and both together are a ToolError. The first of those "
        "is the whole fix: a mutation putting the text back in argv is caught "
        "by an explicit assertion that no element contains the message",
    "bin/llm-chat-mcp:_prose_stdin": "both branches asserted directly, plus "
        "that the value REACHES run_cli and that no other tool declares a "
        "feeder — a builder emitting `--file -` whose tool has no stdin would "
        "send an EMPTY message and report success",
    "bin/llm-chat-mcp:_decode": "all three inputs asserted directly — bytes "
        "(what an expiry actually carries, `text=True` notwithstanding), str, "
        "and None — plus undecodable bytes, since replacing this with a bare "
        "`or ''` raises TypeError only on the timeout path",
    "bin/llm-chat-mcp:budget_for": "every branch asserted directly — unset, "
        "a scale, junk, and non-positive — and that the value REACHES the "
        "seam rather than being computed and dropped",
    "bin/llm-chat-mcp:dispatch": "every branch — notification silence "
        "regardless of method, unknown method, ToolError, a generic "
        "exception, and a successful call — asserted directly",
    "bin/llm-chat-mcp:handle_initialize": "asserted directly, including the "
        "protocol-version fallback, every supported version answered as "
        "asked, and an unsupported one (2026-07-28, junk, a non-string) "
        "answered with the latest supported rather than echoed",
    "bin/llm-chat-mcp:handle_ping": "trivial, asserted directly",
    "bin/llm-chat-mcp:handle_tools_list": "asserted directly, including that "
        "every listed tool carries a description and an object schema",
    "bin/llm-chat-mcp:handle_tools_call": "every branch — unknown tool, a "
        "missing required argument, success, a non-zero exit, empty output, "
        "and the server flag threaded before the subcommand — asserted "
        "directly",
    "bin/llm-chat-mcp:main": "every branch — one response per request, "
        "notifications silenced, blank lines skipped, unparseable JSON and "
        "non-dict frames ignored rather than fatal — asserted directly",
    "bin/llm-chat-mcp:_require": "both the raise and the pass-through "
        "asserted directly",
    "bin/llm-chat-mcp:_server_argv": "asserted directly, with and without a "
        "server override",
    "bin/llm-chat-mcp:_as_flag": "asserted directly by every builder test "
        "that does and does not pass identity",
    "bin/llm-chat-mcp:_topic_flag": "asserted directly by every builder test "
        "that does and does not pass topic",
    "bin/llm-chat-mcp:_max_messages_flag": "asserted directly by every "
        "builder test that does and does not pass max_messages",
    "bin/llm-chat-mcp:_error": "asserted directly by every test that checks "
        "an error response's shape",
    "bin/llm-chat-mcp:_result": "asserted directly by every successful "
        "dispatch",
    "bin/llm-chat-mcp:_build_open": "every branch, with and without every "
        "optional field, asserted directly for the exact argv produced",
    "bin/llm-chat-mcp:_build_join": "asserted directly for the exact argv "
        "produced with every optional field set",
    "bin/llm-chat-mcp:_build_setup": "asserted directly for the exact argv "
        "produced with every optional field set",
    "bin/llm-chat-mcp:_build_say": "every branch — text, file, to, to_all, "
        "to_none — asserted directly for the exact argv produced",
    "bin/llm-chat-mcp:_build_sync": "trivial, asserted directly (constant "
        "argv)",
    "bin/llm-chat-mcp:_build_mode": "both branches asserted directly for "
        "the exact argv produced",
    "bin/llm-chat-mcp:_build_pending": "asserted directly for the exact "
        "argv produced",
    "bin/llm-chat-mcp:_build_read": "every branch asserted directly for "
        "the exact argv produced",
    "bin/llm_chat:session_id": "a one-line env read, asserted through every "
        "scoping test — both halves of the split are exercised by setting and "
        "clearing the variable explicitly",
    "bin/llm_chat:project_state_dir": "the pre-session location, asserted "
        "directly by the migration tests; a constant path with no branch",
    "bin/llm_chat:project_identity_file": "asserted directly — a session "
        "keeps its own name over a project one, and inherits it when it has "
        "none",
    "bin/llm-chat-slack:now":"a one-line seam over time.time(), swapped in "
        "tests so the age and recheck bounds are assertable without sleeping; "
        "mutating it asserts nothing about behaviour",
    "bin/llm-chat-slack:read_asked": "asserted through the outbound threading "
        "tests — an answer landing in the right thread IS this file being "
        "read; the bound is asserted directly",
    "bin/llm-chat-slack:write_asked": "asserted directly for the bound, and "
        "through every outbound test for the round trip",
    "bin/llm-chat-wake:note_rewake": "asserted directly — the note exists "
        "after a rewake is requested, and its absence is what makes the "
        "landing check say nothing",
    "bin/llm-chat-wake:wake_landing": "every branch asserted directly — "
        "fresh, stale, absent, corrupt and unwritable; the stale case is "
        "additionally swept, being the one that could restore the false green",
    "bin/llm_chat:wake_landing": "asserted directly — present, absent and "
        "corrupt, plus that it names the host when it cannot confirm",
    "bin/llm-chat-slack:read_reply_state":"asserted through the relay tests "
        "— a reply arriving once and only once IS this file being read and "
        "written correctly; the bound is asserted directly",
    "bin/llm-chat-slack:write_reply_state": "asserted directly for the bound, "
        "and through every relay test for the round trip",
    "bin/llm-chat-slack:Slack.replies": "asserted directly against the HTTP seam — "
        "the endpoint, that it is a query rather than a body, and the ts",
    "triggers/answer-when-asked:refusal": "asserted directly — it must name "
        "the room, the asker, the question and the exact say command, because "
        "a gate that only says 'you owe something' sends the agent looking, "
        "and the looking is where the turn gets abandoned",
    "triggers/answer-when-asked:owed": "every outcome asserted directly — "
        "crash, unparseable, and the exit code passed through unchanged",
    "bin/llm-chat-mcp:_build_owed": "asserted directly for the exact argv, "
        "with and without --json; the CLI-correspondence tests additionally "
        "prove every flag it emits is one the parser accepts",
    "bin/llm-chat-mcp:_build_delete":"asserted directly for the exact argv, "
        "with and without --yes; the CLI-correspondence tests additionally "
        "prove the flag it emits is one this parser accepts",
    "bin/llm-chat-mcp:_build_leave":"both branches asserted directly for "
        "the exact argv produced",
    "bin/llm-chat-mcp:_build_close": "asserted directly for the exact argv "
        "produced, with and without an identity, and that a missing reason is "
        "refused before the CLI is reached; the CLI-correspondence tests "
        "additionally prove every flag it emits is one the parser accepts",
    "bin/llm-chat-mcp:_build_reopen": "both branches asserted directly for "
        "the exact argv produced",
    "bin/llm-chat-mcp:_build_invite": "trivial, asserted directly",
    "bin/llm-chat-mcp:_build_channels": "both flags, and their absence, "
        "asserted directly for the exact argv produced",
    "bin/llm-chat-mcp:_build_briefing": "both branches — text, file — "
        "asserted directly for the exact argv produced",
    "bin/llm-chat-mcp:_build_identify": "asserted directly for the exact "
        "argv produced",
    "bin/llm-chat-mcp:_build_doctor": "trivial, asserted directly (constant "
        "argv)",
    "bin/llm-chat-deliver:other_checkouts": "every branch asserted directly — "
        "a copy found, the hooks' OWN tree excluded (with ROOT moved inside "
        "the project, or the walk could never reach it and the test would "
        "pass for the wrong reason), no descent into a checkout already "
        "found, the depth limit, and the skipped directories",
    "bin/llm-chat-deliver:fingerprint_of": "asserted directly in all three "
        "outcomes — the argv it asks the CLI for, a raising subprocess, and "
        "an empty answer — and the one thing that could go wrong silently, "
        "a failure read as a hash, is swept where it bites in "
        "divergent_checkouts",
    "bin/llm_chat:do_whoami": "every state asserted directly in test_whoami — "
        "per-room names, more-than-one, a default no room uses, no rooms, "
        "nothing at all, the json mapping, a corrupt joined file, and that "
        "READING NEVER WRITES, which is the whole point of the verb",
    "bin/llm_chat:identity_for_report": "present, absent and unreadable "
        "asserted through do_whoami, which is its only caller",
    "bin/llm_chat:human_wait": "seconds, minutes, zero, negative, an HTTP-date "
        "and an empty header asserted directly — None is the signal to say the "
        "window is UNKNOWN rather than invent a phrase for it",
    "bin/llm_chat:throttled_advice": "both branches asserted directly, and "
        "asserted to be OPPOSITE — the hook's message is reassurance that "
        "something else will collect this, the direct caller's is a warning "
        "that nothing will and nothing was written. The branch it turns on is "
        "swept in retry_waits, which reads the same variable",
    "bin/llm_chat:skill_checkout": "all three outcomes asserted directly — a "
        "path read out of the skill TEXT, a file naming no checkout, and no "
        "file at all — and the thing that could go wrong silently, naming the "
        "wrong tree, is swept where it bites in divergent_skill_report. Not "
        "swept itself because every mutation available to it raises rather "
        "than measures: dropping the `if found else None` IndexErrors on a "
        "file with no command in it, which is a crash and not a verdict",
    "bin/llm_chat:_read_json": "a two-line reader whose only decision is that "
        "absent, unparseable and not-a-dict all become None — asserted "
        "through every caller that has a corrupt-file test, and the callers "
        "are where getting it wrong would show",
    # THROUGH ITS CALLER, not directly, and the wording matters because these
    # reasons are the only record of WHY a function is not swept. This one
    # said "asserted directly" the day it was written; the tests go through
    # `live_identities`. showrunner's point in #learnings: an exclusion is a
    # claim, and a claim written once and checked never is the thing that
    # rots. Corrected the same week rather than left to be believed.
    "bin/llm_chat:session_attributions": "every kind of evidence asserted "
        "through live_identities, which is its only caller — declared, "
        "per-room, both together, and the ORDER — and the two rules it "
        "enforces are swept where they bite, in live_identities",
    "bin/llm-chat-mcp:_build_who": "both branches asserted directly for the "
        "exact argv produced; the CLI-correspondence tests additionally prove "
        "the flag it emits is one this parser accepts",
    "bin/llm-chat-mcp:_build_fingerprint": "both branches asserted directly "
        "for the exact argv produced",
    "bin/llm-chat-mcp:_build_version": "both branches asserted directly for "
        "the exact argv produced; the CLI-correspondence tests additionally "
        "prove the flag it emits is one this parser accepts",
    "bin/llm-chat-mcp:_build_reload": "both branches asserted directly for "
        "the exact argv produced",

    # Honest gaps. These SHOULD be swept and are not yet. Saying so beats an
    # exclusion that is technically true and practically a dodge.
    "bin/llm_chat:do_setup": "SHOULD BE SWEPT — the in-checkout guard and the "
                             "server-reuse branch are both worth a mutation",
    "bin/llm_chat:start_server": "SHOULD BE SWEPT — the bootstrap-step ordering "
                                 "is load-bearing for a fresh clone",
    "bin/llm_chat:do_reload": "SHOULD BE SWEPT — the two refusal guards are the "
                              "whole point of the verb",
    "bin/llm_chat:do_doctor": "SHOULD BE SWEPT — the LISTENING NOW branch is new "
                              "and already caught a live failure in another agent",
    "bin/llm_chat:do_channels": "SHOULD BE SWEPT — hiding closed rooms is a "
                                "behaviour a regression could silently undo",
    "triggers/undocumented-surface:drain_stdin": "every branch asserted "
        "directly against REAL pipes — open with nothing, open with a "
        "payload, closed to EOF, and a stream with no descriptor — plus main "
        "end to end on an open stdin. A mutation back to a blocking read "
        "would HANG a plain timing assertion rather than fail it, so each "
        "test runs under SIGALRM and a block becomes a failure with a reason",
    "bin/llm_chat:adopt_machine_store": "SHOULD BE SWEPT — every branch is "
        "asserted (first copy moves, second sets aside, fresh links, linked "
        "is a no-op), but a mutant that deletes instead of setting aside "
        "loses a store, and only a sweep proves the tests would catch it",
    "bin/llm_chat:serve_lock_holder": "asserted through adopt_machine_store "
        "with a live pid (refuses, touches nothing) and a dead one (proceeds)",
    "bin/llm_chat:machine_store":"asserted directly: per port, under the "
        "override; a wrong path is caught by every adoption test",
    "bin/llm_chat:serving_store": "reads lsof against a live listener, which "
        "the suite must not depend on; it only chooses a doctor line, and "
        "None is reported as CANNOT TELL rather than as healthy",
    "bin/llm_chat:throttled_bucket":"asserted through call() against a real "
        "0.9.1-shaped body and the pre-0.9.1 plain string, which must name "
        "nothing; a wrong bucket only mislabels an error that still raises "
        "Throttled with its exit code, so no outcome depends on it",
    "bin/llm_chat:throttled_which": "asserted with and without the "
        "X-RateLimit-* headers; it only adds a line to an error message, and "
        "the exit code and advice it sits beside are swept through refuse",
    "bin/llm_chat:pinned_zonai_version": "asserted directly against the real "
        "zonai.yaml and against a fabricated cache — and its FAILURE mode is "
        "covered too: returning None must give 'cannot check' rather than a "
        "fallback to somebody else's slice, which is how the wrong Dart "
        "version got reported in the first place",
    "bin/llm_chat:liveness_split": "SHOULD BE SWEPT — the None branch is the "
        "one that matters and it fails SILENTLY: collapsing 'host could not "
        "be asked' into 'away' makes every working agent look gone, and the "
        "output is still a well-formed room listing",
    "bin/llm_chat:liveness_json": "asserted directly in both directions — a "
        "known host splits here/away with liveness_unknown empty, and an "
        "unaskable one puts every name in liveness_unknown with the other "
        "two empty",
    "bin/llm_chat:my_names": "SHOULD BE SWEPT — the whole point is that it "
                             "returns MORE than one name, and a mutation "
                             "collapsing it to the resolved identity makes "
                             "`--mine` quietly under-report rooms",
    "bin/llm_chat:only_mine": "SHOULD BE SWEPT — the refusal when no name is "
                              "known, and the any-not-done rule, are both "
                              "silent when broken: the result is a shorter "
                              "list, not an error",
    "bin/llm_chat:do_reopen": "SHOULD BE SWEPT — the cap refusal is easy to lose",
    "bin/llm_chat:install_hook": "asserted directly: a failing installer is "
        "reported, its first line is the summary, silence still reports "
        "something, and what it asks of the user comes back whole",
    "bin/llm_chat:main": "dispatch only; every subcommand asserted directly",
    "bin/llm-chat-deliver:mark_fired": "SHOULD BE SWEPT — best-effort by design, "
                                       "but its silence on failure is load-bearing",
    "bin/llm-chat-deliver:main": "the notice and delivery paths ARE swept via "
                                 "upgrade_notice and the cap",
    "bin/llm-chat-wake:main": "the loop's exits are swept via superseded/orphaned",
    "bin/llm-chat-wake:wake": "exit code and stderr asserted directly",
    "bin/llm-chat-wake:still_worth_listening": "all outcomes asserted directly",
    # claim-after: thin seams around the shared claim module.
    "bin/llm-chat-deliver:run": "the CLI runner the claim module calls; every "
        "delivery test that stands in for subprocess sees its calls through "
        "it, and the peek and --through arguments are swept in "
        "llm_chat_claim.py",
    "bin/llm-chat-wake:run": "the same runner as the delivery hook's, for the "
        "waker; its peek and claim are swept in llm_chat_claim.py and through "
        "`the waker claims what it handed over`",
    "bin/llm-chat-deliver:session_state": "one dirname of wake_paths, which "
        "is swept; a wrong directory puts handover.lock where the waker does "
        "not look, and `a delivery skips while the listener hands over` "
        "fails",
    "bin/llm-chat-deliver:context": "the header text moved out of main "
        "unchanged; DeliverTest asserts 'ANOTHER AGENT' in it, and the "
        "missed-wake note is asserted by the missed-wake tests",
    "bin/llm-chat-slack:peek_records": "one call into llm_chat_claim.peek, "
        "whose three behaviours are swept there",
    "bin/llm-chat-slack:commit": "one call into llm_chat_claim.claim_through, "
        "whose --through is swept there",
    "bin/llm-chat-slack:since_records": "a run_cli wrapper read end to end by "
        "ChainTest's consumed-message and long-backlog tests; a failed read "
        "is None, the same 'could not read' a failed peek gives",
    "bin/llm-chat-slack:room_born": "a run_cli wrapper read end to end by "
        "ChainTest's room-list test; a room it cannot find is None, which "
        "the birth-cannot-be-told test asserts is treated as a new room",
    "bin/llm-chat-slack:position_key": "its three fields are asserted in the "
        "saved file by the saved-for-server-room-and-identity test, and a "
        "change to each by the ANOTHER identity, room or server subTests",
    "bin/llm-chat-slack:server_of": "the default is asserted by the saved-"
        "position test; the LLM_CHAT_SERVER branch is not, and a wrong value "
        "only makes the bridge start afresh from the server's position",
    "bin/llm-chat-slack:last_beat": "reads the heartbeat for the refusal; "
        "the pid and age it gives are asserted by OneBridgeTest, and a "
        "missing or corrupt file only drops them from the message",
    "bin/llm-chat-slack:pid_alive": "a copy of the CLI's; OneBridgeTest "
        "swaps it to name a dead predecessor, and StartSeamTest asserts the "
        "real one on a live pid, a reaped child's and nonsense directly",
    "bin/llm-chat-slack:mono": "a one-line seam over time.monotonic(), "
        "swapped in OneBridgeTest so the start-up wait is measured without "
        "sleeping",
    "bin/llm-chat-slack:nap": "a one-line seam over time.sleep(), swapped in "
        "OneBridgeTest for the same reason as mono; StartSeamTest runs the "
        "real one against a fake time module",
    "bin/llm_chat:shared_says": "its wording, count, last seq and age are "
        "asserted directly by SharedBridgeTest's doctor test; whether it is "
        "reached at all is swept in bridge_for",
    "bin/llm_chat_claim.py:read_handed": "read by every handed.json test; its "
        "guards turn an unreadable file into {}, which costs one duplicate "
        "and is not asserted",
    "bin/llm_chat_claim.py:_write_handed": "written and read back by every "
        "handed.json test; removing the file when it empties is not "
        "asserted, and an empty {} left behind suppresses nothing",
    "bin/llm_chat_claim.py:forget_handed": "not observable from outside: "
        "`unhanded` drops any entry whose record is no longer waiting, which "
        "is every entry a landed claim leaves",
}


def tracked_files():
    """Every file this repo ships, asked of git.

    Not a directory walk: a walk needs somebody to name the directories, and a
    directory list is a denylist wearing a different hat. git already knows the
    answer, it excludes build output and gitignored site wiring for free, and it
    cannot forget a folder somebody added last week.

    If git cannot answer — no checkout, no git on PATH — this raises rather than
    returning an empty list. An empty denominator makes every accounting report
    read 100%, which is the exact false green this whole module exists to catch;
    failing loudly is the only honest response to "I don't know what to measure".
    """
    # --others --exclude-standard as well as the index: a file written five
    # minutes ago and not yet `git add`ed is EXACTLY when it is unmeasured, and
    # a denominator that waits for staging reports completeness over the old set
    # at the one moment the set is changing. --exclude-standard keeps gitignored
    # site wiring out, which is the reason not to just walk the tree.
    done = subprocess.run(
        ["git", "-C", ROOT, "ls-files", "--cached", "--others",
         "--exclude-standard"], capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError("cannot enumerate sources: git ls-files said %r"
                           % (done.stderr or "").strip())
    return [line for line in done.stdout.splitlines() if line.strip()]


def discover_sources():
    """Every Python file this repo ships, found by PARSING rather than by naming.

    THIS SCANNED bin/ AND ONLY bin/, and the day triggers/ was added it went on
    reporting "0 unaccounted" about a set that had quietly stopped containing
    everything. That is the same defect as the hardcoded tuple this replaced,
    moved out one level: from a list of FILES to a list of DIRECTORIES. Asking
    git removes the list rather than lengthening it, which is the only version
    of this fix that does not have a next level.

    A hardcoded tuple was here, and it listed exactly the three files that
    exist — complete today, and complete BY ACCIDENT. The next script added to
    bin/ would be invisible to it while the accounting kept reporting "0
    unaccounted", which is this tool's own defect one level further out again:
    the denylist moved from the mutation list, to the function scan, to the
    FILE list. A sibling project found the identical thing inside the very
    measurement it used to find its file-level gap.

    The predicate is NOT "it ends in .py" — all three entrypoints are
    extension-less, so a glob returns nothing at all. Nor is it merely "it
    parses as Python": ast.parse ACCEPTS JSON and YAML, because both are valid
    Python expressions. A sibling project ran that version before adopting it
    and got eleven files of which four were config, which is not a stray entry
    but a majority of noise — and a list that is mostly noise is the standing-
    warning failure we have each already shipped once. So: parses AND declares
    something (def, class, or import).

    NOT COVERED, stated rather than implied: install.sh and legacy_teardown.sh.
    They have no AST and this harness cannot mutate them, so they are outside
    this denominator entirely — their behaviour is defended by test_shell.py,
    which runs them for real, but no mutation proves those tests would fail. A
    denominator that silently excludes a LANGUAGE is the same false green as
    one that excludes a file, so it is named here.
    """
    sources = []
    for relative in tracked_files():
        path = os.path.join(ROOT, relative)
        # test/ measures; it is not the thing measured. .game_loop/ is the
        # VENDORED harness — someone else's source, refreshed wholesale by their
        # installer, and mutating it would report our tests failing to catch
        # bugs in a file we do not own and cannot fix here. Both named with a
        # reason rather than silently missing, which is the rule this module
        # enforces on everything else.
        if not os.path.isfile(path):
            continue
        if relative.startswith("test/") or relative.startswith(".game_loop/"):
            continue
        try:
            with open(path) as f:
                tree = ast.parse(f.read())
        except (OSError, SyntaxError, ValueError, UnicodeDecodeError):
            continue
        if not any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                     ast.ClassDef, ast.Import, ast.ImportFrom))
                   for node in ast.walk(tree)):
            continue
        sources.append(relative)
    return sorted(sources)


def candidates():
    """Every module-level function in the measured files, derived not listed."""
    found = {}
    for relative in discover_sources():
        path = os.path.join(ROOT, relative)
        with open(path) as f:
            source = f.read()
        tree = ast.parse(source)
        # ast.walk, not tree.body. Enumerating only module level is correct for
        # these three files today — 54 top-level defs, 54 defs total, no classes
        # and no nested functions, measured. But that is a property of the
        # current code, not of the enumerator: add a class tomorrow and the
        # candidate set silently shrinks while the accounting still reports
        # "0 unaccounted". A sibling project hit exactly that — a discriminator
        # that undercounted made the gap hide in the candidate set rather than
        # in the exclusions, which is the harder place to see it.
        for name, node in qualified_defs(tree):
            found["%s:%s" % (relative, name)] = (node.lineno, node.end_lineno)
    return found


def qualified_defs(tree):
    """(dotted name, node) for every def in a module, at any depth.

    QUALIFIED, NOT BARE. Keyed by `node.name`, `get` in four classes was ONE
    dict entry: the last def walked kept the span, the other three left the
    denominator, and a mutation or an excuse aimed at one of them was booked
    against whichever came last. 667 keys over 705 defs, measured, and
    nothing said so — a def that is not a candidate cannot be unaccounted.

    The path runs through enclosing classes AND functions, so a closure is
    `listen.wait_sec` and a handler built inside a factory is
    `make_handler.Handler.do_GET`. A module-level def keeps its bare name.
    test/run.py's body_spans uses this too, so the inert-exclusion check and
    the candidate set can never disagree about what a key names.
    """
    found = []

    def visit(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                  ast.ClassDef)):
                name = prefix + child.name
                if not isinstance(child, ast.ClassDef):
                    found.append((name, child))
                visit(child, name + ".")
            else:
                visit(child, prefix)
    visit(tree, "")
    return found


def swept_functions():
    """Which function each mutation lands in, resolved from its anchor.

    Derived rather than declared: a hand-maintained mapping would drift from
    the mutations it describes, which is the same defect one level down.
    """
    hit = set()
    spans = candidates()
    for _, relative, find, _, _ in MUTATIONS:
        path = os.path.join(ROOT, relative)
        with open(path) as f:
            source = f.read()
        index = source.find(find)
        if index < 0:
            continue
        line = source.count("\n", 0, index) + 1
        for key, (start, end) in spans.items():
            if key.startswith(relative + ":") and start <= line <= end:
                hit.add(key)
    return hit


def report_unaccounted():
    """Fail on any candidate that is neither swept nor explicitly excluded.

    THE PUBLISHED NUMBERS RECONCILE, and they did not. `excluded` was
    intersected with the candidate set and `swept` was not, so the line read
    `candidates 293 — swept 115, excluded 222` and 115 + 222 = 337. `swept`
    was counting mutations aimed at functions outside the denominator —
    nested helpers, and the entrypoints' own module-level code — which are
    real mutations but not candidates.

    Reported by an agent who ran the whole sweep on another machine to check
    #22 from the outside, read the line, assumed an accounting bug, and went
    to the source before filing. It is only a display defect and
    `unaccounted 0` was never affected — the subtraction that produces it
    deliberately uses the UNintersected set, which is correct, since a
    mutation covers its target wherever that target lives.

    But it lands in the one tool whose entire claim is that its numbers can be
    trusted, three lines from a docstring about the hazard of reporting a
    clean number over a set that had quietly stopped containing the thing. A
    summary whose own arithmetic does not close invites a reader to distrust
    the figure it most wants believed.

    So both are printed: the part of `swept` inside the denominator, which
    adds up, and the total, which is the true number of mutations.

    AND IT STILL DID NOT ADD UP, for a second reason the first fix did not
    look for. Intersecting `swept` with the denominator fixed one overcount
    and left another: the two sets OVERLAP. 47 candidates are swept AND carry
    a NOT_SWEPT reason — entries whose reason reads "asserted directly", kept
    deliberately as a note that the function is covered twice over. Adding the
    two sets counts each of those once each. The line went on reading
    `125 + 225 + 0 = 303`, whose left side is 350.

    A partition has to be DISJOINT to be summed, which is the thing neither
    version checked. So the middle term is now "excluded AND NOT swept", the
    overlap is reported on its own line rather than folded into either, and
    the closing sum is ASSERTED rather than printed — `report_unaccounted`
    fails if its own arithmetic does not close. The first fix printed a sum
    and trusted it; a number that is only displayed cannot notice it is
    wrong, and this is the one tool whose whole claim is that its numbers can
    be trusted.
    """
    everything = set(candidates())
    swept = swept_functions()
    excluded = set(NOT_SWEPT)
    unaccounted = sorted(everything - swept - excluded)
    here = len(everything & swept)
    # DISJOINT BY CONSTRUCTION: swept, then excluded-and-not-swept, then what
    # neither claims. Subtracting `swept` in the middle term is what makes the
    # three sum to the denominator.
    only_excluded = len(everything & excluded - swept)
    both = len(everything & excluded & swept)
    print("\ncandidates %d — swept %d, excluded with a reason and NOT swept "
          "%d,\nunaccounted %d  (%d + %d + %d = %d)"
          % (len(everything), here, only_excluded, len(unaccounted),
             here, only_excluded, len(unaccounted),
             here + only_excluded + len(unaccounted)))
    if here + only_excluded + len(unaccounted) != len(everything):
        print("\nTHIS TOOL'S OWN ARITHMETIC DOES NOT CLOSE: the three groups "
              "above sum to\n%d, and there are %d candidates. They are meant "
              "to partition the set, so\none of them is counting something "
              "twice or missing something. Nothing else\nhere is trustworthy "
              "until that is explained."
              % (here + only_excluded + len(unaccounted), len(everything)),
              file=sys.stderr)
        return True
    if both:
        print("  %d of the excluded also carry a mutation — their reason says "
              "the\n  behaviour is asserted directly, and the mutation was "
              "kept anyway. Counted\n  under `swept` above, not twice." % both)
    outside = len(swept) - here
    if outside:
        print("  %d further mutation(s) target functions outside that set — "
              "nested\n  helpers and module-level code, which are swept but "
              "are not candidates." % outside)
    gaps = sorted(k for k, why in NOT_SWEPT.items()
                  if why.startswith("SHOULD BE SWEPT") and k in everything)
    if gaps:
        print("  declared gaps (excluded, but they should not be):")
        for key in gaps:
            print("    %s" % key)
    if unaccounted:
        print("\nUNACCOUNTED — nobody decided about these, so they are"
              "\nundefended AND invisible, which is the failure this tool exists"
              "\nto find, in this tool:", file=sys.stderr)
        for key in unaccounted:
            print("    %s" % key, file=sys.stderr)
        return True
    return False


# unittest's own summary line: `FAILED (failures=2, errors=1)`, either half
# optional. Parsed rather than recounted, because it is the runner's own
# arithmetic and a second implementation of it would be a second thing to be
# wrong.
#
# `expected failures=3` IS NOT `failures=3`. unittest prints both on one line,
# expected ones last, so reading it as a failure count set the control AND
# every mutant to 3 and the real failures between them were overwritten. From
# the day the suite first had an expected failure, a night of 118 mutations
# came back "CRASHED, not measured" 118 times.
VERDICT = re.compile(r"(?<!expected )(failures|errors)=(\d+)")


class SuiteRun(collections.namedtuple(
        "SuiteRun", "green failures errors failing why errored reasons",
        defaults=((), None, (), ()))):
    """What one run of the suite said.

    `failing` are the ids that killed a mutation, for the ledger. `why` says
    why a run gave no verdict. `errored` names the tests that raised, and
    `reasons` holds each red test's last lines: both are for the refusal, not
    the ledger (#53, #59).
    """


# unittest's report of one red test: the heading, a rule, then its traceback
# up to the next heading or the closing rule.
RED_BLOCK = re.compile(r"^(?:FAIL|ERROR): (.+)\n(?:.*\n)*?-{70}\n"
                       r"((?:(?!={70}$|-{70}$).*\n)+)", re.M)
REASON_LINES = 3


def red_reasons(output):
    """The end of each red test's traceback, one indented block per test.

    A NAME ALONE COULD NOT BE ACTED ON (#59). Four nights named an outside
    test that passes everywhere but on the runner, and the line saying what it
    saw instead was in the output this dropped. A reason is cut short: an
    assertion here can print a whole session's records.
    """
    said = []
    for test, trace in RED_BLOCK.findall(output or ""):
        lines = [l for l in trace.splitlines() if l.strip()][-REASON_LINES:]
        said.append("\n".join(["      | %s" % test]
                              + ["      |   %s" % l.strip()[:300]
                                 for l in lines]))
    return said


def run_suite(part=None):
    """A SuiteRun for one half of the suite or, by default, all of it.

    `failing` is what lets `sweep_verdict` ask a smaller question
    next time: the ids recorded here are the tests that actually killed this
    mutation, so the next sweep can run those instead of all 1827.

    A MUTANT KILLED BY AN EXCEPTION IS NOT A MEASUREMENT. Reading only the
    exit code says a reverted fix "turned the suite red" when all that
    happened was a crash: the assertions meant to measure the behaviour never
    ran, and a crash proves the line is load-bearing, not that anything
    watches what it does.

    Proved against this harness before it was changed — a mutation whose whole
    body was `raise RuntimeError` was reported CAUGHT — something already
    defends this. Nothing did.

    showrunner's finding, arriving in #learnings; their version took down a
    whole test group and read as thin coverage. Same root, different symptom,
    and their remedy is the one adopted: refuse to print a verdict beside a
    run that crashed.
    """
    # A DEADLINE, because a mutation can make the suite HANG rather than fail
    # — a socket that never gets its ring, a retry loop with no ceiling — and
    # a hung shard stalls the whole sweep forever. Two shards sat at 46
    # minutes on a run whose others finished in twelve. Reported as its own
    # verdict below: a hang measures nothing, exactly like a crash, and
    # waiting for it measures nothing either.
    try:
        argv = [sys.executable, os.path.join(HERE, "run.py"), "--tests-only",
                "--name-failures"] + (["--part", part] if part else [])
        done = subprocess.run(argv,
                              cwd=ROOT, capture_output=True, text=True,
                              timeout=SUITE_DEADLINE)
    except subprocess.TimeoutExpired:
        return SuiteRun(None, 0, 0, [],
                        "timed out after %ds" % SUITE_DEADLINE, [])
    text = (done.stdout or "") + (done.stderr or "")
    counts = {"failures": 0, "errors": 0}
    saw_verdict = False
    for kind, n in VERDICT.findall(text):
        counts[kind] = int(n)
        saw_verdict = True
    # `why` EXISTS because the nightly spent six
    # nights unable to say. A suite that exits non-zero without ever printing
    # `failures=` or `errors=` did not run to completion — it died before the
    # verdict — and every caller here was scraping two numbers out of the
    # output and dropping the rest. So the reason was always present and
    # always discarded, and the refusal rendered it as "the suite is already
    # red (0 failed, 0 errored)": a sentence that contradicts itself, because
    # a red suite has something red in it.
    #
    # Only populated when there is no verdict to parse. On an ordinary red run
    # the failing ids are the better answer and this stays None.
    #
    # A PASSING RUN PRINTS NEITHER. `VERDICT` matches `failures=` / `errors=`,
    # which unittest emits only when something failed — so `saw_verdict` is
    # False for every green suite, and the first version of this reported a
    # suite that passed as one that "did not finish". CI proved it: 2067 tests,
    # `OK`, and run.py exited 1 afterwards on its own damage check. So a green
    # verdict counts as a verdict.
    ran = re.search(r"^Ran \d+ tests? in ", text, re.M)
    passed = re.search(r"^OK(?:\s|$)", text, re.M)
    why = None
    if done.returncode != 0 and not saw_verdict:
        tail = "\n".join(text.strip().splitlines()[-25:])
        if ran and passed:
            # THE TESTS ARE NOT THE PROBLEM, and saying they are sends the
            # reader to the wrong file. run.py does more than run tests — a
            # coverage floor, a damage check — and any of those can fail a
            # green suite.
            why = ("PASSED (%s) and then run.py exited %d on a check of its "
                   "OWN, after the tests. Nothing here is a failing test. Its "
                   "last output:\n%s"
                   % (ran.group(0).strip(), done.returncode,
                      tail or "(nothing)"))
        else:
            why = ("exited %d without printing a verdict, so it did not "
                   "finish. Its last output:\n%s"
                   % (done.returncode, tail or "(nothing)"))
    # `errored` IS KEPT APART FROM `failing` on purpose.
    # `note_killers` records `failing` as the tests that killed a mutation, and
    # an errored test killed nothing, so the two lists must never merge. Only
    # `red_suite_refusal` reads this one (#53).
    return SuiteRun(done.returncode == 0, counts["failures"],
                    counts["errors"], failing_ids(text), why,
                    failing_ids(text, ERRORED_IDS), red_reasons(text))


# The one-line marker `run.py` prints its failing test ids on. Defined HERE
# because run.py already imports from this module and the reverse would be a
# cycle — and because two copies of a marker string is two things to get out
# of step, which is the defect this file exists to find.
FAILED_IDS = "FAILED-IDS: "
# Its sibling, for tests that ERRORED. A separate line rather than a field on
# the first, so the killer ledger, which reads FAILED-IDS alone, cannot pick
# up an errored test by accident (#53).
ERRORED_IDS = "ERRORED-IDS: "

KILLERS = os.path.join(HERE, "killers.json")
KILLER_DEADLINE = 120


def killers_dir():
    """The LIVE tree's test/, not whatever copy this shard is running in."""
    live = os.environ.get(LIVE_ROOT)
    return os.path.join(live, "test") if live else HERE


def killers_path():
    """Where THIS worker writes what it learned.

    ONE FILE PER SHARD, and it has to be. Eight workers each learn the killers
    for their own 28 mutations; a single shared file means eight writers
    replacing each other and seven-eighths of the run's findings thrown away —
    so the next sweep would still run the whole suite for most mutations and
    the speedup would look like it had not worked.

    Separate files instead of a lock: they are written once each, at the end,
    and `read_killers` merges them. Nothing needs to coordinate.
    """
    share = os.environ.get(SHARD)
    index = share.split("/", 1)[0] if share else None
    # AND ONE PER SLICE. Slice 1's worker 0 is not slice 0's worker 0, and two
    # slices run side by side on one machine would otherwise share a file.
    where = requested_slice(sys.argv[1:])
    if index and where[1] > 1:
        index = "slice%dof%d.%s" % (where + (index,))
    name = "killers.%s.json" % index if index else "killers.json"
    return os.path.join(killers_dir(), name)


def merge_ledgers(paths):
    """These ledger files as one. A LATER path wins; a bad one is absent.

    A missing or corrupt file is not an error here: the mutations it covered
    escalate to the full suite and rewrite it. This cache can only ever cost
    time, never correctness, which is why nothing about it is defended
    harder than this.
    """
    merged = {}
    for path in paths:
        try:
            with open(path) as f:
                found = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(found, dict):
            merged.update(found)
    return merged


def read_killers():
    """Every worker's ledger, merged, THE NEWEST ENTRY WINNING.

    By age and not by name: adding one mutation moves every later one to
    another worker, so two files can both hold an entry for it. In name order
    the older one could win every night, fail to kill, and cost a full suite
    each time.
    """
    directory = killers_dir()
    aged = []
    try:
        names = os.listdir(directory)
    except OSError:
        return {}
    for name in names:
        if name == "killers.json" or (name.startswith("killers.")
                                      and name.endswith(".json")):
            path = os.path.join(directory, name)
            try:
                aged.append((os.stat(path).st_mtime_ns, path))
            except OSError:
                continue
    return merge_ledgers(path for _, path in sorted(aged))


def merge_killers(out, paths):
    """`--merge-killers OUT IN...`: one ledger for the next night to start from.

    Each slice learns on its own runner. Without this, what one slice learned
    is lost to the slice that gets the same mutation tomorrow. Entries for
    mutations no longer in the table are dropped, so the file cannot only grow.
    """
    known = {mutation[0] for mutation in MUTATIONS}
    merged = {name: ids for name, ids in merge_ledgers(paths).items()
              if name in known}
    with open(out, "w") as f:
        json.dump(merged, f, indent=1, sort_keys=True)
    print("%d of %d mutations have a known killer" % (len(merged), len(known)))
    return 0


def ask_the_killers(name, known):
    """Did this mutation's KNOWN killers fail? True only if one of them did.

    THE WHOLE DEV-CYCLE FIX. A sweep asks one question per mutation — does
    anything notice — and it was answering it by running 1737 tests, 223
    times. But a mutation that was killed by `test_cli.WhoTest.test_x`
    yesterday is almost certainly killed by the same test today, and that
    test takes milliseconds.

    SOUND FOR THE SAME REASON THE REDUCED SUITE IS. A named killer that fails
    is a real measurement: an assertion looked and disagreed. Running fewer
    tests can only MISS a kill, never invent one — so a False here means
    "ask the bigger question", not "survivor". The caller escalates.

    RECORDED FROM REAL KILLS, NEVER GUESSED, which is what keeps it honest as
    the tests move. A renamed or deleted killer simply does not fail, the
    mutation escalates to the full suite, and the ledger is rewritten from
    what actually killed it this time. Staleness costs one slow run and
    repairs itself; it cannot produce a wrong verdict.

    THROUGH run.py, not `python -m unittest`: a killer has to start from the
    same sandbox as the suite that recorded it, or it can fail for a reason
    of its own and call every mutation caught. In-process tests go first and
    the run stops at the first failure, because one is the whole answer.
    """
    if not known:
        return False
    try:
        done = subprocess.run(
            [sys.executable, os.path.join(HERE, "run.py"), "--ask"]
            + sorted(known, key=lambda i: (i.startswith("conformance."), i)),
            cwd=ROOT, capture_output=True, text=True,
            timeout=KILLER_DEADLINE)
    except (subprocess.TimeoutExpired, OSError):
        return False
    text = (done.stdout or "") + (done.stderr or "")
    counts = dict((kind, int(n)) for kind, n in VERDICT.findall(text))
    # FAILURES, not errors, and not the exit code. A killer that ERRORED
    # crashed on the way to its assertion, which measures nothing — the
    # distinction this whole file is built on.
    return counts.get("failures", 0) > 0


# How a verdict's reason begins when it was not a run of the INSIDE half.
BY_NAME = "its known killer(s) "
FROM_OUTSIDE = "from outside, "


class Verdicts:
    """What a worker's mutations came to, printed as each is settled."""

    def __init__(self):
        self.survivors, self.crashed = [], []

    def settle(self, name, consequence, verdict, why):
        if verdict == "survived":
            print("  !! %-38s SURVIVED" % name)
            print("     %s" % consequence)
            self.survivors.append((name, consequence))
        elif verdict == "hung":
            # A HANG IS A SURVIVOR, not a crash. Nothing measured the
            # behaviour AND the sweep cannot finish, so it fails the run
            # rather than counting against the crash ceiling — the ceiling is
            # for known debt, and a hang is a new defect every time.
            print("  !! %-38s HUNG" % name)
            print("     %s" % why)
            self.survivors.append((name, why))
        elif verdict == "crashed":
            # NOT counted as caught. The suite went red, which the old version
            # read as proof; it is not. A crash says the line is load-bearing,
            # never that anything watches what it does.
            print("  ?? %-38s CRASHED, not measured" % name)
            print("     %s" % why)
            self.crashed.append((name, why))
        else:
            # SAY WHICH QUESTION ANSWERED IT. A cache that cannot be seen
            # working is one nobody can tell has stopped working — the whole
            # run would just get quietly slower again, and the only symptom
            # would be a number nobody is watching. `by name` means the
            # ledger answered in milliseconds; a bare `caught` means this
            # mutation cost a run of the suite and taught the ledger
            # something, and `from outside` that it cost both halves.
            print("  ok %-38s caught%s"
                  % (name, " by name" if why.startswith(BY_NAME)
                     else " from outside" if why.startswith(FROM_OUTSIDE)
                     else ""))


def note_killers(name, ids, ledger):
    if ids and ledger.get(name) != ids:
        ledger[name] = ids
        return True
    return False


def save_killers(ledger):
    path = killers_path()
    try:
        tmp = path + ".%d.tmp" % os.getpid()
        with open(tmp, "w") as f:
            json.dump(ledger, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        pass          # a lost ledger costs speed, never correctness


def failing_ids(output, marker=FAILED_IDS):
    """The ids on run.py's `marker` line: FAILED-IDS unless told otherwise.

    Pass ERRORED_IDS to read the tests that raised instead. Those are for
    NAMING a red control (#53), never for the killer ledger: an errored test
    measured nothing.
    """
    for line in (output or "").splitlines():
        if line.startswith(marker):
            try:
                found = json.loads(line[len(marker):])
                return found if isinstance(found, list) else []
            except ValueError:
                return []
    return []


def sweep_verdict(baseline, path, original, find, replace, name, ledger):
    """One mutation's verdict: ask the tests that killed it last time, first.

    THE DEV CYCLE WAS THE PROBLEM. Gating a two-file change took twenty
    minutes, because this sweep asks one question per mutation — does anything
    notice — and it answered by running 1827 tests, 223 times. But a mutation
    killed by `test_cli.WhoTest.test_x` yesterday is almost certainly killed
    by the same test today, and that test takes milliseconds.

    SOUND, because a named killer that fails is a real measurement: an
    assertion looked and disagreed. Running fewer tests can only MISS a kill,
    never invent one — so "the killers passed" means ask the INSIDE half, and
    "nothing inside noticed" means ask the OUTSIDE half (`settle_outside`),
    never "survivor". The ledger is rewritten from whatever actually killed it
    there, so a renamed or deleted killer repairs itself at the cost of one
    slow run.

    A REDUCED SUITE WAS TRIED HERE BEFORE AND MEASURED WORSE. It dropped 30 of
    59 seconds and ran everything again, in full, for whatever did not die.
    Two things differ now. The half left for later is 70% of the time and is
    needed by almost nothing, and an escalation runs only that half, never the
    first one again.
    """
    # ASK THE NAMED KILLERS FIRST — milliseconds, and it answers most of the
    # time. A killer that still fails is a real measurement; one that does not
    # means "ask the bigger question", never "survivor".
    if ask_the_killers(name, ledger.get(name)):
        return "measured", BY_NAME + "disagreed"

    after = run_suite(INSIDE)
    verdict, why = killed_by_measurement(baseline, after)
    if verdict == "measured":
        note_killers(name, after[3], ledger)
    return verdict, why


@contextlib.contextmanager
def one_at_a_time():
    """One worker on this machine runs the OUTSIDE tests at a time."""
    with open(OUTSIDE_LOCK, "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def outside_refusal():
    """Why the OUTSIDE tests cannot judge a mutation here, or None.

    THEIR OWN CONTROL, taken only when something needs them. One run answers
    both questions the INSIDE half is asked separately: it is made with a
    neutral change applied, so green says they are not already red AND that
    they are quiet about an edit that breaks nothing. Tried twice, because a
    flaky test is not a red one.
    """
    relative, changed = neutral_change(MUTATIONS)
    for _ in range(2):
        with one_at_a_time(), mutated(os.path.join(ROOT, relative), changed):
            control = SuiteRun(*run_suite(OUTSIDE))
        if control.green:
            return None
    names = "".join("\n    %s" % name
                    for name in [*control.failing, *control.errored])
    return ("THE OUTSIDE TESTS CANNOT JUDGE: they are red with nothing broken, "
            "so the verdicts\nbelow are the in-process tests' alone.%s%s"
            % (names or "\n    %s" % (control.why or "(they named no test)"),
               "".join("\n" + reason for reason in control.reasons)))


def settle_outside(unsettled, ledger, told):
    """Ask the OUTSIDE tests about each mutation nothing INSIDE measured.

    They can only turn a verdict into a kill. Green, hung or crashed, they
    have not measured the behavior either, so what was found first stands.
    """
    if not unsettled:
        return
    refusal = outside_refusal()
    if refusal:
        print(refusal)
    for mutation, verdict, why in unsettled:
        name, relative, find, replace, consequence = mutation
        if not refusal:
            path = os.path.join(ROOT, relative)
            with open(path) as f:
                changed = f.read().replace(find, replace, 1)
            with one_at_a_time(), mutated(path, changed):
                after = run_suite(OUTSIDE)
            seen, how = killed_by_measurement((True, 0, 0), after)
            if seen == "measured":
                verdict, why = seen, FROM_OUTSIDE + how
                note_killers(name, after[3], ledger)
                save_killers(ledger)
        told.settle(name, consequence, verdict, why)


@contextlib.contextmanager
def mutated(path, changed):
    """`path` holding `changed` for the length of the block, then put back.

    THE TIMESTAMPS TOO, not only the bytes. Rewriting the original content
    still bumps mtime, and the commit gate reads mtime to decide whether a
    file has changed since its checks last ran, so a sweep used to mark every
    file it touched as freshly modified and the gate then refused the commit.
    """
    with open(path) as f:
        original = f.read()
    stat = os.stat(path)
    try:
        with open(path, "w") as f:
            f.write(changed)
        yield
    finally:
        with open(path, "w") as f:
            f.write(original)
        os.utime(path, (stat.st_atime, stat.st_mtime))


def neutral_change(table):
    """(file, its text changed) for an edit that breaks an anchor and changes
    NOTHING the program does: a space before a line end, same syntax tree."""
    for _, relative, find, _, _ in table:
        with open(os.path.join(ROOT, relative)) as f:
            original = f.read()
        changed = original.replace(find, find.replace("\n", " \n", 1), 1)
        if find not in original or find in changed:
            continue
        try:
            if ast.dump(ast.parse(changed)) == ast.dump(ast.parse(original)):
                return relative, changed
        except (SyntaxError, ValueError):
            continue
    return None


def blind_sweep_refusal(baseline):
    """Why this sweep could not tell a defended behavior from any other, or
    None when it can.

    THE SECOND CONTROL. A clean tree staying green says the suite is not
    already red. It does not say the suite is quiet about a change that breaks
    nothing, and twice something here was not: the stranded check, and then
    the test that every anchor is present, each went red for ANY edit to a
    swept file. Every mutation came back `caught` and nothing had looked. So
    make an edit with no effect; it has to survive.

    Asked twice before refusing, because one flaky test would otherwise cost
    the night. Its name is printed either way.
    """
    control = neutral_change(MUTATIONS)
    if control is None:
        return ("REFUSING TO SWEEP: no NEUTRAL CHANGE could be made, so "
                "nothing shows that this\nsweep can report a survivor.")
    relative, changed = control
    for _ in range(2):
        with mutated(os.path.join(ROOT, relative), changed):
            after = run_suite(INSIDE)
        verdict, why = killed_by_measurement(baseline, after)
        if verdict == "survived":
            return None
        names = "".join("\n    %s" % name for name in after[3] + after[5])
        print("a NEUTRAL CHANGE to %s turned the suite red (%s):%s"
              % (relative, why, names or "\n    (it named no test)"))
    return ("REFUSING TO SWEEP: a NEUTRAL CHANGE turned the suite red twice, "
            "so every mutation\nwould read as caught. Something above fails "
            "for any edit to a swept file; make it\nstand down while "
            "run.sweep_in_progress().")


def killed_by_measurement(before, after):
    """Did the mutation turn the suite red by being SEEN, or by crashing?

    (verdict, why) where verdict is "measured", "crashed" or "survived".

    New FAILURES mean an assertion looked at the behaviour and disagreed —
    that is a measurement. New ERRORS with no new failures mean something blew
    up on the way, and whatever was going to check the behaviour may never
    have run. The second is not a pass and is not a fail; it is an unmeasured
    result, and printing a kill count beside it is the lie this exists to
    stop.
    """
    # SLICED, not unpacked. `run_suite` also hands back WHICH tests failed, so
    # the sweep can ask them directly next time instead of asking 1737 tests
    # the same question — and a verdict is still a delta over the counts only.
    _, failures_before, errors_before = before[:3]
    green, failures, errors = after[:3]
    if green is None:
        return "hung", ("the suite did not finish within %ds — a mutation "
                        "that HANGS measures nothing, and waiting for it "
                        "measures nothing either" % SUITE_DEADLINE)
    if green:
        return "survived", "the suite stayed green"
    if failures > failures_before:
        return "measured", "%d assertion(s) disagreed" % (
            failures - failures_before)
    if errors > errors_before:
        return "crashed", (
            "%d test(s) ERRORED and none FAILED — the suite went red by "
            "raising, not by measuring, so whatever was going to check this "
            "may never have run" % (errors - errors_before))
    return "crashed", ("the suite went red without a new failure or error "
                       "this could attribute")


def probe(relative, old, new):
    """Is this behaviour ALREADY defended? One command, before you build.

    The lesson this exists for: I found a rule stated in a docstring and
    violated at twenty sites, and started rewriting all twenty. It was already
    enforced — report_global_leaks() catches exactly that leak, is wired, and
    fires. A risky refactor for a rail that already existed.

    "Check whether it is already enforced" is a judgement, and judgements do
    not harden; writing it down would be the prose-dressed-as-a-rule failure
    it is trying to prevent. What IS checkable is whether a guard is load-
    bearing, and the tool for that is the same mutation the sweep uses — only
    run BEFORE building instead of after, when the answer can still change what
    you do.

    Three outcomes, never two, the same contract this project and a sibling
    both converged on independently:

        0  CAUGHT     something already defends this. Do not build.
        1  SURVIVED   nothing does. Build it, then add a permanent mutation.
        2  NO ANCHOR  the text is not there — you are probing a behaviour that
                      does not exist yet, which is not the same as undefended.
    """
    path = os.path.join(ROOT, relative)
    try:
        with open(path) as f:
            original = f.read()
    except OSError as problem:
        print("cannot read %s: %s" % (relative, problem))
        return 2
    if old not in original:
        print("NO ANCHOR — %r is not in %s.\n"
              "  Nothing was mutated, so a passing suite here would mean "
              "nothing.\n  Probe text that exists, or accept that the "
              "behaviour is not written yet." % (old[:60], relative))
        return 2
    if original.count(old) > 1:
        print("AMBIGUOUS — %r appears %d times in %s.\n"
              "  Be more specific, or the mutation is not the one you meant."
              % (old[:60], original.count(old), relative))
        return 2
    # HELD FOR THE SAME REASON THE SWEEP HOLDS IT: while this lock is taken,
    # run.py knows a mutation in the tree is expected rather than stranded.
    # Without it the stranded check refuses to run the suite, returns 1, and
    # this reads that as CAUGHT — which is how the sweep came to report 133
    # defended behaviours while executing no tests at all.
    _held = sole_sweep()
    # THE CLEAN RUN IS THE CONTROL. Without it a suite that already has a
    # failure would make every mutation look measured, and this tool would be
    # confidently wrong in the direction of "do not build".
    before = run_suite()
    # BAIL BEFORE MUTATING, not after. This check used to sit below the second
    # run, so an already-red suite cost a whole extra suite AND put a
    # deliberately broken program into a tree five other agents execute by
    # absolute path — for a verdict already known to be unattributable. The
    # comment eight lines up says that window is the hazard this file works
    # hardest to keep short; the code opened it for no information at all.
    # Found by writing the first test that ever called this function.
    if not before[0]:
        print("CANNOT TELL — the suite was ALREADY red before this mutation "
              "(%d failed, %d errored).\n  Nothing here can be attributed. "
              "Fix the suite first." % (before[1], before[2]))
        return 2
    with mutated(path, original.replace(old, new, 1)):
        after = run_suite()
    verdict, why = killed_by_measurement(before, after)
    if verdict == "survived":
        print("SURVIVED — nothing defends this. Build the guard, then add a "
              "mutation\n  so it stays defended.")
        return 1
    if verdict == "crashed":
        print("CRASHED, NOT MEASURED — %s.\n"
              "  The suite went red, so the old version of this tool would "
              "have said CAUGHT.\n  It is not: a crash proves the line is "
              "load-bearing, not that anything\n  watches what it DOES. "
              "Whatever was going to check it may never have run.\n\n"
              "  Write the assertion so it FAILS rather than raises — "
              "`(x or {}).get(\"k\")`\n  instead of `x[\"k\"]` — then probe "
              "again. Until then this told you nothing." % why)
        return 2
    print("CAUGHT — something already defends this, and %s. Find out WHAT "
          "before\n  building anything; a second rail for a rule that has one "
          "is a risky\n  refactor for nothing." % why)
    return 0


def red_suite_refusal(baseline):
    """Why the sweep will not run, INCLUDING which tests were already failing.

    The refusal itself is right: a sweep measured against a red suite cannot
    attribute anything to a mutation. It was also unactionable, because it
    printed the two counts and dropped `failing` — the list of tests that
    failed, which `run_suite` already returns and whose docstring says it
    exists so a later run can ask a smaller question.

    The nightly ran red five nights with this exact message and no name, on a
    macOS runner, while the ubuntu `tests` workflow stayed green on the same
    commit. So the subject is a test that skips on ubuntu and runs there — and
    nobody could tell which, because the one instrument that had the answer
    printed a count instead.

    Not reproducible from outside CI: green here, green cold-cloned, green with
    an empty HOME, with no DART_SDK, with `claude` off PATH, and with all of
    those at once. When a failure exists only on the runner, the runner's own
    output is the only instrument there is.

    ERRORED TESTS ARE NAMED SEPARATELY, from `errored` (#53). Before that
    field existed, a control that was red only because a test raised printed
    "0 failed, 1 errored" and then "did not report WHICH", which was true and
    useless. That sentence now appears only when neither list names anyone.

    NO NAMES IS ITS OWN REPORTED STATE rather than an empty list rendered as
    nothing: a suite that failed without saying what is a different fact from
    one that named its failures, and collapsing them is the shape this repo
    keeps removing.
    """
    baseline = SuiteRun(*baseline)
    failed, why = baseline.failing, baseline.why
    # DID NOT FINISH IS NOT RED, and saying so was this message's own version
    # of the defect it exists to report. `run_suite` returns None for green on
    # a TIMEOUT — a deliberate third state — and the caller's `if not
    # baseline.green` collapsed it into "already red". A suite that never
    # produced a verdict has nothing red in it; it has nothing in it at all.
    #
    # The nightly printed "the suite is already red (0 failed, 0 errored)" for
    # six nights, which reads as a contradiction and sent every reader looking
    # for a failing test that did not exist. What had actually happened was
    # that run.py exited before reporting.
    if why and why.startswith("PASSED"):
        return ("REFUSING TO SWEEP: the suite PASSED but the run still "
                "failed, so there is no usable\ncontrol. This is not a red "
                "suite and not a broken test. The run %s" % why)
    if why:
        return ("REFUSING TO SWEEP: the suite DID NOT FINISH, so there is "
                "nothing to measure against.\nThis is not a red suite — a red "
                "suite names something. The run %s" % why)
    said = ["REFUSING TO SWEEP: the suite is already red (%d failed, %d "
            "errored).\nNothing measured against it could be attributed to a "
            "mutation." % (baseline.failures, baseline.errors)]
    # ERRORED TESTS ARE NAMED TOO, under their own heading (#53). The nightly
    # refused twice with "0 failed, 1 errored" and no name, because run.py's
    # only id line was FAILED-IDS, which leaves errors out on purpose for the
    # killer ledger. A test that raised is just as much the reason the control
    # is red. It is labelled as ERRORED, not folded in with the failures,
    # because "it raised" and "an assertion disagreed" send the reader to
    # different places.
    errored = baseline.errored
    if failed:
        said.append("Already failing BEFORE any mutation was applied:")
        said.extend("    %s" % test for test in failed)
    if errored:
        said.append("Already ERRORED BEFORE any mutation was applied (it "
                    "raised; no assertion ran to fail):")
        said.extend("    %s" % test for test in errored)
    if not failed and not errored:
        said.append("It did not report WHICH tests — so this run cannot say, "
                    "and that is its own defect.")
    said.extend(baseline.reasons)
    return "\n".join(said)


def sweep_exit_code(crashed, survivors, share, slice_index=0):
    """The sweep's verdict, as a function, because as a branch it never ran.

    A CEILING, NOT A PASS. Thirteen mutations were killing their tests by
    raising rather than by being measured — a debt that existed invisibly for
    as long as the sweep was reporting `caught` about a suite it never ran.
    Blocking every commit until all of them are rewritten would be a gate
    nobody can satisfy, and a gate nobody can satisfy gets switched off;
    letting them pass silently is how they got here. So: they are named, they
    do not count as caught, and the number may only go DOWN.

    THE CEILING USED TO BE GUARDED BY `if crashed and not share:` AND SO NEVER
    FIRED IN PRODUCTION. `sweep_in_a_copy` sets SHARD on every worker it
    spawns, and the sweep always runs through it, so `not share` was false in
    every process that ever evaluated the condition. The only caller reaching
    it was the test suite, which calls into this with no SHARD set. The
    result: 100% line coverage, `verify: all owed checks passed ✓`, and one
    CRASHED mutation named in the output of all three sweeps of the run that
    finally caught it. A guard whose only caller is its own test is not a
    guard — and coverage cannot tell the two apart, because the line really
    was executed.

    It is a FUNCTION now for that reason and not for tidiness. The decision
    was unreachable from a test at the value of `share` production uses, so
    the only thing that could have caught this was reading the log of a
    twenty-minute sweep closely enough to notice the exit code disagreed with
    the report. That is not a check.

    WHAT THE SHARDED CHECK STILL MISSES, stated because a share sees its own
    crashes and not the whole list: comparing a SHARE's count against the
    global ceiling can only under-report. `share_crashed > CEILING` implies
    `total_crashed > CEILING`, so this never fails a run that should pass —
    but with a ceiling above 0, crashes spread thinly across eight shards
    could each sit under it and total more. At CEILING = 0 the two are
    identical, which is the only reason this is sufficient today. Raising the
    ceiling means aggregating in the parent before comparing.
    """
    if len(crashed) > CRASHED_CEILING:
        print("\n%d mutations CRASHED, and the ceiling is %d. A NEW "
              "behaviour is being\nmeasured by an exception rather than "
              "by an assertion — fix it here rather\nthan raising the "
              "number." % (len(crashed), CRASHED_CEILING))
        return 1
    if crashed and not share:
        print("\n(%d of a permitted %d — this number may only go down.)"
              % (len(crashed), CRASHED_CEILING))
    if survivors:
        return 1
    # REACHED ONLY WHEN NOTHING CRASHED, and that is the early return above
    # doing it rather than a condition here. This sentence used to print
    # unconditionally, six lines below a report naming a mutation that was NOT
    # caught by an assertion — the skimmable summary saying the opposite of
    # the detail, and the detail is the half that gets scrolled past. Both
    # were symptoms of one cause: the ceiling did not fire in a shard, so
    # control carried on past it.
    #
    # A SECOND GUARD HERE WOULD BE DEAD CODE AT CRASHED_CEILING = 0. I wrote
    # one, and the mutation that reverts it SURVIVED — not because nothing
    # defends it but because nothing can reach it. The warning that belongs
    # here instead is at the constant, where someone would raise it.
    print("Every reverted fix in this share was caught BY A FAILING "
          "ASSERTION.")
    # THE ACCOUNTING IS A PROPERTY OF THE WHOLE LIST, not of a share, so one
    # worker owns it. Printed by every shard it would be eight identical
    # reports of the same set, and eight chances to read a repeat as a
    # confirmation.
    # And ONE SLICE: three runners each printing it would be the same repeat
    # one level further out.
    if slice_index or (share and not share.startswith("0/")):
        return 0
    return 1 if report_unaccounted() else 0


def main():
    if "--probe" in sys.argv:
        ap = argparse.ArgumentParser(prog="mutate.py --probe")
        ap.add_argument("--probe", required=True, help="file to mutate")
        ap.add_argument("--old", required=True)
        ap.add_argument("--new", required=True)
        args = ap.parse_args()
        return probe(args.probe, args.old, args.new)
    if "--verify-slices" in sys.argv:
        ap = argparse.ArgumentParser(prog="mutate.py --verify-slices")
        ap.add_argument("--verify-slices", nargs="+", required=True,
                        metavar="LOG", help="every slice's sweep log")
        return verify_slices(ap.parse_args().verify_slices)
    if "--merge-killers" in sys.argv:
        ap = argparse.ArgumentParser(prog="mutate.py --merge-killers")
        ap.add_argument("--merge-killers", nargs="+", required=True,
                        metavar="FILE", help="OUT, then ledgers to merge; a "
                                             "later one wins")
        out, *found = ap.parse_args().merge_killers
        return merge_killers(out, found)

    # BEFORE THE COPY, so a bad --slice is refused in a second rather than
    # after the tree has been copied once per worker.
    refuse_unknown(sys.argv[1:])
    where = requested_slice(sys.argv[1:])

    # ISOLATE FIRST. Everything below mutates source files, and until this
    # returns we are standing in a tree five other agents execute.
    if os.environ.get(IN_COPY) != "1":
        return sweep_in_a_copy()

    _lock = sole_sweep()   # held for the life of the process
    mine = my_share(my_slice(MUTATIONS, where))
    share = os.environ.get(SHARD)
    # THE LOG SAYS WHICH PART IT MEASURED. A sliced run's banner that read
    # like a whole one would make a log of a third of the table look like a
    # report on all of it.
    cut = []
    if where[1] > 1:
        cut.append("slice %d/%d" % where)
    if share:
        cut.append("shard %s" % share)
    print("Reverting %d shipped fixes%s; each must turn the suite red BY "
          "FAILING AN\nASSERTION. A crash is not a measurement.\n"
          % (len(mine), "" if not cut else " (%s of %d total)"
             % (", ".join(cut), len(MUTATIONS))))
    # THE CONTROL, taken once. Every verdict below is a diff against it, so a
    # suite that is already red cannot make every mutation look measured.
    #
    # IT MUST MATCH the runs it is compared against — a delta is only
    # meaningful between two readings of the same suite.
    baseline = run_suite(INSIDE)
    # ONLY ITS OWN mutations. A worker that also wrote back what it had read
    # about the others would stamp old entries as the newest.
    everyone = read_killers()
    ledger = {m[0]: everyone[m[0]] for m in mine if m[0] in everyone}
    if not baseline[0]:
        # NAME THEM. This printed the two counts and dropped `baseline.failing`,
        # which is the list of tests that failed — a value `run_suite` already
        # returns, and whose own docstring says it exists so a later run can
        # ask a smaller question.
        #
        # The refusal is correct: a sweep measured against a red suite
        # attributes nothing. It was also unactionable. The nightly ran red
        # five nights running with this exact message and no name, on a macOS
        # runner, while the ubuntu `tests` workflow stayed green on the same
        # commit — so the subject is a test that skips on ubuntu and runs
        # there, and nobody could tell which without a name.
        #
        # Not reproducible from outside CI either: green here, green
        # cold-cloned, green with an empty HOME, with no DART_SDK, with
        # `claude` off PATH, and with all of those at once. When a failure
        # only exists on the runner, the runner's own output is the only
        # instrument there is, and it was throwing the answer away.
        print(red_suite_refusal(baseline))
        return 1
    if blind := blind_sweep_refusal(baseline):
        print(blind)
        return 1
    told, unsettled = Verdicts(), []
    survivors, crashed = told.survivors, told.crashed
    for mutation in mine:
        name, relative, find, replace, consequence = mutation
        path = os.path.join(ROOT, relative)
        with open(path) as f:
            original = f.read()
        # AMBIGUOUS IS NOT ACCEPTABLE HERE EITHER, and only `probe` used to
        # say so. The sweep replaced the FIRST match, so a mutation whose
        # anchor appeared three times quietly neutered a different function
        # than the one it named — and then reported `caught`, because the
        # place it actually hit was well defended. That is a mutation lying
        # about which behaviour it measured, which is worse than one that
        # fails to find its anchor at all.
        if original.count(find) > 1:
            print("  ?? %-38s AMBIGUOUS in %s (%d matches)"
                  % (name, relative, original.count(find)))
            survivors.append(
                (name, "anchor matches %d places — the sweep would mutate the "
                       "first, which may not be the one this names"
                 % original.count(find)))
            continue
        if find not in original:
            print("  ?? %-38s ANCHOR MISSING in %s" % (name, relative))
            survivors.append((name, "anchor no longer present — mutation stale"))
            continue
        known = ledger.get(name)
        with mutated(path, original.replace(find, replace, 1)):
            verdict, why = sweep_verdict(baseline, path, original,
                                         find, replace, name, ledger)
        if ledger.get(name) != known:
            # NOW, not at the end: a night cut off at its time limit used to
            # throw away everything it had learned, so the next night was as
            # slow and was cut off in the same place.
            save_killers(ledger)
        if verdict in ("survived", "crashed"):
            print("  .. %-38s nothing inside measured it; the outside tests "
                  "are next" % name)
            unsettled.append((mutation, verdict, why))
            continue
        told.settle(name, consequence, verdict, why)
    settle_outside(unsettled, ledger, told)

    print()
    if crashed:
        print("%d mutation(s) CRASHED rather than being measured. The suite "
              "went red,\nso this used to print `caught` beside them — it is "
              "not the same claim.\nThe assertions meant to see the behaviour "
              "may never have run:" % len(crashed))
        for name, why in crashed:
            print("  ? %s: %s" % (name, why))
        print("\n  Remedy: make the assertion FAIL rather than raise — "
              "`(x or {}).get(\"k\")`\n  instead of `x[\"k\"]` — so a "
              "neutered producer flips it instead of\n  killing the test that "
              "was going to check it.")
    if survivors:
        print("%d mutation(s) SURVIVED — those behaviours are covered but not "
              "defended:" % len(survivors))
        for name, why in survivors:
            print("  - %s: %s" % (name, why))
    # EVERY WORKER WRITES, each to its own file, because each learned the
    # killers for a different 28 mutations. Letting shard 0 own this the way
    # it owns the accounting would discard seven-eighths of what the run
    # found — and the next sweep would look like the cache had not worked.
    save_killers(ledger)
    # REACHED ONLY BY A WORKER THAT WENT THROUGH ITS WHOLE SHARE. The red-suite
    # refusal returns before this, and a cancelled worker never gets here —
    # both leave their mutations out of the record, which is what they are.
    print(swept_record(where, share, [m[0] for m in mine]))
    return sweep_exit_code(crashed, survivors, share, where[0])


if __name__ == "__main__":
    sys.exit(main())
