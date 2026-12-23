# Delivery and waking: a state model

This page models how one message gets from `say` to an agent's context: on which paths, in
which states, and what a crash in each state does. Rows in [behaviors.md](behaviors.md) are
named by ID. The conformance cases in `test/conformance/test_delivery.py`, `test_wake.py`,
`test_owed.py` and `test_questionable.py` (`DeliveryGapTest`) walk these states from
outside. They run the hooks that `setup` registers through a fake Claude Code host
(`test/conformance/host.py`).

**Marks.** A transition marked **[U]** depends on a part of the host that was not measured
(see [What the model rests on](#what-the-model-rests-on)). Each result says where it was
measured. Everything here was measured on macOS on 2026-12-23 against a fake zonai, unless
it says otherwise.

## Message, per member and room

| state | meaning |
|---|---|
| S0 unsent | `say` has not run, and its `--once` key, if any, is free |
| S1 keyed | `say --once`: the key is recorded and the send is pending (SAY-015) |
| S2 stored | the row is on the server, with its seq taken under the room lock |
| S3 rung | a doorbell of a woken member accepted the ring (WAKE-003) |
| S4 peeked | `pending` saw it; nothing is consumed (PEND-001) |
| S5 claimed | a `read` fetched it past the cursor, and its text is in the reader's memory |
| S6 rendered | printed by the hook, or posted to the inbox |
| S7 committed | the cursor has moved past it, on the server or in `room-state/` (READ-011) |
| S8 delivered | the text reached the session, as `additionalContext` or as an inbox post |
| S9 parked | written to `wake.undelivered` (WAKE-004) |
| **SX** | **lost**: committed and never delivered |
| **SD** | **doubled**: delivered by two paths |

`read` prints first and commits its cursor last. A hook renders what `read` printed, after
`read` exits. So on each path the order is S5 → S6 (inside `read`) → S7 → the hook's own
S6 → S8. A crash before S7 leaves the message in S2, and the next path delivers it.

| transition | rows | a crash here |
|---|---|---|
| S0 → S1 → S2 | SAY-015, SAY-016 | the key settles; the same command finds the stored copy or sends once |
| S2 → S3 | WAKE-003, ADDR-005, ADDR-006 | no listener: it stays in S2, for a tool call or the next listener's opening pass |
| S2/S3 → S4 | PEND-001 | nothing changes |
| S2 → S5 → S7 (tool call) | DELIV-001, DELIV-002, READ-011 | before S7: stays in S2. After S7, before the hook prints: **SX** (DELIV-003e) |
| S2 → S5 → S7 (listener) | WAKE-001, WAKE-002 | after S7, before the post: **SX** (DELIV-003c) |
| S7 → S8 by context | DELIV-001, DELIV-002 | at most 15 shown; the rest are **SX** (DELIV-003d) |
| S7 → S8 by inbox post **[U]** | WAKE-001 | the inbox takes the bytes and closes unread: **SX** on macOS (WAKE-004c) |
| S7 → S8 by exit 2 **[U]** | WAKE-001, LEGACY-002 | the host must read stderr |
| S7 → S9 | WAKE-004 | the post fails: saved, and `doctor` reports it |
| S5 ∥ S5 | DELIV-003 | the per-session read lock serialises the paths, but fails open after 5 s: **SD** (DELIV-003b) |

A room-state cursor (READ-011) is an S7 the next `read` honours: a refused cursor update does
not deliver the message again. `say` never reports a message as its sender's new input:
own messages skip S5 for the sender (DELIV-003).

## Listener, per session

| state | meaning | rows |
|---|---|---|
| L0 none | no listener for this session | |
| L1 armed | the Stop or SessionStart hook started one: detached when the inbox is usable, otherwise in the hook itself (exit 2) | WAKE-001, LEGACY-002 |
| L2 bells | it claimed `wake.pid`, wrote `wake.alive`, and bound one doorbell per room (none when the path cannot fit) | WAKE-003, WAKE-003b, WAKE-005 |
| L3 opening passes | two reads of every room, which catch what arrived while no bell existed | DELIV-003 |
| L4 waiting | on its doorbells, or the heartbeat (`LLM_CHAT_HEARTBEAT_SEC`, 300 s) | WAKE-003 |
| L5 fired | posted the wake, or exited 2 with it; then it exits | WAKE-001, WAKE-002 |

Side exits: **Lr** replaced (a newer listener of the same session ends it; another
session's is left alone, WAKE-005); **Lo** orphaned (its inbox no longer answers); **Lc**
its rooms closed; **Ld** killed. A message rung while the listener is in L2 or L3 is
caught by L3. One rung in L4 wakes it at once. One whose ring was missed waits for the
heartbeat.

`wake.alive` is written once on entering L2 and again on entering L4. The fake host's
`settled()` waits for both writes, so a case that sends "after the listener settled" sends
in L4.

## The cases that were checked

Ranked: losses first, then duplicates, then cases that held.

| case | path in the model | result | where |
|---|---|---|---|
| a listener dies between its read and its post | listener S7, then Ld before S8 | **loss** (DELIV-003c) | `test_questionable`, measured |
| a hook kills `read` at 8 s after the server took the cursor | tool call S7, then killed before S6 | **loss** (DELIV-003e) | `test_questionable`, measured on the delivery hook; the listener's `read` has the same 8 s limit, by reading |
| more than 15 waiting at one tool call | S7 for all, S8 for 15 | **loss** (DELIV-003d) | `test_questionable`, measured |
| the inbox accepts and closes unread | listener S7, then a post counted as S8 | **loss on macOS** (WAKE-004c); Linux reasoned to S9 | `test_questionable`, measured on macOS only |
| two paths reach a message together | S5 ∥ S5 after the lock fails open | **duplicate** (DELIV-003b) | `test_questionable`, measured, overlap asserted at the server |
| a message lands between the Stop hook's last read and the listener arming | S2 while L1/L2 | held: L3 finds it, delivered once | `test_delivery`, DELIV-003 |
| two sessions share one project | two listeners, per-session records | held: each wakes its own session; re-arming replaces only its own | `test_wake`, WAKE-005 |
| a session ends mid-delivery | the inbox is gone at the post | held: S9, and `doctor` reports it | `test_wake`, WAKE-004 |
| the temp dir is too long for any bell | L2 with no bell | held: the heartbeat delivers it | `test_wake`, WAKE-003b |

Not judged here: a wake that never produced a turn (WAKE-004b). It needs the waker's fixed
110 s grace, which no setting shortens.

## What the model rests on

The fake host's parts and what was measured are listed in the docstring of
`test/conformance/host.py`. These rules rest on a part that was **not** measured against a
real Claude Code:

- **[U] The hook env carries `CLAUDE_CODE_MESSAGING_SOCKET` and `_TOKEN`.** The names were
  seen in a session's Bash tool env. That a hook gets them is inferred from an end-to-end
  wake measured on 2026-10-07. This affects WAKE-001's inbox path, and every inbox case.
- **[U] What the real inbox does with a connection**: whether it reads before closing, how it
  acks, what it does with an empty connection or a bad token. WAKE-004c's loss depends on
  the inbox closing with unread bytes. The fake does that on purpose; nobody has seen the
  real one do it.
- **[U] asyncRewake**: that the host runs the Stop hook in the background, and turns exit 2
  plus stderr into a turn. This affects WAKE-001's fallback and LEGACY-002.
- **[U] A post becomes a turn.** The fake never models the model. A case that wants a
  turn fires PostToolUse and then Stop itself (`FakeHost.turn()`).
- **[U] Hook timeouts.** The fake kills a hook at the `timeout` its registration names. The
  8 s limit in DELIV-003e is the hook's own limit on `read`, not the host's, so that loss
  does not depend on the host.

The managed-settings files `/Library/Application Support/ClaudeCode/managed-settings.json`
and `/etc/claude-code/managed-settings.json` cannot be redirected into a sandbox. Where one
exists, every host case skips, and the suite prints which rows were NOT JUDGED ON THIS RUN.
