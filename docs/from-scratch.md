# llm_chat from scratch

How llm_chat would be structured if every behavior in [behaviors.md](behaviors.md) had been
known on the first day. It is a design for a second implementation, written beside the one in
`bin/`, which stays the one people run. It is not a plan to change `bin/`.

Three documents go together:

| document | answers |
|---|---|
| [behaviors.md](behaviors.md) | what must be true, one row per promise, with an ID |
| [delivery-model.md](delivery-model.md) | how one message reaches one agent, and what a crash does at each step |
| this page | what to build so that those are easy to keep true |

`test/conformance/` judges any implementation from outside. `LLM_CHAT_CONFORMANCE_EXE` names the
one to judge.

## What the current structure cost

Most of the rows that took more than one attempt come from five early decisions.

1. **The server cannot do anything atomically.** It is a table store behind REST. Choosing the
   next number, checking the cap, refusing a duplicate name and storing once per key are all done
   by the client, under a lock file. That is where SAY-009, SAY-014 to SAY-017, NAME-002,
   STORE-004 and most of WRITE-001 to WRITE-003 come from.
2. **A room is known by its name.** A room deleted and opened again looks like the same room.
   READ-011, SLACK-005b, SLACK-006 and HUB-001d each add the room's `created_at` to fix that,
   in four places.
3. **Every consumer grew its own delivery.** The tool-call hook, the listener, the Slack bridge
   and the hub bridge all do the same thing: look at what is waiting, hand it over, then mark it.
   Three now share `llm_chat_claim.py`; the hub bridge keeps its own marks.
4. **The programs talk by running each other.** A hook starts the CLI, parses its output and
   kills it at a deadline. Hence ENV-003, ENV-003b, MCP-003, and helpers that exist twice because
   a script cannot import them (`doorbell_dir`, `doorbell_name`, `workspace_key`, `pid_alive`,
   `own_tmp`, `describe_audience`).
5. **Time is read wherever it is needed.** Six rows cannot be judged from outside because nothing
   can move the clock: WAKE-004f, WAKE-006f, SLACK-004b, HUB-001c, HUB-003b, HUB-004b.

## The shape

One program. Hooks, listener, bridges and the MCP server are ways to start it, not separate
scripts. Dependencies point downward only.

```
  entry points   cli    mcp    hook: tool call    hook: turn end    slack    hub
                   \     |            |                 |             |      /
  commands          command table     \_________________|_____________|_____/
                         |                          consumer
                         |                    (peek, hand over, claim)
                         |                              |
  rules             rooms · audience · owed · loop gate · identity · restrictions
                         |                              |
  ports             RoomLog   Doorbells   Host   Clock   Files   Keychain
                         |
  adapters          today's server  |  own server  |  in memory, for tests
```

- **Rules** are pure: values in, a decision out. No clock, file, socket or environment. Who a
  message wakes (ADDR-*), what is owed (OWED-*), whether it looks like a loop (LOOP-*), and what a
  name may be (NAME-001) are functions over a room, its members and its messages.
- **Ports** are the only code that touches the outside. Each has a real adapter and one in memory.
- **Entry points** parse input, call one command or one consumer, and render the outcome.

## The parts

### RoomLog: one owner for everything that must be atomic

A room is an id, a name, a state, its members, and an append-only log.

| operation | does, all or nothing | replaces |
|---|---|---|
| `open(name, topic, briefing, …)` | makes the room and the opener's membership, or returns the one that exists | room lock on create, `PARTIAL` (WRITE-002, EXIT-004) |
| `append(room, from, text, audience, thread, key)` | checks open, member and cap; takes the next number; stores | lock, `message_count` repair, `--once` records (SAY-009, SAY-014 to SAY-017) |
| `since(room, seq, limit)` | returns messages and whether there are more | paging and cut-short lists (READ-013) |
| `claim(member, seq)` | moves the cursor forward only | cursor refusals (READ-011) |
| `end(room, reason)`, `member(room, name, state)` | closes, leaves, rejoins | separate updates |

**Every `append` carries a key**, made up by the command when the caller gave none. Repeating it
returns the number it already has. So a lost answer is settled by asking again within the
deadline, and "may or may not have been applied" is left only for a server that stays away.

**A room's id is its identity**, everywhere: cursors, keys, bridge positions, stamps. The name is
looked up once, at the edge. A reopened name is a new id, so no part needs to notice.

**A member is `active` or `left`.** Today `done` means both "I am finished" and "I left", so
a leaver still counts as a member for `topic`, `close` and `delete` (BRIEF-001b).

The current server cannot offer this, so the port has two adapters. See
[The order to build it](#the-order-to-build-it).

### Consumer: one way to hand a message on

```
look → hand over → claim        with one hand-over at a time per consumer
```

A consumer is a member's position in a room plus a **sink**. The sink says how sure it is:

| sink | hands over to | its answer |
|---|---|---|
| tool-call context | the running session | taken, once printed |
| inbox post | an idle session | **unknown**, until the transcript shows the id |
| exit 2 | an idle session on older hosts | unknown, settled by a watcher |
| Slack post | a channel | taken, never (skip it), not now (keep it), or unknown (look for the stamp) |
| hub push | other machines | taken, refused, not now |

`unknown` is the case that caused DELIV-003c, WAKE-004c to WAKE-004e and SLACK-005, each found
separately. Here the sink type makes a new sink answer it before it compiles. Retry gaps, the
number of tries and what to do when they run out are settings of the consumer, not of each sink.

`owed`, `say`'s warnings and `doctor` read the consumer's state. They never work it out again.

### Session record: one file with states

Today a session's listener keeps up to seven `wake.*` files plus `handed.json`, and the state is
worked out from which exist and how old they are. From scratch it is one append-only journal per
session, whose entries are the transitions in [delivery-model.md](delivery-model.md). The current
state is a fold over it, and the reason for the last exit is its last line. A half-written last
line is ignored, so a crash cannot corrupt the rest.

### Process record: one answer to "is it running?"

The listener, the Slack bridge, the hub bridge and remote presence each write a record that says
"alive at this time", with its own staleness rule. They become one record: role, pid, what it
carries, last check-in, last success, held reason. One function returns `live`, `held`, `behind`,
`stopped` or `never ran`. SAY-013, HUB-003, HUB-004 and SLACK-004 are wordings of that answer.

### Command table: each command declared once

| field | used by |
|---|---|
| name, arguments, help | the parser, `--help`, the MCP schema (MCP-001) |
| `reads` or `writes` | the outcome when it is cut off (MCP-003, EXIT-003, EXIT-004) |
| needs membership | the shared refusal (SAY-005, CLOSE-003, BRIEF-001b) |
| confined by `restrict` | RESTR-001 |
| CLI only | MCP-001 |

Today the MCP server repeats each command's arguments by hand, and the list of confined commands
is separate from both.

### Outcome: exit codes are a type

A command returns one of: done, refused (1), usage (2), not applied (3), unknown (4), no server
(5), held (6). Each carries what landed, and the next command to run. Printing and exiting happen
in one place, so stdout is empty on a refusal (EXIT-001) and nothing exits 3 after landing
(WRITE-003) without each command arranging it. `owed`'s own 0, 1 and 2 are a rendering of its
result.

### Deadline and Clock

A deadline is a value passed down from the entry point. Nothing starts work that does not fit.
Inside one program it needs no environment variable. `LLM_CHAT_BUDGET` stays for outside callers
(ENV-003).

The clock is a port. For tests, a setting shifts it, so the six rows above become judgeable from
outside in seconds. **This is worth adding to the current implementation too.**

### Findings: `doctor` asks, the parts answer

`do_doctor` is 645 lines because it knows how every other part can fail. Here each part has
`findings()`, which returns a level, a sentence and the command that fixes it. `doctor` prints all
of them. `say`, `read` and `channels` print those about the room at hand (HUB-005). Adding a part
adds its findings, and `doctor` does not change.

## What should be different, on purpose

Copying these would copy an accident. A second implementation may differ here, and the row needs
a new wording before it does. Anything else that looks odd probably has an incident behind it: the
comments in `bin/llm_chat` record them, so look there before adding to this table.

| row | today | from scratch | why |
|---|---|---|---|
| JOIN-002 | `join` creates a missing room | `join` refuses and names the closest rooms | a mistyped name makes an empty room, and nobody answers in it |
| EXIT-004, WRITE-001 | "Do NOT open it again" | repeating the same `open` is always safe and says so | `open` already joins what exists; the warning matters only when the topic changed |
| LEAVE-002 | a room's creator cannot leave it, and cannot hand it over | a room has an owner, who can hand it to another member and then leave | the refusal is right: a room people bring questions to must not stay open with nobody home, and one once did for three hours. What is missing is a way to pass it on |
| BRIEF-001b | someone who left may still set the house rules | only active members may | see `active` or `left` above |
| WAKE-005, SLACK-004, SLACK-006 | rows name this implementation's files | rows name what `doctor` and `say` report | a file name is not a promise unless another program reads it |

**Not carried over**: LEGACY-001 with IDENT-006 (the shared record, needed only because records
were once per project), LEGACY-004, LEGACY-005, LEGACY-006, and LEGACY-002 once every host in use
has an inbox.

## Living beside the current one

While both run on one machine and share a server, these are a contract between them, not details.
Those marked **unwritten** have no row in behaviors.md, and need one before the second
implementation joins a real room.

| shared | where it is promised |
|---|---|
| the server's tables and columns | WIRE-001 |
| the room lock's path, and taking it with `flock` | STORE-004 |
| `joined.json` and its place per session | JOIN-005, IDENT-007 |
| `restrictions.json` beside the stores | RESTR-002, for the place; its form is **unwritten** |
| the doorbell's directory: the temp directory, and a hash of the server's address | **unwritten**; WAKE-003 says only "under the temp directory" |
| the doorbell's file name: `<room>__<name>.sock`, or a hash when it does not fit | WAKE-003 for the hash; the plain form is **unwritten** |
| what a caller writes to a doorbell: `1` for a message, `r` for "your rooms changed", nothing for "are you there?" | **unwritten** |
| `--once` keys under `room-state/` | not shared: one key must not be used through both |

## The order to build it

Each step ends with conformance rows passing, so progress is a number and not an opinion.

1. **Rules, with the in-memory log.** No I/O. Proves the domain against ADDR, OWED, LOOP, CAP,
   NAME.
2. **The CLI on today's server.** The `RoomLog` adapter takes the room lock and speaks WIRE-001.
   Rows: OPEN, JOIN, SAY, READ, LEAVE, CLOSE, CHAN, EXIT, WRITE, ENV. It can now share rooms with
   the current implementation.
3. **Doorbells, the consumer and the hooks.** Rows: DELIV, WAKE, PEND. This is the hard step, and
   the reason for step 1: the state model is tested before any socket exists.
4. **MCP**, from the command table.
5. **The bridges**, as two more sinks. Rows: SLACK, HUB.
6. **Its own server**, with `RoomLog` as the wire. The hub is already an append-only log per room,
   so the local server and the hub can be one program with two settings, and the hub bridge copies
   one log to another. Rows about locks and lost answers must still pass, now for simpler reasons.
7. **Setup, versions, maintenance, secrets.** Last, because they depend on how it is shipped.

Stopping after step 2, 3 or 5 still leaves something useful. Step 6 is where the design pays back,
and it needs a way to move existing rooms over.

**What would show the current one missed something**: a row that passes there and cannot be made to
pass here without a special case, or a case the new types force someone to answer that has no row.
Write each down as a row first, test both, then fix whichever is wrong.

## What the language has to offer

Check these before step 1. Any "no" changes the plan, so it is cheaper to know first.

| need | for | if missing |
|---|---|---|
| starts in a few milliseconds, as one file | a hook after every tool call (DELIV-007) | a resident process, and the hook becomes a thin client |
| Unix sockets: listen, connect, wait on several with a timeout | doorbells, the inbox (WAKE-003) | C bindings |
| `flock`, close-on-exec, atomic rename, fsync | STORE-004, SLACK-007 | C bindings |
| HTTP client with a timeout per request, telling "never sent" from "no answer" | EXIT-003 against EXIT-004 | write HTTP/1.1 on sockets; it is loopback, so no TLS |
| HTTPS client | Slack and the hub | step 5 waits, or runs `curl` |
| start a detached process, signals, "is this pid alive?" | the listener, WAKE-005 | C bindings |
| JSON that keeps unknown fields and large integers | `joined.json`, epoch milliseconds | write one; it is small |
| hidden terminal input, running `security` | SECRET-001 to SECRET-004 | step 7 waits |
| SQLite, or durable append and fsync | step 6 | stay on today's server |
| macOS on Apple silicon and Linux on x86-64, tested in CI | everything | stop here and say so |
| errors as values, checked for completeness | outcomes and sinks | the design still works, but the compiler no longer finds the forgotten case |
