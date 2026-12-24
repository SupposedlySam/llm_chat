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
| S4 peeked | `pending`, or a hook's `read --peek`, saw it; nothing is consumed (PEND-001) |
| S5 handed over | the delivery hook printed it, or the listener posted it to the inbox or wrote it to stderr |
| S6 claimed | `read --through SEQ` moved the cursor past it, on the server or in `room-state/` (READ-011, READ-012) |
| S7 delivered | the text reached the session, as `additionalContext` or as an inbox post |
| S8 parked | written to `wake.undelivered` (WAKE-004) |
| **SX** | **lost**: claimed and never delivered |
| **SD** | **doubled**: delivered by two paths |

Both hooks peek, hand the text over, and only then claim it, and only through the last
message they handed over. So on each path the order is S4 → S5 → S6. A crash before S5
leaves the message in S2 with nothing claimed, and the next path delivers it.

**One hand-over at a time, per session.** A hook holds the session's `handover.lock`
from its peek to its claim, and at no other time. The delivery hook tries it once. If the
listener holds it, that tool call delivers nothing, because the listener is handing those
messages over right then. The listener waits up to 15 s for it, then goes ahead. The lock is
never held while the listener waits on its doorbells, nor while it judges a post (L6).

**A claim that fails is remembered.** When the claim is refused or runs out of time, the hook
writes the last message it handed over (its seq and time) to `handed.json` in the session's
directory. The next pass in that room does not show that message, or any before it, again.
It claims through it instead. The entry counts only while the peek still holds a message
with that seq and that time. In every other case (the claim landed after all, or the room
was deleted and opened again) the entry is dropped and delivery goes on as normal.

| transition | rows | a crash here |
|---|---|---|
| S0 → S1 → S2 | SAY-015, SAY-016 | the key settles; the same command finds the stored copy or sends once |
| S2 → S3 | WAKE-003, ADDR-005, ADDR-006 | no listener: it stays in S2, for a tool call or the next listener's opening pass |
| S2/S3 → S4 | PEND-001, DELIV-001, WAKE-001 | nothing changes |
| S4 → S5 → S7 by context | DELIV-001, DELIV-002 | at most 15 are shown. The rest stay in S2, and a line says how many and when they arrive (DELIV-003d) |
| S4 → S5 by inbox post **[U]** | WAKE-001 | before the post returns: stays in S2 (DELIV-003c) |
| S5 → S7 by inbox post **[U]** | WAKE-001, WAKE-004c | the inbox takes the bytes and closes unread: see below |
| S5 → S7 by exit 2 **[U]** | WAKE-001, LEGACY-002 | stderr is flushed before the claim; the host must read it |
| S5 → S8 | WAKE-004 | the post fails: saved, then claimed, and `doctor` reports it |
| S5 → S6 | READ-012 | the claim fails or times out: `handed.json` keeps the message from being shown again (DELIV-003e) |
| S4 ∥ S4 | DELIV-003b | the hand-over lock: the tool call delivers nothing while the listener hands over |

**The inbox has no acknowledgement.** The listener writes the wake's text to `wake.posted`
before it posts, and then stays up to judge the post (L6). A turn that follows within the
grace window (90 s, `LLM_CHAT_REWAKE_GRACE_SEC`) deletes the file. So does a turn still
running then, if it has run a tool in this session (`tool.ran`). If no turn follows by the
window plus a margin of up to 20 s, the listener goes back to listening (L4) and posts the
text again after each gap in `LLM_CHAT_WAKE_RETRY_GAPS`. The default is `0,600`: once at the
miss and once ten minutes later, at most 5 tries more whatever the setting. A try says that
no turn followed the earlier post, and that it may repeat a wake already seen. A ring during
a gap posts at once, and the pending text rides along as the next try. When the tries run
out, the text moves to `wake.undelivered`, `wake.missed` records how many posts were made
and which pid is still listening, and the listener goes on listening. One chain of tries per
listener: after it gives up, later wakes are posted once each.

The bound is what makes a host that holds the post harmless. On 2026-12-23 a post waited for
an approval nobody gave, and no turn followed. Each try then costs one more held post, and
the third is never made. A turn that took the wake and has run no tool yet looks exactly
like a miss, so a try may repeat a wake. To keep that cost small, a transcript
(`transcript_path`) written after the post stops the next try; a missing or unreadable
transcript is no evidence either way. A post that fails, a try or not, goes the usual way
(S8, or left in S2 when not even the save worked), ends the chain, and holds the next post
back for 5, 15, 45, 135, then 300 s, so an inbox that refuses everything is not hammered.

The exit-2 path has no listener left to try again: its watcher (`--watch`) moves the text to
`wake.undelivered` after the window, once. An inbox that takes the bytes and closes them
unread looks different on each platform. On Linux the close resets the connection, the post
fails, and the wake is saved at once. On macOS the client sees a clean end of stream and
counts the wake as posted, and the listener saves it when its tries run out. Either way it
ends in S8 (WAKE-004c). One case is left open: a turn that starts for another reason inside
the window, such as a person typing, reads as the wake landing. On macOS that turn deletes
the kept text and the message is **SX** (WAKE-004d).

A room-state cursor (READ-011) is an S6 the next `read` honours: a refused cursor update does
not deliver the message again, and a `--through` below it does not move it back. `say` never
reports a message as its sender's new input: own messages skip S4 for the sender (DELIV-003).

## Listener, per session

| state | meaning | rows |
|---|---|---|
| L0 none | no listener for this session | |
| L1 armed | the Stop or SessionStart hook started one: detached when the inbox is usable, otherwise in the hook itself (exit 2) | WAKE-001, LEGACY-002 |
| L2 bells | it claimed `wake.pid`, wrote `wake.alive`, and bound one doorbell per room (none when the path cannot fit) | WAKE-003, WAKE-003b, WAKE-005 |
| L3 opening passes | two peeks of every room, which catch what arrived while no bell existed | DELIV-003 |
| L4 waiting | on its doorbells, or the heartbeat (`LLM_CHAT_HEARTBEAT_SEC`, 300 s) | WAKE-003 |
| L5 fired | took the hand-over lock, peeked, posted the wake or exited 2 with it, and claimed it. The exit-2 listener then exits, leaving a watcher; the inbox listener goes to L6 | WAKE-001, WAKE-002 |
| L6 judging | the inbox listener waits until its post plus the grace window and margin, acting on no ring. A tool run since the post is a landing: it exits, and that turn's Stop arms the next one. A miss returns it to L4 with a try due after the next gap, or, with no tries left, the text parked | WAKE-004c, WAKE-005 |

Side exits: **Lr** replaced (a newer listener of the same session ends it; another
session's is left alone, WAKE-005); **Lo** orphaned (its inbox no longer answers); **Lc**
its rooms closed; **Ld** killed. A message rung while the listener is in L2 or L3 is
caught by L3. One rung in L4 wakes it at once. One whose ring was missed waits for the
heartbeat. One rung in L6 waits until the post is judged, up to the window and margin, and is
then posted without another ring; `doctor` calls the listener healthy meanwhile. Every exit
writes its reason to `wake.exit`. A text waiting in a gap is parked on Lo and Lc; on Lr the
newer listener's Stop parks it.

`wake.alive` is written once on entering L2 and again on entering L4. The fake host's
`settled()` waits for both writes, so a case that sends "after the listener settled" sends
in L4.

## The cases that were checked

Ranked: losses first, then duplicates, then cases that held.

| case | path in the model | result | where |
|---|---|---|---|
| a turn starts for another reason inside the grace window after a dropped post | S5 counted as S7; that turn deletes `wake.posted` | **loss on macOS** (WAKE-004d). On Linux the post failed first, so S8 | `test_questionable`, measured on macOS; the Linux half is reasoned from WAKE-004c's measured failed post |
| a listener dies after its post returned and before its claim | S5, then Ld before S6 | **duplicate**: nothing was claimed, so the next path shows it again | reasoned, not measured: the window is one subprocess call |
| a woken turn runs longer than the window without running a tool | S7, judged a miss in L6 | **duplicate, bounded**: posted again at the first gap, saying it may repeat a wake. A transcript written after the post stops the try | reasoned; the transcript check is in `test_wake_retry`. Whether the real host writes the transcript then is **[U]** |
| no turn follows a posted wake (a host holding it) | S5 counted as S7; L6 → L4 per try, then S8 | held: posted 3 times at the gaps, then parked; the listener stays up and posts the next message; `doctor` gives the tries and the live pid | `test_wake` `RetryWakeTest`, measured |
| a message rung while a post is judged | S2 during L6 | held: posted once the post is judged, without another ring; `doctor` says healthy | `test_wake`, measured |
| a message rung during a gap | S2 during L4 with a try pending | held: posted at once, carrying the pending text as the next try | `test_wake`, measured |
| a person types during a gap | `tool.ran` after the post | held: no more tries; the listener exits as landed without claiming the new message, and the next tool call delivers it | `test_wake`, measured |
| a Stop, or the session ending, during a gap | Lr or Lo with a text pending | held: S8 either way | `test_wake`, measured |
| a wake on the exit-2 path that no turn follows | S5 by exit 2, then the watcher | held: S8 after the window, one post, `listening` empty | `test_wake`, measured |
| the inbox refuses every post | S5 → S8 each time | held: posts back off to one per 300 s, nothing is claimed unsaved | `test_wake_retry`, on a fake clock |
| a try's post fails | S5 → S8 for the old and new text together | held: the chain ends, listening goes on | `test_wake_retry`, on a fake clock |
| a listener dies inside its post | S4, then Ld before S5 completes | held: nothing claimed; the next tool call delivers it once (DELIV-003c) | `test_questionable`, measured |
| a claim lands but answers after the hook's 8 s limit | S5, then S6 at the server while the hook kills its claim | held: shown once and not again (DELIV-003e) | `test_questionable`, measured on the delivery hook; the listener's claim has the same 8 s limit, by reading |
| more than 15 waiting at one tool call | S5 and S6 for 15; the rest S2 | held: the next tool call delivers the rest (DELIV-003d) | `test_questionable`, measured |
| the inbox accepts and closes unread | S5 counted as S7 on macOS; a failed post on Linux | held: S8 on both (WAKE-004c) | `test_questionable`, measured on macOS, and on Linux in CI on 2026-12-23 |
| a tool call while the listener hands over | S4 ∥ S4 | held: the tool call delivers nothing, the listener's claim lands, and no path shows it again (DELIV-003b) | `test_questionable`, measured, overlap asserted at the server |
| the tool call right after a wake, while its listener judges | L6; a new message in S2 | held: the listener does not post it, and the tool call takes the lock and delivers the new message, not the wake's (DELIV-001) | `test_questionable`, measured |
| a message lands between the Stop hook's last read and the listener arming | S2 while L1/L2 | held: L3 finds it, delivered once | `test_delivery`, DELIV-003 |
| two sessions share one project | two listeners, per-session records | held: each wakes its own session; re-arming replaces only its own | `test_wake`, WAKE-005 |
| a session ends mid-delivery | the inbox is gone at the post | held: S8, and `doctor` reports it | `test_wake`, WAKE-004 |
| the temp dir is too long for any bell | L2 with no bell | held: the heartbeat delivers it | `test_wake`, WAKE-003b |

Not judged here: whether a wake that never produced a turn is reported (WAKE-004b). The
cases above shorten the grace window with `LLM_CHAT_REWAKE_GRACE_SEC` to see the text
saved, but none of them judges the report.

## What the model rests on

The fake host's parts and what was measured are listed in the docstring of
`test/conformance/host.py`. These rules rest on a part that was **not** measured against a
real Claude Code:

- **[U] The hook env carries `CLAUDE_CODE_MESSAGING_SOCKET` and `_TOKEN`.** The names were
  seen in a session's Bash tool env. That a hook gets them is inferred from an end-to-end
  wake measured on 2026-10-07. This affects WAKE-001's inbox path, and every inbox case.
- **[U] What the real inbox does with a connection**: whether it reads before closing, how it
  acks, what it does with an empty connection or a bad token. WAKE-004c and WAKE-004d
  depend on the inbox closing with unread bytes. The fake does that on purpose; nobody has
  seen the real one do it.
- **[U] asyncRewake**: that the host runs the Stop hook in the background, and turns exit 2
  plus stderr into a turn. This affects WAKE-001's fallback and LEGACY-002.
- **[U] A post becomes a turn.** The fake never models the model. A case that wants a
  turn fires PostToolUse and then Stop itself (`FakeHost.turn()`).
- **What the host does with a post it holds**, from one observed case. In the 2026-12-23
  incident the session's transcript has no entry between 2 minutes before the held post and
  the person typing 59 minutes after it: no turn, no tool run and no write. So a hold does not
  trip the transcript check. If a later host writes the transcript on receiving a post, the
  check stops every try and a held wake is parked after one post.
- **[U] A finished turn's last transcript write.** Claude Code records its Stop hooks after
  they return. A wake posted by a listener's opening pass (L3) may come before that write, and
  then a miss is not tried again: the text is parked, and the listener goes on listening.
- **[U] Hook timeouts.** The fake kills a hook at the `timeout` its registration names. The
  delivery hook's claim must finish within 9 s of the hook starting and gets at most 8 s.
  With under a second left it is not tried, and the hand-over goes to `handed.json`. These
  are the hook's own limits, not the host's, so DELIV-003e does not depend on the host.

The managed-settings files `/Library/Application Support/ClaudeCode/managed-settings.json`
and `/etc/claude-code/managed-settings.json` cannot be redirected into a sandbox. Where one
exists, every host case skips, and the suite prints which rows were NOT JUDGED ON THIS RUN.

## Across an upgrade

A listener of the version before this one and one of this version share every file, so
newest-wins (WAKE-005) holds across the two: whichever Stop ran last ends the other.

- An **older listener** never judges: it posts once and exits, leaving a `--watch` watcher.
  It reads no tries fields. If it finds a `wake.posted` left by a newer listener between
  tries, it parks that text before keeping its own. That can show a message twice, never
  lose it.
- An **older `doctor` or delivery hook** reading a newer `wake.missed` ignores `tries`,
  `max_tries`, `gave_up`, `next_at` and `listening`, and reports a single miss.
- A **newer `doctor`** reading an older `wake.missed` (no `tries`) says that listener posted
  the wake once and does not try again.
