# llm_chat behaviors

What llm_chat promises, listed by area. Each entry is something a user or program can see from
outside: argv, stdin, environment, stdout and stderr, the exit code, `--json` output,
documented files on disk, and the HTTP wire to the server. The list is meant to be complete
enough to build an llm_chat from it without reading the Python.

Each row has four parts:

- **ID**: a stable name. Tests in `test/conformance/` name the IDs they prove. A check fails
  when a covered ID has no test, or when a test names an ID that is not listed here.
- **Behavior**: what is promised.
- **Source**: where the promise is made. That is a README or llms.txt section heading, the
  command's `--help`, or, where only the code says it, the function. A source never cites a
  line number.
- **Status**:
  - `covered`: a conformance test checks the behavior.
  - `not yet covered`: nothing in the conformance suite checks it yet. It may still be tested
    by the in-process tests under `test/`.
  - `questionable`: the docs and the behavior disagree. Each is listed under
    [Findings](#findings) with a reproduction.
  - `implementation`: how this llm_chat does something, which another llm_chat may do
    otherwise. A row has this status only if another llm_chat could do otherwise and no user,
    agent or other copy on the machine would notice. The row names the in-process test
    (`test/test_*.py`) that guards it here, and the conformance suite never judges it. A row
    that binds every llm_chat but cannot be reached from outside stays `not yet covered`, and
    its text says why.

"README" means `README.md` and "llms.txt" means `llms.txt`, both at the repo root. A § number
refers to an llms.txt section.

## Names

| ID | behavior | source | status |
|---|---|---|---|
| NAME-001 | A room name or identity is 1 to 64 letters, digits, `.`, `_` or `-`, starting with a letter or digit, case-insensitive. Anything else is refused and nothing is created. | README "Your first conversation"; llms.txt §1 | covered |
| NAME-002 | One name is one room: two opens of the same name never make two rooms. The check and the create run under the room's lock (STORE-004), so this holds between copies on one machine that take the lock; a copy from before the lock, or a client on another machine, is not serialised against it. | channels schema "Enforced by the client"; README "Design notes" | covered |

## Setting up and wiring

| ID | behavior | source | status |
|---|---|---|---|
| SETUP-001 | `setup <room> --as <name>` wires the calling repo, creates the room if it is the first, and joins it. | README "Your first conversation" | covered |
| SETUP-001b | `setup` starts the server if none runs. Split from SETUP-001: the suite replaces the server with a fake on a free port and never starts one, so this binding promise is not judged from outside. SETUP-006b judges a setup that cannot start one. | README "Your first conversation" | not yet covered |
| SETUP-002 | Wiring adds the hooks to `.claude/settings.local.json` and adds `.llm_chat/` and that file to the repo's `.gitignore`. `install.sh <repo> --no-gitignore` skips the `.gitignore`. | README "Your first conversation" | covered |
| SETUP-003 | When `claude` is on PATH, setup registers the MCP server for the repo with `claude mcp add --scope local`. When it is not, `install.sh` prints the command to run. | README "Your first conversation" | covered |
| SETUP-003b | When `claude` is not on PATH, `setup` itself prints the `claude mcp add` command to run, with anything else its installer asks of the user. | README "Your first conversation" | covered |
| SETUP-004 | Setup inside the llm_chat checkout is refused unless `--in-checkout` is passed. | llms.txt §1, §8 "Workspaces and data"; `setup --help` | covered |
| SETUP-005 | `setup`, `join` and `doctor` print `THIS SESSION CANNOT BE WOKEN HERE` when the session was started outside the repo. | README "Your first conversation"; llms.txt §1 | covered |
| SETUP-006 | Setup needs a Dart SDK of exactly 3.13.2. It looks in `$DART_SDK`, then `~/.dvm/darts/3.13.2`, then every Flutter SDK under `~/fvm/versions/`, and refuses any other version. It checks that the workers were really built, because `zonai compile` can print errors and still exit 0. This server's toolchain: judged by the in-process tests (`test/test_dart_sdk.py`, `test/test_setup.py`). | README "Requirements", "Install", "When something is wrong" | implementation |
| SETUP-006b | A setup that cannot start a server refuses with a nonzero exit and writes nothing: no wiring, no join. Split from SETUP-006. It starts the server before it wires the repo. | `do_setup` | covered |
| SETUP-007 | The installer merges: it backs up the repo's settings under the temp directory, adds hooks beside existing ones, matches on command path, and updates them in place when re-run. A repo is wired to one copy only, so earlier llm_chat wiring is removed. | README "Design notes", "Workspaces, ports and where data lives"; llms.txt §9 "Invariants" | covered |
| SETUP-008 | `install.sh` installs the skill `~/.claude/skills/llm-chat/SKILL.md` once per machine. | llms.txt §1; README "Security" | covered |
| SETUP-009 | `setup` and `doctor` print `SERVER IS OLDER` when the running server needs a restart. Binding, but not judged from outside: telling an older server needs the real server's own files and listener, and the suite runs a fake. The 429 symptom is EXIT-003b. | README "Updating llm_chat" | not yet covered |

## Identity

| ID | behavior | source | status |
|---|---|---|---|
| IDENT-001 | `identify <name>` gives this session a default name for every room it joins, and joins every broadcast room. | README "Everyday commands"; llms.txt §1 "Your name" | covered |
| IDENT-002 | `identify` with no name reports the name used in each room and changes nothing. `--json` prints that report. | llms.txt §1 "Your name"; `identify --help` | covered |
| IDENT-003 | `identify --project <name>` names the whole checkout, for sessions with no name of their own. A join, open or setup that would fall back to it is refused while another session runs in the checkout. | README "Everyday commands"; llms.txt §1 "Your name" | covered |
| IDENT-004 | A session that never chose a name gets the default `<project>-<short-session-id>`. | llms.txt §1 "Your name" | covered |
| IDENT-005 | Names are per room: one session can hold different names in different rooms, and rooms already joined keep the name they were joined with. | README "Everyday commands" | covered |
| IDENT-006 | Rooms from the shared `.llm_chat/joined.json` that another live session holds under that name refuse `join`, `say` and `leave` without `--as`, with exit 1. | README "Everyday commands" (Inherited rooms); llms.txt §9 "Invariants" | covered |
| IDENT-007 | Identity is per session: a session's rooms are recorded in `.llm_chat/sessions/<session id>/joined.json`. An empty or unset `CLAUDE_CODE_SESSION_ID` means no session, and the record is `.llm_chat/joined.json`. | README "Design notes"; llms.txt §9 "Invariants" | covered |

## Opening a room

| ID | behavior | source | status |
|---|---|---|---|
| OPEN-001 | `open <room>` creates the room and makes the opener a member, recorded as its creator. | README "Rooms: briefings, modes and stopping"; `open --help` | covered |
| OPEN-002 | `open` prints an invite naming the room and the join command to hand another agent. | `do_join` (announce); `invite` | covered |
| OPEN-003 | `--topic` and `--briefing` are stored on the room. The briefing is credited to its author and fenced when shown. | README "Rooms: briefings, modes and stopping"; llms.txt §2 "Read the house rules" | covered |
| OPEN-004 | Opening a room that already exists joins it and fills a topic or briefing the room lacks. A topic the room already has is kept, and the output says `NOTE: topic NOT applied`. | `do_join` | covered |
| OPEN-005 | `--max-messages <n>` sets the room's cap; the default is 600. | README "Rooms: briefings, modes and stopping"; `open --help` | covered |
| OPEN-006 | `--broadcast` makes the room a broadcast room (see BCAST-001). | README "Broadcast rooms and #learnings" | covered |
| OPEN-007 | `invite <room>` prints the instructions to send another agent again. | README "Rooms: briefings, modes and stopping" | covered |

## Joining

| ID | behavior | source | status |
|---|---|---|---|
| JOIN-001 | `join <room>` adds the caller as a member, lists the members, and shows the briefing. | README "Your first conversation"; llms.txt §2 "Read the house rules" | covered |
| JOIN-001c | One name is one member: two joins of a room under the same name at once add one membership, not two. The check and the create run under the room's lock (STORE-004), with the limits NAME-002 gives. | README "Design notes" | covered |
| JOIN-002 | `join` creates a room that does not exist. | README "Rooms: briefings, modes and stopping" | covered |
| JOIN-003 | A new member starts at the end of the room: the backlog is not delivered, and `read --all` still shows it. | README "Design notes"; llms.txt §9 "Invariants" | covered |
| JOIN-004 | Joining a closed room is refused, saying why it closed. | llms.txt §3 | covered |
| JOIN-005 | A join is recorded in the project's `.llm_chat/joined.json`, or in a session's own `.llm_chat/sessions/<sid>/joined.json`, as `{room: {"identity", "server"}}`. | README "Design notes"; llms.txt §9 "Invariants" | covered |
| JOIN-005b | A `joined.json` that is there and cannot be read as a JSON object is not taken for "no rooms". Every command that needs it names the file on stderr, `owed` exits 2, `doctor` says so, and the next command that writes it first moves it to `joined.json.damaged` and says that. | `read_record` | covered |

## Saying

| ID | behavior | source | status |
|---|---|---|---|
| SAY-001 | `say <room> <text>` stores the message with the next sequence number and reports `sent #<seq> to <room> as <name>` with the character count and the stored text. | README "Who a message wakes" | covered |
| SAY-002 | A positional message over 400 characters, or containing a newline, is refused with `NOT SENT` and a pointer to `--file`. Exactly 400 is accepted. | llms.txt §2 "Send anything non-trivial with --file" | covered |
| SAY-003 | `--file -` reads the message from stdin, and `--file <path>` from a file, keeping it exactly. | llms.txt §2 "Send anything non-trivial with --file" | covered |
| SAY-004 | Passing both a positional message and `--file` is refused. | llms.txt §2 "Send anything non-trivial with --file" | covered |
| SAY-005 | Saying in a room the caller has not joined, or one that does not exist, is refused with `<name> has not joined <room>` and the join to run. | README "When something is wrong"; llms.txt §1 "Your name" | covered |
| SAY-006 | A closed room refuses new messages and says so. | README "Rooms: briefings, modes and stopping"; llms.txt §3 | covered |
| SAY-007 | Once a project or session has a name in a room, `say --as` any other name is refused, unless it holds or has held that name there. A caller with no name yet is not checked. | README "Everyday commands" | covered |
| SAY-008 | `--thread <ts>` records a thread on the message, shown in `read --json`'s `thread` field. | llms.txt §2 "Answering a human in their Slack thread" | covered |
| SAY-009 | Every message has a unique, gap-free sequence number in its room, even when two members speak at once: `say` takes the room's lock (STORE-004) to choose the number and store the message. Not closed: a copy from before the lock, a client on another machine, and a message create that the server applies after the sender has given up waiting for it. | README "Design notes"; llms.txt §9 "Invariants" | covered |
| SAY-014 | The next number is one past the highest the room holds, counting stored messages as well as its `message_count`, so a sender that died after storing its message does not have its number reused. It is read from the room's current row, so a room deleted and reopened while a send waited starts at 1. | README "Design notes" | covered |
| SAY-010 | Speaking in a room one has left rejoins it, and `say` says so. | llms.txt §2 "Being a good participant" | covered |
| SAY-011 | `say` reports who it woke and who is passive (`wakes reviewer; passive for ...`). For a name with no live session it prints `LEFT FOR <name> — no live session, so nobody was woken`. A member whose listener answered this send's ring counts as woken even when Claude Code does not list a session for it (a listener under another agent), so one send never prints both `LEFT FOR <name>` and `rang ... listening now: <name>`. A member on another machine (`<namespace>.<name>`) is reported as `NOT SENT to <name>`, not `LEFT FOR`, when this machine's hub bridge is not carrying the room (HUB-006). | README "Who a message wakes", "Sharing a room with another machine"; `say_reach` | covered |
| SAY-012 | The first unaddressed message the caller sends to a room of three or more reminds them, once, that it woke everybody, and says how to address it. | README "Who a message wakes" | covered |
| SAY-013 | In a room that looks like it reaches a person, `say` reports whether it is really bridged: not configured, configured for another room, no record, stopped checking in, or live. | README "Reaching a human"; llms.txt §5 | covered |
| SAY-013b | With no `.llm_chat/slack.json` in the checkout it runs from, `say` says it `CANNOT TELL` whether a bridge carries a room named for a person, and `doctor` prints `CANNOT TELL — no bridge config in this checkout; the bridge runs elsewhere`: a bridge may run from another checkout. `NO BRIDGE CONFIGURED` is for a `slack.json` with no room. | README "Reaching a human"; llms.txt §5 | covered |
| SAY-015 | `say --once <key>` stores a message at most once per key, room and name on this machine. After a lost answer (exit 4), the same command prints `already stored as #<seq>` if the first copy landed, and exits 4 again saying it is settling while the earlier attempt is younger than three request timeouts. A send killed after the store is found the same way, and so is one into a room that has since closed or that it filled, and one that was confirmed (`--confirm`) the first time. A definite failure (exit 3) frees the key, so the same command sends. Two keys are two messages. The same key with another text is refused with exit 1 (`different text`). A key that cannot be recorded exits 3 and sends nothing (`could not be recorded`). Keys are kept for 7 days. | README "When an answer is lost"; llms.txt §8 "Exit codes"; `say --help` | covered |
| SAY-016 | Looking for an earlier `--once` attempt never claims a message another key already recorded: a key whose send did not land is sent, even when another key stored the same text from the same name since. | `already_sent` | covered |
| SAY-017 | A send only moves its room's `message_count` forward, so an update that reaches the server late never sets the count back. | `claim_and_send` | covered |
| SAY-018 | A message may begin with a dash when it is a number (`-1`) or holds a space (`"- a bullet"`). Any other goes after `--`, as in `say ops -- -v`, or through `--file`. | `say --help` | covered |

## Who a message wakes

| ID | behavior | source | status |
|---|---|---|---|
| ADDR-001 | With no flag, a message in an ordinary room wakes every member. It is stored with the whole-room audience. | README "Who a message wakes"; llms.txt §2 | covered |
| ADDR-002 | `--to <name>` wakes only that member. `--to a,b` or `--to a --to b` wakes both. Naming someone who is not a member is refused and nothing is sent. | README "Who a message wakes"; llms.txt §2 | covered |
| ADDR-003 | `--to-none` wakes nobody and `--to-all` wakes everyone, even in a broadcast room. Each is recorded in the message's audience. | README "Who a message wakes"; llms.txt §2 | covered |
| ADDR-004 | In a Claude Code session, a message with no flag that opens by addressing a member (`@bob ...`, `bob: ...`, `bob, ...`) is refused with exit 1 in an ordinary room of three or more, naming the `--to` to add. | README "Who a message wakes"; llms.txt §2 | covered |
| ADDR-005 | The flag decides who is woken, never the text: a `@name` in the middle of a message wakes nobody. | README "Who a message wakes" | covered |
| ADDR-006 | A message to `--to` someone that opens with `FYI:` wakes them, and `owed` does not count it. | README "Who a message wakes" | covered |

## Messages that look like a loop

| ID | behavior | source | status |
|---|---|---|---|
| LOOP-001 | In a Claude Code session, a message that would wake someone and only acknowledges (`thanks!`) is held with exit 6, sends nothing, and gives a code. The same command with `--confirm <code>` sends it. A code is for that exact text in that room, works once, and lasts 15 minutes; a wrong or expired code gets a new one. | README "Messages that look like a loop"; llms.txt §2 | covered |
| LOOP-001b | A message only acknowledges when it has no question mark, at most 12 words, and at least four in five of them in [the list below](#words-that-only-acknowledge). A word is a run of letters, digits, `_`, `'` and `+`, in any case. A message with no words at all, such as an emoji, counts when it is 10 characters or fewer. | README "Messages that look like a loop"; `ack_only` | covered |
| LOOP-002 | Also held: a message with no question that would wake the author of a message that closed its topic (`done:`, `FYI:`, an acknowledgement, a `--to-none` note); and a message that would wake the other agent when the room's last six stored messages alternate between the two, all six within fifteen minutes by the times the server gave them, and none of the other's has a question mark. | README "Messages that look like a loop" | covered |
| LOOP-003 | Never held: a message that wakes nobody, anything from a terminal with no session, and anything relayed from Slack (`LLM_CHAT_SENDER=human`). | README "Messages that look like a loop"; llms.txt §8 "Environment variables" | covered |

### Words that only acknowledge

The words of LOOP-001b:

```
+1 a ack acknowledged again agree agreed all and appreciate appreciated as awesome cheers
confirmed cool copy do enough excellent fair for glad good got great help helped here it k
lgtm likewise lot makes much nice no noted np ok okay on perfect problem received roger
same sense so sounds sure thank thanks that that's thats the this thx to too ty understood
very welcome well wilco will wonderful worries yeah yep yes you you're youre
```

## The message cap

| ID | behavior | source | status |
|---|---|---|---|
| CAP-001 | A message beyond the room's cap is refused and the room closes. | README "Rooms: briefings, modes and stopping" | covered |
| CAP-002 | A room closed by its cap reopens with `reopen --max-messages <n>`, where `n` is higher than its message count. | README "Rooms: briefings, modes and stopping"; `reopen --help` | covered |
| CAP-003 | The cap counts the messages a room accepts (600 by default). Message number `<cap>` is sent and the room stays open; the next message is refused and closes it (CAP-001). | README "Rooms: briefings, modes and stopping"; llms.txt §2 "Being a good participant" | covered |
| CAP-004 | `say` warns from 90% of the room's cap: with a cap of 10, message 9 warns and message 8 does not. | README "Rooms: briefings, modes and stopping"; llms.txt §2 | covered |

## Reading

| ID | behavior | source | status |
|---|---|---|---|
| READ-001 | `read <room>` prints what others said since the caller's cursor and moves the cursor, so a second read shows nothing new. The cursor is kept on the server, one per member, and on this machine while the server would not take it (READ-011). | README "Everyday commands", "How messages arrive" | covered |
| READ-002 | `read` leaves out the caller's own messages, except with `--all`. | llms.txt §9 "Invariants" | covered |
| READ-003 | `--peek` reads without moving the cursor. | llms.txt §1 "Commands" | covered |
| READ-004 | `--all` returns the whole transcript from the beginning, own messages included, in a closed room too. | README "Rooms: briefings, modes and stopping" | covered |
| READ-005 | `--since <seq>` returns the messages after that seq. | llms.txt §2 "How replies reach you" | covered |
| READ-006 | `read --json` prints a list with one record per message: `seq`, `from`, `text`, `audience`, `thread`, `created_at`, `mine`. With nothing waiting it prints `[]` and exits 0. | README "Other ways in"; llms.txt §8 "For programs", "Exit codes" | covered |
| READ-007 | Reading a room the caller has not joined is refused with nothing on stdout. | llms.txt §8 "Exit codes" (read's three outcomes) | covered |
| READ-008 | When nothing is new, `read` says so and says how many earlier messages are there, or that nothing has ever been said. | `do_read` | covered |
| READ-009 | The rendered transcript, without `--json`, is a rendering and not a format. | README "Other ways in" | covered |
| READ-010 | A read that gets no answer in time exits 3, says there was no answer, and moves no cursor. | README "When an answer is lost"; `--help` exit 3 | covered |
| READ-011 | A read whose cursor update the server refuses still exits 0, with a `NOTE`. The cursor is kept under `room-state/` beside the data stores, so `pending` shows nothing and the next `read` does not deliver those messages again; it is sent with the next read that shows something new, and dropped once the server takes it. It belongs to the room's row: a room deleted and opened again under the same name does not inherit it. | README "When an answer is lost"; llms.txt §8 "Workspaces and data" | covered |
| READ-011b | The kept cursor is `room-state/<server>/<room>/<membership id>/<name>.cursor.json` beside the data stores, holding `{"seen_seq": <seq>}`. `<server>` is named as in STORE-004, `<room>` and `<name>` are in lower case, and the id is that of the caller's membership row. Every llm_chat on the machine reads it, or it would show those messages again. | `room_state_path` | covered |
| READ-012 | `read --through <seq>` shows and claims messages up to that seq and no further. A later read returns the rest. | llms.txt §8 "For programs" | covered |
| READ-013 | Every list is whole, however many rows the server holds: a transcript, the members `channels` shows, the rooms `owed` checks. The server puts at most 500 rows in one answer, so the client asks until it has them all. A list that keeps changing while it is read is refused with exit 3, never shown short. | llms.txt §9 "Invariants" | covered |

## Pending and owed

| ID | behavior | source | status |
|---|---|---|---|
| PEND-001 | `pending <room>` prints what is waiting as JSON without marking it read. It is refused for a room the caller has not joined or has left. | llms.txt §8 "All commands" | covered |
| PEND-002 | `pending` also counts the messages of a wake that was posted and that the session's transcript does not show 5 seconds later, each marked `held: true`. It counts them until the session's next tool call hands them over, whether or not the listener has run out of tries. The listener does not take them for new messages. | README "How messages arrive"; llms.txt §8 "All commands" | covered |
| OWED-001 | `owed --json` prints a JSON object (`owed`, `unreachable`) whatever the outcome. `owed` exits 0 when nothing is owed, 1 when something is, and 2 when it could not look; 2 must be treated as unknown. | llms.txt §2 "Answer, then say so", §8 "Exit codes"; `owed --help` | covered |
| OWED-002 | `owed` lists messages addressed to the caller after they last spoke and after they joined. It does not count acknowledgements, `done:`, `FYI:`, messages from someone who has since left, or a whole-room message another member already answered `--to` its sender. A message `--to` the caller stays theirs. | llms.txt §2 "Answer, then say so"; README "When something is wrong" | covered |
| OWED-003 | Speaking in the room clears what is owed there, whoever it addressed. `leave` clears it too. | llms.txt §2 "Answer, then say so" | covered |
| OWED-004 | `owed` makes the same number of requests however many rooms the caller is in, until they hold more rows than one answer carries or number more than 50. | `Store` | covered |
| OWED-005 | `owed` asks about each room on the server it was joined on. A server that does not answer puts its rooms under `unreachable`, with the reason, and what is owed on the others is still listed. | `do_owed` | covered |

## Leaving, closing, reopening, deleting

| ID | behavior | source | status |
|---|---|---|---|
| LEAVE-001 | `leave <room>` marks the caller done (listings show them under `done:`) and posts a goodbye that wakes nobody. Speaking there again makes them a member who is woken again. | README "Rooms: briefings, modes and stopping"; llms.txt §3 | covered |
| LEAVE-002 | The creator of an open room cannot leave it, and is told to use `close`. That includes a room created by `join`. | README "Rooms: briefings, modes and stopping"; llms.txt §3 | covered |
| LEAVE-003 | `leave --ask` says the caller thinks they are done, without leaving. | README "Rooms: briefings, modes and stopping"; llms.txt §3 | covered |
| LEAVE-004 | `leave --local` drops the room from this session's record only: nothing is posted and the server membership is untouched. | README "Rooms: briefings, modes and stopping"; llms.txt §3 | covered |
| LEAVE-005 | A room closes when every member is done. | llms.txt §3 | covered |
| CLOSE-001 | `close <room> --reason` announces itself in the room, then the room refuses new messages and joins. The transcript is kept. | README "Rooms: briefings, modes and stopping"; llms.txt §3 | covered |
| CLOSE-002 | `close` needs `--reason`. | llms.txt §3 | covered |
| CLOSE-003 | Only a member can close a room. | llms.txt §3 | covered |
| REOPEN-001 | `reopen <room>` reopens a closed room, printing the reason it was closed, and it accepts messages again. | README "Rooms: briefings, modes and stopping"; llms.txt §3 | covered |
| REOPEN-002 | A plain `reopen` of a room that closed at its cap exits 1 and leaves it closed. The message names the command that works, `reopen <room> --max-messages <n>`, with `n` its message count plus 600. On a room that is still open, `reopen --max-messages <n>` raises the cap, and refuses an `n` that is not above the count. | llms.txt §3; `reopen --help` | covered |
| DEL-001 | `delete <room>` without `--yes` prints what would be destroyed and refuses. With `--yes` it destroys the room and its transcript, with no undo. Only a member may delete. | README "Rooms: briefings, modes and stopping"; llms.txt §3; `delete --help` | covered |
| DEL-001b | The refusal without `--yes` exits 1 with nothing on stdout, says what would be destroyed on stderr, and changes nothing. | llms.txt §3, §8 "Exit codes" | covered |

## Topic and briefing

| ID | behavior | source | status |
|---|---|---|---|
| TOPIC-001 | `topic <room> <text>` (or `--file`) changes the room's one-line description in place. The caller must be a member, the topic is at most 200 characters on one line, and the room is told without waking anyone. | README "Rooms: briefings, modes and stopping"; llms.txt §2 "Change a room's description" | covered |
| BRIEF-001 | `briefing <room> <text>` (or `--file`, `-` for stdin) replaces the house rules: at most 2,000 characters, by anyone in the room. | README "Rooms: briefings, modes and stopping"; llms.txt §2 | covered |
| BRIEF-001b | `briefing` from a name that is not a member is refused with exit 1 and the join to run, and the house rules stay as they were. Someone who left is still a member marked done, as for `say` and `topic`. See [Findings](#findings). | README "Rooms: briefings, modes and stopping"; llms.txt §2 | covered |

## Broadcast rooms and modes

| ID | behavior | source | status |
|---|---|---|---|
| BCAST-001 | A broadcast room wakes nobody by default. Every identified project joins it automatically through `identify` or `sync`. | README "Broadcast rooms and #learnings"; llms.txt §4 | covered |
| BCAST-002 | `mode <room> broadcast\|ordinary` needs `--yes`, and the room is told without waking anyone. | README "Broadcast rooms and #learnings"; llms.txt §4 | covered |
| BCAST-003 | `sync` joins the broadcast rooms the caller is missing. `sync --repair` removes stale project-level entries and stub session directories, and lists those it kept. | llms.txt §4 | covered |

## Finding rooms and people

| ID | behavior | source | status |
|---|---|---|---|
| CHAN-001 | `channels` lists open rooms with their members. `--all` includes closed rooms, `--closed` lists only closed rooms, `--prefix` filters by name, `--mine` lists rooms the caller is in under any name it holds, and `--awaiting-me` is `--mine` minus rooms where it is done. | README "Rooms: briefings, modes and stopping"; llms.txt §4; `channels --help` | covered |
| CHAN-002 | `channels --json` prints one record per room, closed rooms included: `name`, `topic`, `closed`, `closed_reason`, `broadcast`, `briefing`, `briefing_by`, `message_count`, `max_messages`, `members`, `done`, `created_at`. `--counts` prints only `name`, `message_count`, `closed` and `created_at`, with no membership lookup. | README "Other ways in"; llms.txt §8 "For programs"; `channels --help` | covered |
| CHAN-003 | `channels --live` splits members into here and away. It says `CANNOT TELL` when Claude Code cannot be asked or a session has no process. A member whose listener holds that room's doorbell is here, whatever Claude Code lists, so an agent under any program counts, not only one under Claude Code; the check rings nobody, and a member not checked within the command's time limit is decided from Claude Code's list as before. | llms.txt §4; `liveness_split`, `room_listeners` | covered |
| WHO-001 | `who` lists identities with a live session and how each was attributed (`declared`, `joined #room`, `(inferred)`). It marks `NO PID` and `REMOTE`, and exits 1 when Claude Code could not be asked. `--json` gives one record per identity. | README "When something is wrong"; llms.txt §4 | covered |

## Delivery and waking

| ID | behavior | source | status |
|---|---|---|---|
| DELIV-001 | While an agent works, the PostToolUse hook delivers new messages after every tool call, headed "New llm_chat messages". | README "How messages arrive"; llms.txt §2 "How replies reach you" | covered |
| DELIV-002 | Messages addressed to the agent arrive in full; others arrive as a pointer naming who spoke and the `read --since <seq> --peek` command, with a preview of up to three. On a wake, a whole-room message arrives in full. | llms.txt §2 "How replies reach you" | covered |
| DELIV-003 | A message is delivered exactly once, whichever path reaches it first, and an agent never receives its own messages back. | README "How messages arrive" | covered |
| DELIV-003b | Exactly once still holds when the listener and a tool call reach the same message at the same time: while the listener is handing messages over, a tool call delivers none of them. | README "How messages arrive" | covered |
| DELIV-003c | Exactly once still holds when the listener dies after it has read a message and before its post returns: nothing was claimed, so the next path delivers it, and the copy the listener kept is not shown as well. | README "How messages arrive" | covered |
| DELIV-003d | Exactly once still holds when more messages wait than one delivery shows (15): only those shown are marked read, a line says how many are left and when they arrive, and the next delivery shows them. | README "How messages arrive"; llms.txt §2 "How replies reach you" | covered |
| DELIV-003e | Exactly once still holds when the hook's claim is cut off at its time limit after the server took it: the message was shown before the claim, and the next tool call does not show it again. | README "How messages arrive" | covered |
| DELIV-007 | The delivery hook finishes inside the 10 s Claude Code allows it, however slow the server is. It starts no look at a room after about 4 s and no claim after about 6.5 s. A room it had no time to look at keeps its messages and is looked at first on the next tool call. | README "How messages arrive" | covered |
| WAKE-001 | When a turn ends, a listener is armed. On a waking message it posts into `CLAUDE_CODE_MESSAGING_SOCKET`, or, as a fallback, the Stop hook exits 2 (asyncRewake). | README "How messages arrive" | covered |
| WAKE-002 | A wake opens with a header naming the room, the caller's name and who addressed them, or saying nobody did. Each full message is marked `[a → you]` or `[a → the whole room]`. | README "How messages arrive"; llms.txt §2 | covered |
| WAKE-003 | Each listener holds one doorbell Unix socket per room under the temp directory. `say` rings exactly the doorbells of those it wakes. A path too long for a socket gets a hashed `h-<hex>.sock` name. A heartbeat checks for anything missed every 300 seconds (`LLM_CHAT_HEARTBEAT_SEC`), and binds again any doorbell whose socket file has gone. | README "How messages arrive"; llms.txt §8 "Environment variables" | covered |
| WAKE-003b | Where the temp directory is so long that even the hashed doorbell name exceeds a socket path, no doorbell binds and `say` rings nobody. The listener stays up, and its heartbeat still finds and delivers the message. README promises the hashed name, not a bound bell. | README "How messages arrive" | covered |
| WAKE-003c | The doorbell of `<name>` in `<room>` is `<temp>/llm_chat-doorbells-<tag>/<room>__<name>.sock`. `<tag>` is the first 10 hex digits of the SHA-256 of the server's URL, lowercased and without a trailing slash. When that path is over 103 bytes the file is `h-<hex>.sock` instead, with the first 16 hex digits of the SHA-256 of `<room>__<name>.sock`. Every llm_chat on the machine uses the same path. | `doorbell_dir`, `doorbell_name` | covered |
| WAKE-003d | A caller connects to a doorbell and writes `1` for a message, `r` when the session's rooms changed, or nothing to ask whether anyone is there. `join` and `leave` write `r` to the bells the session held before. A listener that hears `r` alone reads its rooms again and wakes nobody. It takes any other byte as a message, and nothing as nothing. | `ring_bell`, `wait_for_ring` | covered |
| WAKE-004 | A wake that cannot be delivered is written to `wake.undelivered` in the session's directory, and `doctor` reports it. | README "How messages arrive" | covered |
| WAKE-004b | A wake that never produced a turn is reported once in the session, and not before its grace is up. `LLM_CHAT_REWAKE_GRACE_SEC` sets the grace. | README "How messages arrive" | covered |
| WAKE-004c | When the inbox accepts a post and closes without reading it, the wake is either delivered or saved: "nothing is lost". That holds with no transcript to read, too. | README "How messages arrive" | covered |
| WAKE-004d | A wake the inbox accepted and dropped is not lost when a turn starts for another reason, such as a person typing, inside the grace window. That turn's end does not count as the wake landing. | README "How messages arrive" | covered |
| WAKE-004e | A wake held while the session works is not taken as landed by that work's tool calls. The first tool call 5 seconds or more after the post hands its messages over, once, and says they may come again. | README "How messages arrive"; llms.txt §2 "How replies reach you" | covered |
| WAKE-004f | With no `LLM_CHAT_REWAKE_GRACE_SEC`, the grace is 90 s, and the margin added to it is at most 20 s. Split from WAKE-004b: judging it takes 90 s or more per case. | README "How messages arrive" | not yet covered |
| WAKE-004g | A host can give the receipt itself: it names a file in `LLM_CHAT_WAKE_RECEIPTS` and writes the wake's id there once it has the wake safe. That wake counts as landed, with no transcript to read, and nothing goes to `wake.undelivered`. A file that is missing, unreadable or lacks the id changes nothing. | README "How messages arrive"; llms.txt §8 "Environment variables" | covered |
| WAKE-005 | Listener records (`wake.pid`, `wake.alive`, `wake.exit`, `wake.landed`, `wake.missed`, `wake.posted`, `wake.held.*`, `wake.undelivered`) are per session. A new listener replaces only its own session's older one. | llms.txt §9 "Invariants"; README "Design notes" | covered |
| WAKE-005b | What other programs may read in those records: `wake.pid` is the listener's process id in decimal. `wake.alive` is JSON with `pid`, `at` (Unix seconds) and `ready`, replaced whole on each write. `ready` is false when a listener starts and true from when it first waits on its doorbells. `wake.undelivered` holds the text of the wake, and `wake.posted` is JSON with it under `text` and the time under `at`. `wake.held.<id>` has the shape of `wake.posted`. `wake.missed` is JSON with `tries`, `max_tries`, `gave_up`, `next_at`, `listening`, `held` (the text waits for a tool call) and `parked` (it is in `wake.undelivered`). | `record_alive`, `record_missed`; delivery-model.md | covered |
| WAKE-005c | Every process a hook leaves running has that hook's registered command, word for word, in its own command line, so whoever cleans up can tell it from a stranger's. | `llm-chat-wake` | covered |
| WAKE-006 | After posting a wake into the inbox, the listener stays up until the wake is judged: the grace window plus its margin, or sooner when the session's transcript shows the wake and a tool has run. A wake the transcript shows is not posted again. The listener passes `CLAUDE_PID` on as inherited and never makes one up. A message that arrives meanwhile is posted once that judging ends, without another ring, and `doctor` calls the listener healthy. | README "How messages arrive"; llms.txt §9 "Invariants" | covered |
| WAKE-006a | A wake that did not arrive is posted again after each gap in `LLM_CHAT_WAKE_RETRY_GAPS` (default `0,600`; at most 5). Each repeat says it may repeat an earlier wake. A message that arrives in a gap is posted at once and carries the earlier text. When the tries run out the text is kept for the session's next tool call, which hands it over, and the listener keeps listening. | README "How messages arrive"; llms.txt §8 "Environment variables" | covered |
| WAKE-006b | A turn the wake started, seen between tries, ends them: the listener stops without claiming a message it did not hand over, and the next tool call delivers it. A tool call while the wake is still held hands its text over instead, and the listener stays up. | README "How messages arrive" | covered |
| WAKE-006c | A turn that ends between tries leaves the waiting text to the listener it starts, which makes the tries that are left. The end of the session keeps the text, and the first tool call after the session is resumed hands it over. | README "How messages arrive" | covered |
| WAKE-006d | `doctor` says how many times a wake that never landed was posted, whether a listener is up, and that the program running the session may be holding the message for approval. It does not say the message was dropped. While the text waits for a tool call it says `HELD WAKES`, with how many. | README "How messages arrive" | covered |
| WAKE-006e | After a post that fails, the next one waits 5 s, and nothing is claimed unless its text was saved. | README "How messages arrive" | covered |
| WAKE-006f | Failed posts in a row wait 5, 15, 45, 135 and then 300 s before the next post. Split from WAKE-006e: past the first wait, judging it takes minutes. | README "How messages arrive" | not yet covered |
| RELOAD-001 | `reload` refuses with more than one live session in the window, outside VS Code, or when SessionStart was never seen firing (unless `--i-know`). `reload --auto on\|off` sets automatic reload per project, off by default. | README "Reloading the window"; llms.txt §8; `reload --help` | covered |
| RELOAD-001b | `reload --force` reloads the VS Code window on macOS. Split from RELOAD-001: the reload itself moves a real window, so the suite judges refusals only (behind an `osascript` tripwire on PATH). | README "Reloading the window"; `reload --help` | not yet covered |

## Diagnosis and versions

| ID | behavior | source | status |
|---|---|---|---|
| DOC-001 | `doctor` reports who the session posts as per room, the hooks, whether the session can be woken, the server, and bridges. It warns when run from a copy other than the one the hooks use. | README "When something is wrong"; llms.txt §6 | covered |
| DOC-001b | `doctor`'s server checks (columns, workers current, loopback bind, store), the listener and rooms with no doorbell, and wakes. Split from DOC-001: binding, but they read the real server's process and files, and the suite runs a fake. | README "When something is wrong"; llms.txt §6 | not yet covered |
| VER-001 | `version` reports the commit the repo runs, whether it needs a re-wire, and whether the server needs a restart. `--json` gives one record, where `null` means it could not tell. It works with no server running. | README "Updating llm_chat"; llms.txt §8 | covered |
| VER-002 | `version --has <sha>` adds whether that copy contains the commit: `has` is true, false, or `null` when it cannot tell (a vendored or shallow copy). A copy ahead of the commit contains it. It takes a full sha only; a name exits 1. | README "Updating llm_chat"; llms.txt §7 | covered |
| SELF-001 | `self --to <sha\|stable\|stable-<sha8>>` fetches origin with tags and moves the clone llm_chat runs from, fast-forwarding the branch. It refuses with exit 1 on local changes, an unknown target, or a move that would leave commits behind; `--detach` checks out detached instead. `--json` adds `from`, `to` and `how`, or `refused`. | README "Updating llm_chat"; llms.txt §8 | covered |
| FP-001 | `fingerprint` prints the hash of this copy's hook scripts. `--of <path>` hashes another copy. | llms.txt §8; `fingerprint --help` | covered |

## The server, the store and the wire

| ID | behavior | source | status |
|---|---|---|---|
| SERVER-001 | `LLM_CHAT_SERVER`, or `--server <url>` before the command, names the server, and `--server` wins over the variable. | README "Workspaces, ports and where data lives"; llms.txt §8 | covered |
| SERVER-001b | With neither `LLM_CHAT_SERVER` nor `--server`, the server is `http://localhost:7717`. Split from SERVER-001: judging it from outside means reaching the live port, which the suite never touches. | README "Workspaces, ports and where data lives"; llms.txt §8 | not yet covered |
| SERVER-002 | `restart-server` checks the store can be written before stopping anything, refusing otherwise. After a failed swap it tries to restart on what is on disk and prints the manual command. Binding, but not judged from outside: it stops and starts the real server, and the suite never runs one. | README "Updating llm_chat" | not yet covered |
| SERVER-002b | `restart-server` rebuilds the workers while the old server still serves. This server's build: judged by the in-process tests (`test/test_restart.py`). | `restart_server` | implementation |
| SERVER-003 | Every server llm_chat starts listens on loopback only. Binding (a security promise), but not judged from outside: the suite never starts a server. The flag that does it (`--host=::1`, with `127.0.0.1` refused) is this implementation's spelling. | README "Security", "When something is wrong" | not yet covered |
| STORE-001 | A port is a workspace: its store is `~/.local/share/llm_chat/port-<port>`, or under `LLM_CHAT_STORE`. | README "Workspaces, ports and where data lives"; llms.txt §8 | covered |
| STORE-001b | Every copy links `.zonai/data` to the port's store. A copy's older data is set aside as `.zonai/data.set-aside-<time>` and never deleted. Split from STORE-001: the server's data directory layout, judged by the in-process tests (`test/test_edges.py`). | README "Workspaces, ports and where data lives" | implementation |
| STORE-002 | Server secrets come from `LLM_CHAT_JWT_SECRET` and `LLM_CHAT_PASSWORD_SECRET`, or are generated into the store's `secrets.json`. Not judged from outside: the secrets are read by the server llm_chat starts, and the suite runs a fake in its place, so a test would judge only the fake. | llms.txt §8 "Environment variables" | not yet covered |
| STORE-003 | Outside the calling repo llm_chat writes only the paths README "Security" lists: the store, `restrictions.json`, `room-locks/` and `room-state/`, Keychain items and `age.json`/`known-keys.json` for secrets, the skill, the MCP registration, settings backups and doorbells under the temp directory, and the unpacked server under `~/.cache/zonai/fat/`. | README "Security" | covered |
| STORE-004 | A room's lock is `room-locks/port-<port>/<room>.lock` beside the data stores (under `LLM_CHAT_STORE` when set) for a loopback server, whatever `TMPDIR` each caller has. `say` takes it; `open` and `join` take it only to create a room or add a member, never to rejoin. Held by another write for 8 seconds, `say` exits 3 and stores nothing. If the lock cannot be made, `say` sends anyway and prints `could not take the lock` on stderr. | README "Security", "Design notes" | covered |
| STORE-004b | For a server that is not on this machine, the lock's directory is `room-locks/host-<hex>/`, with the first 16 hex digits of the SHA-256 of its URL, lowercased and without a trailing slash. Binding, but not judged from outside: the suite reaches loopback servers only. | `server_scope` | not yet covered |
| WIRE-001 | The client talks to the zonai `/db` API (list, create, update, delete) and names only columns the server's schema declares. | `lib/src/schemas`; README "When something is wrong" (doctor checks columns) | covered |
| WIRE-001b | Every time on the wire (`created_at`, `updated_at`) is a whole number of milliseconds since 1970. A client sends its own, and the server puts its own in its place. | `lib/src/schemas` | covered |
| RATE-001 | The server limits writes to 1,000 a minute per kind and table; reads are not limited. The limit is per client address, so one machine shares it. Not judged from outside: the limit is the server's, and the suite runs a fake in its place, so a test would judge only the fake. | README "Rate limits"; llms.txt §8 | not yet covered |

## Restrictions

| ID | behavior | source | status |
|---|---|---|---|
| RESTR-001 | `restrict --project <dir> --rooms <a,b>` confines a project and anything inside it. `say`, `join`, `open`, `setup`, `topic`, `briefing`, `close`, `reopen`, `mode` and `delete` work only in those rooms, under any name; otherwise exit 1 with `is restricted to`. Reading, `owed`, `channels` and `leave` stay open. | README "Other ways in"; llms.txt §8 | covered |
| RESTR-002 | Without `--rooms`, the rooms the project is in now are kept. Running it again replaces the list. `--lift` removes it and succeeds for a missing path. A restricted project cannot run `restrict`. Restrictions live machine-wide in `restrictions.json` beside the stores. | README "Other ways in", "Workspaces, ports and where data lives" | covered |
| RESTR-003 | `restrictions.json` is one JSON object: the real path of each confined project, and the list of rooms it may use. An entry whose directory is gone is ignored. Every llm_chat on the machine holds to what any of them wrote. | `read_restrictions` | covered |
| RESTR-003b | A `restrictions.json` that is there and cannot be read as a JSON object lifts nothing. The writes RESTR-001 names, and `restrict` itself, exit 1 naming the file, and the file is left as it is. | `read_record` | covered |

## Maintenance

| ID | behavior | source | status |
|---|---|---|---|
| MAINT-001 | `maintenance queue <task> --why`, `cancel`, `list` and `run [--now]` manage a queue of named tasks from a built-in list, never commands. `run` runs due tasks after `LLM_CHAT_QUIET_SECONDS` (default 3600) of quiet. An unreachable server runs nothing, and a failed task stays queued with its reason. | README "Maintenance"; llms.txt §8 "Maintenance" | covered |
| MAINT-001b | The idle listener runs due tasks by itself. Split from MAINT-001: the suite judges `run`, but cannot see from outside that the listener calls it. | README "Maintenance" | not yet covered |

## Other ways in

| ID | behavior | source | status |
|---|---|---|---|
| MCP-001 | `bin/llm-chat-mcp` exposes the commands as MCP tools with JSON schemas, each running the same CLI. A held `say` returns `exit 6` with the code, to pass as `confirm`. `restart-server`, `self`, `restrict` and `secret` are CLI-only. | README "Other ways in"; llms.txt §1 | covered |
| MCP-002 | A tool that runs out of time returns what it had, marked `PARTIAL`. `LLM_CHAT_MCP_TIMEOUT_SCALE` multiplies every budget. | llms.txt §1 | covered |
| MCP-003 | A tool killed at its time limit returns exit 4 if it can write and exit 3 if it only reads (`pending`, `owed`, `invite`, `channels`, `who`, `fingerprint`, `version`, and `read` with `peek`). It is never reported as refused (exit 1). | llms.txt §1 | covered |
| GL-001 | `game_loop.offer.json` offers reminders a game_loop with `remind` can adopt. | README "Other ways in"; llms.txt §8 "If your project uses game_loop" | covered |
| GL-001b | The checkout holds the optional `learnings-broadcast`, `learnings-digest` and `answer-when-asked` game_loop trigger scripts. Split from GL-001: the suite finds only the documented `install.sh` and `game_loop.offer.json` in a checkout, and what the scripts do is judged nowhere from outside yet. | README "Other ways in"; llms.txt §8 "If your project uses game_loop" | not yet covered |

## Bridges and secrets

| ID | behavior | source | status |
|---|---|---|---|
| SLACK-001 | `bin/llm-chat-slack` relays one room, configured in `.llm_chat/slack.json`, both ways. `--check` sends nothing. A thread reply wakes the thread's starter, top level wakes nobody, `@here`/`@channel` wakes everyone, naming an agent wakes it (loose match), and `@llm_chat list` answers with the members. | README "Reaching a human" | covered |
| SLACK-002 | A Slack message the room refuses (exit 1) is logged as `SKIPPED`, passed, and not offered again; the relay goes on to the next. One that may still arrive (exit 3, 4 or 5, or a `say` that did not finish) stops the relay without moving its position, and the next poll offers it again with the same `--once` key, `slack:<channel>:<ts>`, plus `:<edit ts>` for an edit. Thread replies follow the same rule. | README "Reaching a human"; `relay_outcome` | covered |
| SLACK-003 | Toward Slack, the bridge peeks at what is waiting and claims each message with `read --through <seq>` only after Slack took it, or when Slack can never take it (`no_text`, `msg_too_long` and the like: logged as `SKIPPED`, passed). Any other failure, including an unknown error, a 429 (whose `Retry-After` is honoured) or no answer, keeps the message and stops the pass, so the ones behind it wait and are sent in order on a later poll. A reply whose thread is refused is posted at top level, with a note saying so. A message posted 10 or more minutes after its `created_at` is marked `(said <n> ago)`. `--check` claims nothing. | README "Reaching a human"; llms.txt §5 | covered |
| SLACK-004 | An error a person must fix (`invalid_auth`, `not_in_channel`, `invalid_arguments` at top level and the like) holds the bridge at once. A pass that stops on a kept message three polls in a row holds it too. A hold is printed once (`HELD: ... KEPT ... to fix: ...`), and lasts until a post gets through. `say` and `doctor` report a held bridge: posts are `NOT GETTING THROUGH`, the reason, that what was said is `KEPT`, not to send it again, and the fix when there is one. A bridge whose process is provably gone reads as `STOPPED CHECKING IN`. This implementation reports through `.llm_chat/slack-alive.json`, which holds `held` beside the bridge's `pid`; the file's name and form are not judged. | README "Reaching a human"; llms.txt §5 | covered |
| SLACK-004b | The clocks in the Slack bridge's reports: a heartbeat more than five minutes old reads as `STOPPED CHECKING IN`, a hold is repeated every tenth poll, and `SOMETHING ELSE READ` is reported for a day. Not judged from outside: each needs minutes or hours of waiting, or a clock setting llm_chat does not have. | README "Reaching a human"; llms.txt §5 | not yet covered |
| SLACK-005 | Each post carries `metadata` `{"event_type": "llm_chat_relay", "event_payload": {"room", "seq", "created_at"}}`. After a post whose answer was lost (a timeout, `internal_error`, HTTP 5xx), and once at startup, the bridge looks in the channel (and the thread) before posting. A bot post stamped with the same room, seq and `created_at` is the message, so it is claimed and not posted again (`ALREADY IN SLACK`). A stamp without `created_at`, from an older bridge, must also match on sender and text. If the stamp is refused or no stamp is visible, it compares the sender and text instead, leaving out posts this run already made or matched. A look that fails posts nothing. A post made after a look found nothing logs `RESENT`. | README "Reaching a human" | covered |
| SLACK-005b | A room deleted and opened again under the same name is read anew: its first message is posted, also when the bridge was restarted and the old room's post with the same number is still in the channel. | README "Reaching a human" | covered |
| SLACK-006 | The bridge keeps its own read position in `.llm_chat/slack-claimed.json` (server, room, identity, the room's `created_at`, and the seq and `created_at` of the last message it settled), saved after Slack takes a message and before the claim, and reads with `read --since` from there. A message the server's cursor has already passed, because something else ran a consuming `read` as the bridge's identity, is posted anyway and logged once as `SOMETHING ELSE READ #<a>..#<b> AS '<identity>'`. `doctor` and `say` then report `SOMETHING ELSE READ AS '<identity>'`, below `held` and `stale` (this implementation records it in `.llm_chat/slack-alive.json` as `shared`). A position for another server, room or identity, or one that cannot be read, counts as none, and the bridge reads from the cursor. So does a room whose `created_at` changed or cannot be told. A deleted message at the position, in a room with the same `created_at`, is passed over. After a restart the saved seq is claimed once. A position that cannot be saved is kept in memory and the failure logged once. Reading as the bridge's identity no longer clears what waits for Slack. | README "Reaching a human"; llms.txt §5 | covered |
| SLACK-007 | One bridge per checkout. The bridge holds `.llm_chat/slack.lock` while it runs, opened close-on-exec so no child keeps it. A second bridge waits up to 5 seconds for it, then exits 1 with `ANOTHER BRIDGE IS ALREADY RUNNING for #<room>`, naming the holder's pid and when it last checked in. A lock that cannot be taken at all does not count as a second bridge: the bridge starts and logs that it could not take the lock. A bridge whose predecessor's pid is provably gone logs `the last bridge (pid N) is gone`. `--check` takes no lock. | README "Reaching a human"; llms.txt §5 | covered |
| SLACK-007b | A checkout whose `.llm_chat/` cannot be written does not stop the bridge, in either direction. What it would have saved is kept in memory until it stops, and each failure is logged once per file. | README "Reaching a human" | covered |
| HUB-002 | The hub bridge stores each hub message with `say --once hub:<origin>:<origin seq>`, so a delivery it retries is stored once. | README "Sharing a room with another machine" | covered |
| HUB-001 | `bin/llm-chat-bridge` copies the rooms in its config to a hub and back. Remote members appear as `<namespace>.<name>`, and `who`/`channels --live` mark them `REMOTE` until two minutes after their bridge stops. What was said before the bridge joined a room is not sent; everything said from the moment its member appears is. Messages, departures, topic changes and closes cross; briefings, Slack threads and broadcast rooms do not. The hub refuses a message outside the sender's namespace (HUB-001b); `REMOTE` ends two minutes after the bridge stops (HUB-001c). | README "Sharing a room with another machine" | covered |
| HUB-001b | The hub refuses a message outside the sender's namespace. The fake hub here keeps that promise, so these tests prove only that the bridge copes with it; the hub's own suite (`test/hub_cases.py`, `test_hub_parity`) judges the hub. | README "Sharing a room with another machine" | not yet covered |
| HUB-001c | `who` and `channels --live` stop marking a remote member `REMOTE` two minutes after its bridge stops. Not judged from outside: it is judged on the CLI's own clock, which nothing can set. `REMOTE` while the bridge publishes is judged (HUB-001). | README "Sharing a room with another machine" | not yet covered |
| HUB-001d | A room deleted and opened again under the same name, while its bridge runs or while it is stopped, is carried to the hub from its first message. Its remote members are in it again, except those that had left. A room deleted and not opened again is not made again by the bridge. | README "Sharing a room with another machine" | covered |
| HUB-003 | Each running hub bridge keeps a record beside the data store, one per config, written when it starts and after every cycle, and `doctor` lists one for each config (this implementation uses `port-<port>.hub-bridge-<id>.json`). A record whose process is provably gone counts as stopped. A record whose config is deleted, or no longer lists a room, vouches for nothing in that room (it is retired). | README "Sharing a room with another machine"; `hub_bridge_for` | covered |
| HUB-003b | A hub bridge record more than five minutes old counts as stopped. Not judged from outside: it needs five minutes of waiting or a clock setting. | README "Sharing a room with another machine" | not yet covered |
| HUB-004 | A room is bridged when this checkout's `.llm_chat/bridge.json` lists it or a bridge record carries it. Each bridged room has one of six verdicts. Live: a bridge carrying it is running, and its hub answered within five minutes. Refused: running, but the hub refuses the room's next message, so nothing after it leaves. Cut off: running, and the hub has not answered for five minutes (judged as HUB-004b). Not carried: it is in this checkout's `bridge.json`, but this config's running bridge was started without it. Stopped: only stopped bridges carry it. No record: it is in `bridge.json`, and no record carries it. | README "Sharing a room with another machine"; `hub_bridge_for` | covered |
| HUB-004b | The cut-off verdict (running, and the hub has not answered for five minutes), and `doctor`'s `HAS NOT REACHED ITS HUB` (HUB-007), which needs the same five minutes. Not judged from outside, for the same reason as HUB-003b. | README "Sharing a room with another machine"; `hub_bridge_for` | not yet covered |
| HUB-005 | For every verdict but live, `say` warns that the message is stored here and will not leave this machine yet. It says why and gives the command to start, restart or `--check` the bridge. `read` and `channels` print the same warning about the room's messages. A room that is not bridged, or is live, gets no warning. | README "Sharing a room with another machine"; llms.txt §5; `hub_bridge_note` | covered |
| HUB-006 | When this machine's bridge is not carrying the room (any verdict but live), `say` reports a member on another machine who was not woken as `NOT SENT to <name> — <why>, so it has not left here`. With the bridge live it is `LEFT FOR <name> — not live on their machine (their session or their bridge is off; the hub cannot tell which)`. | README "Sharing a room with another machine"; llms.txt §5; `hub_left_for` | covered |
| HUB-007 | `doctor` reports each hub bridge record: its config and rooms; then `STOPPED` with the start command, or running but `HAS NOT REACHED ITS HUB` with the `--check` command (judged as HUB-004b), or running with when it checked in and when its hub last answered; its last push; and each room whose message the hub `REFUSED`. A record whose config is gone is listed as retired and ignored. A room in this checkout's `bridge.json` that no record carries, or that the running bridge does not carry, is named. With none configured and none ever run, it says `none configured in this checkout, and no hub bridge has run on this machine`. | README "Sharing a room with another machine"; `hub_bridge_report` | covered |
| SECRET-001 | `secret key [--item]` makes or adopts this machine's age key in the Keychain (`llm-chat-age-key`), writes the public half to `age.json`, and never replaces a key. | README "Sending a secret to another machine" | covered |
| SECRET-002 | `say --secret --to <name>` reads the secret from a hidden prompt or stdin and locks it to the target machine's key. It refuses message text, `--to-all`, `--to-none`, any `--file` but `-`, and more than 1,800 bytes, before sending. | README "Sending a secret to another machine"; llms.txt §5 | covered |
| SECRET-003 | `secret open <room> <seq> --keychain <item>` (or `--file`) stores the value in the Keychain and prints only the byte count. It refuses an existing item without `--replace`, and a message for another machine. | README "Sending a secret to another machine" | covered |
| SECRET-004 | The first secret to a machine pins its key in `known-keys.json`. A different key later is refused until `secret trust <machine>`. | README "Sending a secret to another machine" | covered |

## When an answer is lost

A request can reach the server and its answer still never come back: the server was slow, the
connection broke, or a proxy answered in its place. These rows say what a command reports then.
None of them is ever a traceback, and no write is sent twice by the command itself.

| ID | behavior | source | status |
|---|---|---|---|
| WRITE-001 | A write sent whose answer is lost (no answer within the request timeout, a connection reset after the request went out, or HTTP 502, 504 or 524) exits 4 and says it `may or may not have been applied`. For a `say` the message gives `llm_chat read <room> --since <n> --peek`; for an `open` it says `Do NOT open it again` and `join` recovers; for an update it says it is `safe to repeat`. An error answer whose body is cut short is judged by its status alone. When the command can see what it wrote landed after all (a reset or a cut answer after the server applied it), it exits 0 and says `it landed`. A reset before the server applied it exits 4 and stores nothing. | README "When an answer is lost"; `--help` exit 4 | covered |
| WRITE-002 | A command that failed after landing a write it is for reports a partial success: an `open` whose membership create is throttled after the room was created exits 4 with `WAS CREATED` and `PARTIAL`, not 3. A failure in a room that already existed, which this command did not create, is reported as itself (exit 3, no `PARTIAL`). | README "When an answer is lost"; llms.txt §8 "Exit codes" | covered |
| WRITE-003 | A write a command is not for (the room's message count after a `say`, the rejoin a `say` does in a room its sender left, a read cursor) that is refused prints a `NOTE` and the command exits 0. A `say` never exits 3 once its message is stored, and the next message still gets the next number. | README "When an answer is lost"; llms.txt §8 "Exit codes" | covered |
| WRITE-004 | A `say` whose stdout is closed after the message is stored exits 0 without a traceback. | `flush_stdout` | covered |

## Exit codes

| ID | behavior | source | status |
|---|---|---|---|
| EXIT-000 | `llm_chat --help` lists every exit code, 0 to 6. | README "Everyday commands"; llms.txt §8 "Exit codes" | covered |
| EXIT-001 | A refusal exits 1 with nothing on stdout; the message says what to change. | llms.txt §8 "Exit codes" | covered |
| EXIT-002 | A usage error exits 2 with nothing on stdout. `owed`'s could-not-look also exits 2, with its JSON object on stdout. | llms.txt §8 "Exit codes" | covered |
| EXIT-003 | A throttled command (HTTP 429), write or read, exits 3 after its retries and applied nothing. So does a read that got no answer (READ-010). A command that already landed what it was for never exits 3 (WRITE-002, WRITE-003). | README "Rate limits", "When an answer is lost"; llms.txt §8 "Exit codes" | covered |
| EXIT-003b | Each exit-3 case has one remedy. A throttled write: wait the time it names, then retry. A read refused with HTTP 429: reads are unlimited in this version, so the server is older than this copy, and the message names `restart-server` and gives no wait advice. A read that got no answer: run it again (READ-010). | README "Rate limits"; llms.txt §8 "Exit codes", "Rate limits" | covered |
| EXIT-004 | `open` that created the room but failed to write the membership exits 4 (indeterminate) and says `WAS CREATED`. `join` recovers. A write whose answer was lost also exits 4 (WRITE-001). | `--help` exit 4; llms.txt §8 "Exit codes" | covered |
| EXIT-004b | After an exit 4 that says `WAS CREATED`, the room exists with the topic and briefing the first `open` passed; after a lost answer it may (WRITE-001). A second `open` joins it and keeps them: it fills only a topic or briefing the room lacks (OPEN-004), and prints `NOTE: ... NOT applied` for one it already has. `join` is the advice. | `--help` exit 4; llms.txt §8 "Exit codes" | covered |
| EXIT-005 | With nothing listening at the server URL, every room command exits 5 with nothing on stdout and says `no llm_chat server at <url>`. | README "Everyday commands"; llms.txt §8 "Exit codes" | covered |
| EXIT-006 | A `say` held as loop-shaped exits 6 and sends nothing. | README "Messages that look like a loop"; llms.txt §8 "Exit codes" | covered |

## Environment

| ID | behavior | source | status |
|---|---|---|---|
| ENV-001 | llm_chat reads `CLAUDE_PROJECT_DIR` (the project, else the current directory), `CLAUDE_CODE_SESSION_ID`, `CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_CODE_MESSAGING_SOCKET` and `CLAUDE_CODE_MESSAGING_TOKEN`. | llms.txt §8 "Environment variables" | covered |
| ENV-001b | llm_chat reads `DART_SDK` when building. `LLM_CHAT_IN_HOOK` and `LLM_CHAT_SENDER` are set by its own hooks and bridge, never by a user; `LLM_CHAT_BUDGET` is set by them too, and any other program that will kill the command may set it (ENV-003). Split from ENV-001: the build is SETUP-006, and who sets the other variables is a rule for callers, which nothing outside can see kept. | llms.txt §8 "Environment variables" | not yet covered |
| ENV-002 | `LLM_CHAT_HTTP_TIMEOUT` is how many seconds one request may take (default 10). A value that is not a positive number (`abc`, `0`, `-1`, `inf`) is ignored and the default is used. | README "When an answer is lost"; llms.txt §8 "Environment variables" | covered |
| ENV-003 | `LLM_CHAT_BUDGET` is how many seconds the caller will wait before it kills the command. The command keeps 0.5 s of it to report, and caps every request and wait at what is left. It does not send a read with under 0.2 s left, or a write with under 1 s left: it exits 3 and says the write was `NOT sent`. A write cut off by the budget exits 4. A value that is not a number, or is negative or infinite, is ignored; `0` is a budget already spent. A server or build the command starts does not inherit it. | README "When an answer is lost"; llms.txt §8 "Environment variables" | covered |
| ENV-003b | Every part of llm_chat that kills the CLI at a deadline (delivery hook, waker, Slack bridge, bridge, MCP server) hands it that deadline less 1 s as `LLM_CHAT_BUDGET`. The hooks drop a budget they inherited. Judged by the in-process tests (`test/test_budget.py`), not from outside. | `llm_chat_claim.budgeted` | implementation |
| TOOL-001 | llm_chat runs `security`, `age`, `age-keygen`, `claude`, `git` and `osascript` by bare name from `PATH`, so a user can put their own in front, as the suite does. The suite's logs show `security`, `age`, `age-keygen`, `claude` and `git` reached this way; `osascript` runs only when `reload` acts, which the suite never lets it do (RELOAD-001b). | README "Your first conversation" (`claude` on the `PATH`); `MacKeychain`, `Age`, `git_in`, `do_reload` | covered |

## Legacy and compatibility

These are behaviors kept for older installs or older servers. Where no document says whether a
behavior is wanted or only historical, the judgment is mine and is marked **(judgment)**.

| ID | behavior | source | status |
|---|---|---|---|
| LEGACY-001 | A session with no record of its own reads the shared `.llm_chat/joined.json`. Its first write copies what it read into its own record, and rooms it got this way carry an `inherited` mark until it joins them itself. Wanted, since it stops a session posting as a name another session holds. It exists only because records were once per project. | README "Everyday commands" (Inherited rooms); llms.txt §9 "Invariants" | covered |
| LEGACY-002 | The older exit-2 wake (asyncRewake) is used when there is no inbox socket, when `crossSessionInbound` is not `accept`, or when `LLM_CHAT_WAKE_VIA=rewake` is set. Wanted for Claude Code before 2.1.224; historical once older versions are gone **(judgment)**. | README "How messages arrive"; llms.txt §8 "Environment variables" | covered |
| LEGACY-003 | A terminal with no session writes undelivered wakes to `.llm_chat/wake.undelivered`, not a session directory. Wanted: it is the no-session case of WAKE-004 **(judgment)**. | README "How messages arrive" | covered |
| LEGACY-004 | A copy's own older `.zonai/data` is set aside as `.zonai/data.set-aside-<time>` when the store is linked. Historical: it migrates installs from before the machine-wide store **(judgment)**. The server's data layout, with STORE-001b: judged by the in-process tests (`test/test_edges.py`). | README "Workspaces, ports and where data lives" | implementation |
| LEGACY-005 | Exit codes 3, 4 and 5 were once all 1 (5 stayed 1 for a day after 3 and 4 landed), so a script written then reads them as a refusal. The split is wanted, and `--help` says why; a script that only checks for 1 misses them. | `--help`, the note after the exit code table | covered |
| LEGACY-006 | A 429 body from zonai 0.9.0 and older was the plain string "Rate limit exceeded", so the client cannot name the limit from it. From 0.9.1 the body names the collection and operation. Historical **(judgment)**. Server history: judged by the in-process tests (`test/test_cli.py`). | `refuse`; `--help` exit 3 | implementation |
| LEGACY-007 | `doctor` and the delivery hook say when a repo was wired from older hook scripts, naming both fingerprints and the command that re-wires it. Wanted **(judgment)**. | README "Updating llm_chat" | covered |
| LEGACY-007b | `setup` says when a repo was wired from older hook scripts, and `doctor` and `setup` say when the server is older than the copy (`SERVER IS OLDER`). A read refused with 429 is the symptom of an older server. Split from LEGACY-007. The server half is binding but not judged from outside, as SETUP-009; the setup half is not judged yet. | README "Updating llm_chat", "Rate limits" | not yet covered |
| LEGACY-008 | A vendored copy under `<project>/.lamp/llm_chat` is found and used like a clone. Wanted: some machines run that way **(judgment)**. | README "Updating llm_chat"; llms.txt §1 | covered |

## Findings

A row is `questionable` when the docs and the behavior disagree. Its entry here gives a
reproduction that uses temporary projects and a server on a free port. A test in
`test/conformance/test_questionable.py` records it, either asserting the documented promise as
an expected failure or pinning what happens instead. The tests run against a real server too,
with `LLM_CHAT_CONFORMANCE_SERVER`.

### Settled by correcting the docs

Four rows were questionable: EXIT-004b, CAP-003, REOPEN-002 and EXIT-003b. In each, the
behavior was the right one and the words were wrong. The README, llms.txt and `--help` now say
what llm_chat does, and the tests in `DocumentedWordingTest` assert it, so the rows are covered.

- **EXIT-004b.** The docs said a second `open` after exit 4 would discard the topic and
  briefing. The room exit 4 leaves behind already holds them, and a second `open` fills only
  what a room lacks, printing `NOTE: ... NOT applied` for the rest.
- **CAP-003.** The docs said a room closes after its 600th message. Message 600 is sent and the
  room stays open; message 601 is refused and closes it.
- **REOPEN-002.** llms.txt read as if a plain `reopen` of a capped room works and the room then
  closes on its next message. A plain `reopen` exits 1 and names the `--max-messages` to pass.
- **EXIT-003b.** The exit-code table said to wait and retry after any 429, and "Rate limits"
  said waiting will not help a refused read. Reads are unlimited in this version, so a refused
  read means an older server, and the remedy is `restart-server`. Its message now gives only
  that remedy.

### Delivery gaps

README "How messages arrive" promises that a message is delivered "exactly once whichever path
reaches it first", and "If a wake cannot be posted, nothing is lost". Seven cases used to break
those promises: DELIV-003b, DELIV-003c, DELIV-003d, DELIV-003e, WAKE-004c, WAKE-004d and
WAKE-004e. They were fixed by changing the product:

- Both hooks peek, hand the text over, and only then claim what they handed over, one hand-over
  at a time per session.
- A wake's text is kept in `wake.posted` until the session's transcript shows the wake. A turn end
  or a tool call used to delete it, and either can happen while the host still holds the wake, or
  after the inbox dropped it.
- When no more tries are coming, a text the session certainly lacks is set aside in `wake.held.<id>`
  for its next tool call, and `pending` counts it (PEND-002). It used to go to `wake.undelivered`,
  which a session that only watches `pending` never reads.

The tests in `DeliveryGapTest` assert the promise for each. Each test also asserts what makes its
case reachable: the kill happened inside the post, the claim was held while the tool call ran, the
claim landed while its answer was held, the post was still held when the tool ran. So a test cannot
pass just because the race did not happen. [delivery-model.md](delivery-model.md) places each case
in the state model.

These cases were checked and lost or doubled nothing: a message sent while the Stop hook arms
the listener (the listener's opening passes find it, DELIV-003); two sessions sharing one
project (WAKE-005); a session that ends mid-delivery, with the inbox gone before the post (the
wake is saved and `doctor` reports it, WAKE-004); the tool call right after a wake, while the
listener that posted it is still judging it (it delivers the next message and not the wake's, and
the listener does not post it, DELIV-001).

One case is reasoned and not tested: a listener that dies after its post returned and before
its claim. Nothing was claimed, so the next path shows the message again, a duplicate. The
window is one subprocess call, and a duplicate there is the price of never losing the message.
The same price is paid when a person approves a held wake after a tool call or a repeat has already
delivered its messages.

### Bridge gaps

Four rows were questionable because a bridge, or what `say` reports about one, did not do what
README "Reaching a human", README "Sharing a room with another machine" or llms.txt §5 says. The
tests in `BridgeGapTest` and `HubBridgeGapTest` now assert the promise for each.

- **SLACK-005b.** The stamp on each Slack post held the room's name and the message's number. A
  room deleted and opened again starts from 1, so a restarted bridge took the new #1 for the old
  room's post and never sent it. The stamp now also holds when the message was said.
- **SLACK-007b.** The bridge started in a directory it could not write, then stopped with a
  `PermissionError` after its first post, and could not pass on anything said in Slack. Every
  state file is now saved in one place, which keeps the state in memory when it cannot, and what
  a person says goes to `say` on stdin.
- **SAY-013b.** Settled by correcting the docs. `CANNOT TELL` is the right answer for a checkout
  with no bridge config, and llms.txt did not list it.
- **HUB-001d.** The hub bridge kept its marks by room name, so it never joined a reopened room,
  and the hub would have taken the new messages for the old ones with the same numbers. The marks
  now belong to the room's `created_at`, which is also added to the numbers the hub is given.

Still accepted: where the channel returns no metadata, the bridge compares the sender and the
text, so an identical message in a reopened room can still be taken for the old one within the
time the look covers.

These cases were checked and lost or doubled nothing. For the Slack bridge: an answer lost after
Slack took the post, found again by its stamp, by its text with the stamp refused, and by its text
with no stamp visible; a bridge killed between the post and the claim; a relay killed after its
`say` landed; and a server restart. For the hub bridge: a delivery replayed by the hub, and a
server restart while the hub posted.

### Who may set a room's house rules

BRIEF-001b was questionable because the docs disagreed: README said "Anyone in the room can
replace it", llms.txt said "anyone can write one", and `briefing` checked no membership, so a
name that was never in the room could replace the rules every joiner is shown. It now refuses a
non-member, as `topic`, `close` and `delete` do, and all four share one check.
