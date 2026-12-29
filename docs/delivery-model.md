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
it says otherwise. The transcript cases were measured on 2026-12-24.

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
| SA set aside | no more tries are coming and the transcript never showed the wake: kept in `wake.held.<id>` for the session's next tool call, and counted by `pending` (WAKE-006a, PEND-002) |
| S7 delivered | the text reached the session, as `additionalContext`, or as a wake its transcript shows |
| S8 parked | written to `wake.undelivered`: the post failed (WAKE-004), or nobody can tell whether it arrived |
| **SX** | **lost**: claimed, not delivered, and saved nowhere. No checked case ends here |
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
| S5 → S7 by inbox post | WAKE-001, WAKE-004c, WAKE-004d | the inbox holds the post, or closes it unread: `wake.posted` keeps the text, see below |
| S6/SA → S7 by a tool call | WAKE-004e, WAKE-006a | the text is printed, then its file is deleted: a crash between shows it twice |
| S6 → SA | WAKE-006a, WAKE-006c | one rename of `wake.posted`: the text is in one file or the other |
| S5 → S7 by exit 2 **[U]** | WAKE-001, LEGACY-002 | stderr is flushed before the claim; the host must read it |
| S5 → S8 | WAKE-004 | the post fails: saved, then claimed, and `doctor` reports it |
| S5 → S6 | READ-012 | the claim fails or times out: `handed.json` keeps the message from being shown again (DELIV-003e) |
| S4 ∥ S4 | DELIV-003b | the hand-over lock: the tool call delivers nothing while the listener hands over |

**The inbox has no acknowledgement, and the transcript stands in for one.** Each wake ends with an
id of its own. The listener writes the text to `wake.posted` before it posts, with the id, the path
of the session's transcript and how long that file is, and marks the record `claimed` after the
claim (S6). From then on it is the only copy. `bin/llm_chat_posted.py` looks for the id in what the
transcript gained since the post, and has three answers:

| the transcript | means | the text |
|---|---|---|
| shows the id | S7 | deleted |
| can be read and does not show it | not there yet, whatever else the session did | kept, and tried again; set aside (SA) when no try is left |
| cannot be read, or none was named | no telling. A tool call since the post, or a turn end inside the grace window, counts as the landing | parked (S8), never deleted |

**A host can stand in for the transcript.** One that runs another kind of session has no Claude
transcript, so every wake it took ended in the last row. It can name a file in
`LLM_CHAT_WAKE_RECEIPTS` and write a wake's id there once it holds the wake safely itself. The id
in that file is S7, as in the first row. Without it, the table above decides as if no file were
named, so the file can only add a yes.

A tool call or a turn end is not proof, because the listener posts into busy sessions too. The host
holds the post, the work goes on, and its next tool call follows the post without having anything to
do with it. Both used to delete the text.

From S6 without S7, one of these comes first:

- **A tool call**, 5 s or more after the post: the delivery hook prints the kept messages under the
  hand-over lock, deletes the text, and marks the request handed over, so nothing posts it again
  (WAKE-004e). It hands over the ones set aside (SA) in the same way, oldest first, up to 15
  messages a call; a wake is never split, and one always goes. A record not marked `claimed` is left alone: its listener died before the claim, and
  the server still has the messages (DELIV-003c). SessionStart hands nothing over.
- **The judging** (L6), at the grace window (90 s, `LLM_CHAT_REWAKE_GRACE_SEC`) plus a margin of up
  to 20 s. The listener goes back to L4 and posts the text again after each gap in
  `LLM_CHAT_WAKE_RETRY_GAPS`. The default is `0,600`: at the miss, and ten minutes after the second
  try is judged, at most 5 tries more whatever the setting. A gap counts from the time a post is
  due to be judged. A ring during a gap posts at once, and the pending text rides along as the next
  try. When the tries run out the text is set aside, `wake.missed` records how many posts were made and
  which pid is still listening, and the listener goes on. One chain of tries per listener: after it
  gives up, later wakes are posted once each.
- **A turn end**: the Stop hook leaves the text and its note alone. The listener it starts takes the
  record over, with the tries already made and the time of the post, so turn ends neither add tries
  nor delay the next one.

**`pending` counts what the session is owed.** A wake is claimed once it is posted, so the server
says nothing waits, while a host that holds the post has shown the session none of it. A session that
decides by polling `pending` would sleep through every reply (#60: 42 of 42 posts held, and dropped
by their host after 300 s). So `pending` adds the messages of every text a tool call would hand over
now, S6 or SA, marked `held` (PEND-002). It and the delivery hook read one list,
`PostedWake.owed`. The listener reads `pending` too, and passes over the held ones: posting those
again is up to the tries, not to the next ring. The cursor is never moved back.

A post let in after its text was set aside is found in the transcript the next time that list is
read, and the text is deleted.

The bound is what makes a host that holds the post harmless. On 2026-12-23 a post waited for an
approval nobody gave. Each try then costs one more held post, and there are at most three. If a
person approves one after its messages came another way, they are shown again (**SD**). The hand-over
and each try say so. A post that fails, a try or not, goes the usual way (S8, or left in S2 when not
even the save worked), ends the chain, and holds the next post back for 5, 15, 45, 135, then 300 s,
so an inbox that refuses everything is not hammered.

The exit-2 path has no listener left to try again: its watcher (`--watch`) sets the text aside
after the window, once, unless a tool call handed it over first. An inbox that takes the bytes and closes them
unread looks different on each platform. On Linux the close resets the connection, the post fails,
and the wake is saved at once. On macOS the client sees a clean end of stream and counts the wake as
posted; the transcript never shows it, so it goes the way of a held one (WAKE-004c, WAKE-004d).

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
| L6 judging | the inbox listener waits until its post plus the grace window and margin, acting on no ring. The transcript showing the wake is a landing: with a tool run since the post it exits, at once, and that turn's Stop arms the next one; with none it goes back to L4 when the time is up. A miss returns it to L4 with a try due after the next gap, or, with no tries left, the text set aside | WAKE-004c, WAKE-004e, WAKE-005 |

Side exits: **Lr** replaced (a newer listener of the same session ends it; another
session's is left alone, WAKE-005); **Lo** orphaned (its inbox no longer answers); **Lc**
its rooms closed; **Ld** killed. A message rung while the listener is in L2 or L3 is
caught by L3. One rung in L4 wakes it at once. One whose ring was missed waits for the
heartbeat. One rung in L6 waits until the post is judged, up to the window and margin, and is
then posted without another ring; `doctor` calls the listener healthy meanwhile. Every exit
writes its reason to `wake.exit`. A text waiting in a gap is set aside on Lo and Lc; on Lr the newer
listener takes it over.

`wake.alive` is written on entering L2, with `ready` false, and again on entering L4, with it true.
The fake host's `settled()` waits for a new listener that is ready, so a case that sends "after the
listener settled" sends in L4.

A listener takes its session for gone (Lo) only when the inbox refuses three times within about half
a second, or its socket file is gone: macOS refuses a connect at once while a live socket's queue is
full.

## The cases that were checked

Ranked: losses first, then duplicates, then cases that held.

| case | path in the model | result | where |
|---|---|---|---|
| a listener dies after its post returned and before its claim | S5, then Ld before S6 | **duplicate**: nothing was claimed, so the next path shows it again | reasoned, not measured: the window is one subprocess call |
| a held post is approved after a try or a tool call carried its text | S7 twice | **duplicate**: the try or the hand-over said the messages may come again | reasoned from the texts `test_wake` reads |
| a listener dies after its claim and before it marks the record | S6, record not `claimed` | held: S8, not handed over by a tool call or counted by `pending`; `doctor` reports it. The window is one file write | reasoned |
| a session that is working when the wake is posted, and the host holds it | S6; tool calls that are not the wake's | held: nothing counts as a landing, and the first tool call 5 s after the post delivers it once (WAKE-004e) | `test_questionable`, measured |
| a turn starts for another reason inside the grace window after a dropped post | S6; a Stop that is not the wake's | held: the text stays for the next listener (WAKE-004d) | `test_questionable`, measured on macOS; on Linux the post fails first, S8 |
| a woken turn that runs no tool, however long | S7 | held: the transcript shows it, no try is made, and the listener stays up | `test_wake`, measured |
| the host names no transcript | S6, no telling | held: a landing by timing parks the text (S8), so nothing is deleted | `test_questionable`, measured |
| no turn follows a posted wake (a host holding it) | S6; L6 → L4 per try, then SA | held: posted 3 times at the gaps, then set aside; `pending` counts it from 5 s after the post until a tool call delivers it; the listener stays up and posts the next message; `doctor` gives the tries and the live pid | `test_wake` `RetryWakeTest`, measured |
| a message rung while a post is judged | S2 during L6 | held: posted once the post is judged, without another ring; `doctor` says healthy | `test_wake`, measured |
| a message rung during a gap | S2 during L4 with a try pending | held: posted at once, carrying the pending text as the next try | `test_wake`, measured |
| the wake's own turn starts during a gap (approved late) | S7 with a try pending | held: no more tries; the listener exits as landed without claiming a new message, and the next tool call delivers that | `test_wake`, measured |
| a person's turn runs a tool during a gap | S6 with a try pending | held: the tool call delivers the held text, no try repeats it, and the listener stays up | `test_wake`, measured |
| a Stop during a gap | Lr with a text pending | held: the next listener makes the tries that are left, on the first one's timing | `test_wake`, measured; the timing in `test_wake_retry` |
| the session ends during a gap | Lo with a text pending | held: SA, for the session's first tool call if it is resumed | `test_wake`, measured |
| a wake on the exit-2 path that no turn follows | S5 by exit 2, then the watcher | held: SA after the window, one post, `listening` empty | `test_wake`, measured |
| the inbox refuses every post | S5 → S8 each time | held: posts back off to one per 300 s, nothing is claimed unsaved | `test_wake_retry`, on a fake clock |
| a try's post fails | S5 → S8 for the old and new text together | held: the chain ends, listening goes on | `test_wake_retry`, on a fake clock |
| a listener dies inside its post | S4, then Ld before S5 completes | held: nothing claimed; the next tool call delivers it once (DELIV-003c) | `test_questionable`, measured |
| a claim lands but answers after the hook's 8 s limit | S5, then S6 at the server while the hook kills its claim | held: shown once and not again (DELIV-003e) | `test_questionable`, measured on the delivery hook; the listener's claim has the same 8 s limit, by reading |
| more than 15 waiting at one tool call | S5 and S6 for 15; the rest S2 | held: the next tool call delivers the rest (DELIV-003d) | `test_questionable`, measured |
| the inbox accepts and closes unread | S6 on macOS; a failed post on Linux | held: SA on macOS, S8 on Linux (WAKE-004c) | `test_questionable`, measured on macOS, and on Linux in CI on 2026-12-23 |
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
- **The transcript shows a wake that arrived, whole, and nothing of one that is held.** Measured on
  2026-12-24 over one machine's transcripts: of 4,904 records of an arrived wake all but 3, each an
  attachment beside a whole one, kept its last line, where the id goes. Held posts had no record.
  If a later host wrote a post down on receiving it, before letting it in, a held wake would read as
  arrived and its text would be deleted. If it stopped writing them, every wake would be posted
  again, and then handed over by a tool call.
- **[U] How soon the line is written.** 5 s is allowed before a tool call takes a wake for not
  arriving. A host slower than that shows the messages twice, and says they may repeat.
- **[U] asyncRewake**: that the host runs the Stop hook in the background, and turns exit 2
  plus stderr into a turn. This affects WAKE-001's fallback and LEGACY-002.
- **[U] A post becomes a turn.** The fake never models the model. A case that wants a
  turn fires PostToolUse and then Stop itself (`FakeHost.turn()`).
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

- An **older listener** still counts a tool call or a turn end as the landing, and deletes the text
  on it, until the next turn end replaces it. Its `wake.posted` has no id: this version cannot look
  for it in the transcript, so it parks that text once. That can show a message twice, never lose
  it.
- An **older delivery hook** hands over no held text. The listener's tries still carry it. One from
  before `wake.held.<id>` hands over `wake.posted` and leaves the ones set aside where they are,
  until a hook of this version runs.
- A text kept by an **older listener** does not say which messages it carries. A tool call still
  hands it over; `pending` cannot count it.
- An **older `doctor` or delivery hook** reading a newer `wake.missed` ignores `tries`,
  `max_tries`, `gave_up`, `next_at`, `listening` and `held`, and reports a single miss.
- A **newer `doctor`** reading an older `wake.missed` (no `tries`) says that listener posted
  the wake once and does not try again.
