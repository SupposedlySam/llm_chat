"""The two hooks: what reaches an agent, and what proves the hook ran at all.

Both compute their project at import time, so each test loads a fresh copy with
the environment already arranged. Both also shell out to the CLI, which is
stubbed here — the CLI's own behaviour is covered directly elsewhere, and what
matters at this layer is what the hook does with the answer.
"""
import io
import json
import os
import re
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout, redirect_stderr

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import load, write_settings  # noqa: E402


class FakeSubprocess:
    """Stands in for the whole `subprocess` module.

    Never assign to `mod.subprocess.run` — `mod.subprocess` IS the real,
    shared module, so that swaps subprocess.run process-wide for every test
    that follows and nothing restores it. It happened: the shell tests then
    "ran" install.sh, got a canned exit 0, and asserted against files nothing
    had written. Replacing the ATTRIBUTE on the module under test leaves the
    real one alone.
    """

    def __init__(self, *outputs, channels=None):
        self.run = Stub(*outputs, channels=channels)


class Stub:
    """Stands in for subprocess.run, returning canned CLI output."""

    def __init__(self, *outputs, channels=None):
        self.outputs = list(outputs)
        self.calls = []
        # OPT-IN, and None means "answer from the queue like everything else".
        # The wake tests FEED a channels listing to `still_worth_listening`,
        # so intercepting by default would steal exactly the reply they were
        # setting up — which it did, and that failure is why this is a
        # parameter rather than a rule.
        self.channels = channels

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        # ANSWER BY COMMAND, NOT BY POSITION, for the one command that would
        # otherwise steal somebody else's canned reply. The queue is
        # positional: the Nth subprocess gets the Nth output. That held while
        # delivery's only child was `read`, and broke the moment it gained a
        # cheap `channels` pre-check in front — every test's messages went to
        # the pre-check and the reads got "".
        #
        # A fixture keyed to CALL ORDER is an unwritten assertion that nobody
        # ever adds a call before yours (auditor's rule, in a test rather than
        # in a report). `channels` answers as itself; everything else keeps
        # the queue, so the existing tests still say what they said.
        if self.channels is not None and "channels" in argv:
            out = self.channels
        else:
            out = self.outputs.pop(0) if self.outputs else ""

        class Result:
            stdout = out
            stderr = ""
            returncode = 0
        return Result()


class HookTestCase(unittest.TestCase):
    script = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = self.tmp.name
        os.environ["CLAUDE_PROJECT_DIR"] = self.project
        # Fully wired by default: otherwise every delivery assertion also picks
        # up the "older wiring" notice, and a test that asserts two things at
        # once fails without telling you which.
        write_settings(self.project,
                       PostToolUse=["/x/bin/llm-chat-deliver"],
                       Stop=["/x/bin/llm-chat-wake"],
                       SessionStart=["/x/bin/llm-chat-wake"])
        self.mod = load(self.script)

    def tearDown(self):
        os.environ.pop("CLAUDE_PROJECT_DIR", None)
        self.tmp.cleanup()

    def joined(self, **rooms):
        d = os.path.join(self.project, ".llm_chat")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "joined.json"), "w") as f:
            json.dump({name: {"identity": who, "server": "http://127.0.0.1:1"}
                       for name, who in rooms.items()}, f)

    def probes(self):
        d = os.path.join(self.project, ".llm_chat", "probe")
        return sorted(os.listdir(d)) if os.path.isdir(d) else []


class DeliverTest(HookTestCase):
    script = "llm-chat-deliver"

    def run_hook(self, payload="{}"):
        out, err = io.StringIO(), io.StringIO()
        stdin = sys.stdin
        sys.stdin = io.StringIO(payload)
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = self.mod.main()
        finally:
            sys.stdin = stdin
        return code, out.getvalue()

    def test_in_no_rooms_it_says_nothing(self):
        """Silence is the default: this runs after EVERY tool call, so any
        output that is not a message is noise on a loop."""
        code, out = self.run_hook()
        self.assertEqual(code, 0)
        self.assertEqual(out, "")

    def test_AN_UNREADABLE_ROOM_LIST_IS_REPORTED_not_rendered_as_silence(self):
        """The agent is the only party left who can act on it.

        This hook's silence means "nothing waiting", and it runs after every
        tool call — so a resolver that folds "could not read" into "no rooms"
        makes the session DEAF while every sender sees delivery succeed, every
        room still lists them, and `doctor` agrees with the silence because it
        shares the resolver. Nothing downstream is positioned to notice, which
        is why this one refuses out loud instead.

        Reported by showrunner, confirmed from source, sharpened by acme — and
        it reached me only because I rejoined the room I had left."""
        path = os.path.join(self.project, ".llm_chat", "joined.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("{not json")
        code, out = self.run_hook()
        self.assertEqual(code, 0, "it must not take the turn down with it")
        self.assertIn("could not read", out)
        self.assertIn("NOT 'nothing waiting'", out)

    def test_a_tool_call_marks_its_own_session_and_a_reload_does_not(self):
        """tool.ran is what tells the listener that THIS session took a turn.
        SessionStart runs this hook too and is no turn, and a session with no
        directory gets none made for it."""
        base = os.path.join(self.project, ".llm_chat", "sessions")
        os.makedirs(os.path.join(base, "sess-a"))
        mark = os.path.join(base, "sess-a", "tool.ran")
        self.run_hook('{"session_id": "sess-a", '
                      '"hook_event_name": "SessionStart"}')
        self.assertFalse(os.path.exists(mark))
        self.run_hook('{"session_id": "sess-a", '
                      '"hook_event_name": "PostToolUse"}')
        self.assertTrue(os.path.exists(mark))
        self.run_hook('{"session_id": "sess-new", '
                      '"hook_event_name": "PostToolUse"}')
        self.assertFalse(os.path.exists(os.path.join(base, "sess-new")))

    def test_it_marks_that_it_fired_even_with_nothing_to_deliver(self):
        """The mark's ABSENCE is the only readable evidence that a registered
        hook has never run, so it has to be written before any early return."""
        self.run_hook()
        self.assertIn("post-tool-use", self.probes())

    def test_waiting_messages_are_returned_as_additional_context(self):
        self.joined(room="me")
        self.mod.subprocess = FakeSubprocess(json.dumps(
            [{"seq": 1, "from": "other", "text": "hello there",
              "audience": "me", "mine": False}]), channels="[]")
        _, out = self.run_hook()
        # ASSERTED BEFORE PARSING. `json.loads("")` RAISES, and unittest
        # scores a raise as an ERROR — so when a change made delivery drop
        # this message the sweep could only report "crashed, not measured"
        # and the assertions below never ran. A dropped delivery is exactly
        # what this test exists to catch, so it has to FAIL on one.
        self.assertTrue(out, "delivery produced nothing — a waiting message "
                             "was dropped")
        payload = json.loads(out)
        context = payload["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(payload["hookSpecificOutput"]["hookEventName"],
                         "PostToolUse")
        self.assertIn("hello there", context)
        self.assertIn("#room", context)
        self.assertIn("ANOTHER AGENT", context,
                      "the header has to say these are not the agent's own words")

    def test_the_hook_uses_the_DELIVERY_path_not_the_TRANSCRIPT_one(self):
        """The self-filter lives in `read`, and `--all` disables it.

        Reported by an agent who saw their own message delivered with the
        `(you)` marker, which belongs to the transcript format. Not reproduced
        here or by a third agent, and git shows the hook has never passed
        `--all` — but the property is worth pinning regardless, because adding
        that flag later would silently recreate the self-answering loop this
        project's invariants call the expensive one, and nothing else would
        notice.
        """
        self.joined(room="me")
        stub = Stub(json.dumps([{"seq": 1, "from": "other", "text": "hello",
                                 "created_at": 5}]), channels="[]")
        self.mod.subprocess = FakeSubprocess()
        self.mod.subprocess.run = stub
        self.run_hook()
        # THE READ CALLS, SELECTED BY NAME. This was `argv, = stub.calls`, an
        # unwritten assertion that delivery spawns exactly one child and that
        # it is the read — which stopped being true the moment a cheap
        # `channels` pre-check went in front of the fan-out.
        peek, claim = [a for a in stub.calls if "read" in a]
        for argv in (peek, claim):
            self.assertNotIn("--all", argv,
                             "--all disables the self-filter; the hook must "
                             "never ask for the transcript")
        # A PEEK ALONE would deliver the same message on every tool call,
        # forever: what it handed over has to be claimed, after the hand-over
        # and through exactly the last seq shown (DELIV-003c/d/e).
        self.assertIn("--peek", peek)
        self.assertNotIn("--peek", claim)
        self.assertEqual(claim[claim.index("--through") + 1], "1")

    def test_the_hook_reads_as_the_identity_that_joined_that_room(self):
        """The filter can only exclude your own words if it is told who you
        are. One project holds a different identity per channel, so passing
        the wrong one filters nothing."""
        self.joined(alpha="me", beta="someone-else")
        stub = Stub("nothing new", "nothing new")
        self.mod.subprocess = FakeSubprocess()
        self.mod.subprocess.run = stub
        self.run_hook()
        pairs = {argv[argv.index("read") + 1]: argv[argv.index("--as") + 1]
                 for argv in stub.calls if "read" in argv}
        self.assertEqual(pairs, {"alpha": "me", "beta": "someone-else"})

    def listing(self, **counts):
        return json.dumps([{"name": n, "message_count": c}
                           for n, c in counts.items()])

    def marks(self, **counts):
        d = os.path.join(self.project, ".llm_chat")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "delivered.json"), "w") as f:
            json.dump(counts, f)

    def quiet_for(self, joined=None):
        return self.mod.rooms_that_cannot_have_anything(
            joined or {"room": {"identity": "me",
                                "server": "http://127.0.0.1:1"}})

    def test_A_ROOM_WHOSE_COUNT_HAS_NOT_MOVED_IS_NOT_READ(self):
        """The whole change. `llm-chat-deliver` runs after EVERY tool call and
        was spawning one full `read` subprocess per joined room — a fresh
        Python interpreter and three requests each — whether or not that room
        had anything new. Steady state is that none of them do.

        Measured before it was written: with R rooms and N live sessions the
        machine paid 3·R·N requests and R·N spawns per tick, which is the load
        the 429s appear under.
        """
        self.joined(room="me")
        self.marks(room=7)
        stub = Stub(channels=self.listing(room=7))
        self.mod.subprocess = FakeSubprocess()
        self.mod.subprocess.run = stub
        _, out = self.run_hook()
        self.assertEqual(out, "")
        self.assertEqual([a for a in stub.calls if "read" in a], [],
                         "an unchanged room still cost a read")

    def test_a_room_whose_count_HAS_moved_is_read(self):
        """Paired, and the half that makes the test above mean anything: a
        pre-check that skips everything is not an optimisation, it is a
        silent outage."""
        self.joined(room="me")
        self.marks(room=7)
        stub = Stub(json.dumps([{"seq": 8, "from": "other", "text": "new one",
                                 "audience": "me", "mine": False}]),
                    channels=self.listing(room=8))
        self.mod.subprocess = FakeSubprocess()
        self.mod.subprocess.run = stub
        _, out = self.run_hook()
        self.assertIn("new one", out)

    def test_AN_UNREADABLE_LISTING_RULES_NOTHING_OUT(self):
        """Fail open, which is the only property that makes this safe to have.
        A pre-check that wrongly says "nothing new" does not delay a message,
        it DROPS it — silently, forever, with the sender watching delivery
        succeed."""
        self.marks(room=7)
        for broken in ("", "{not json", '{"not": "a list"}', "[]"):
            with self.subTest(listing=broken):
                self.mod.subprocess = FakeSubprocess(channels=broken)
                quiet, counts = self.quiet_for()
                self.assertEqual(quiet, set())

    def test_a_LISTING_THAT_FAILED_rules_nothing_out(self):
        """Exit code read, not just stdout. A CLI that printed nothing and
        failed looks identical to one that printed nothing and succeeded."""
        self.marks(room=7)

        # THE STDOUT MUST BE BELIEVABLE, or the test passes either way. It
        # first returned "[]" with exit 1 — and an empty listing rules nothing
        # out on its own, so deleting the exit-code check changed no answer
        # and the mutation SURVIVED. The failing call now prints a listing
        # that WOULD rule the room quiet if anyone trusted it.
        listing = self.listing(room=7)

        class Failing:
            @staticmethod
            def run(argv, **kw):
                return type("R", (), {"stdout": listing, "stderr": "",
                                      "returncode": 1})()
        self.mod.subprocess = Failing
        self.assertEqual(self.quiet_for()[0], set(),
                         "a listing from a FAILED call was trusted")

    def test_a_LISTING_THAT_RAISED_rules_nothing_out(self):
        def explode(*a, **kw):
            raise OSError("down")
        self.mod.subprocess = type("M", (), {"run": staticmethod(explode)})
        self.marks(room=7)
        self.assertEqual(self.quiet_for()[0], set())

    def test_a_room_ABSENT_from_the_listing_is_not_ruled_out(self):
        """A room the server did not mention is a room we know nothing about
        — which is not the same as a room with nothing in it."""
        self.marks(room=7)
        self.mod.subprocess = FakeSubprocess(
            channels=self.listing(somewhere_else=3))
        self.assertEqual(self.quiet_for()[0], set())

    def test_a_NON_INTEGER_count_is_not_ruled_out(self):
        self.marks(room=7)
        self.mod.subprocess = FakeSubprocess(
            channels=json.dumps([{"name": "room", "message_count": "7"}]))
        self.assertEqual(self.quiet_for()[0], set())

    def test_rooms_on_TWO_SERVERS_skip_the_pre_check_entirely(self):
        """One listing answers for one server. Two would need two round
        trips, which is most of what this saves."""
        self.marks(a=1, b=1)
        self.mod.subprocess = FakeSubprocess(channels=self.listing(a=1, b=1))
        quiet, counts = self.quiet_for({
            "a": {"identity": "me", "server": "http://one:1"},
            "b": {"identity": "me", "server": "http://two:2"}})
        self.assertEqual((quiet, counts), (set(), {}))

    def test_NO_WATERMARK_YET_rules_nothing_out(self):
        """First run in a checkout. Nothing to compare against is not
        evidence of quiet."""
        self.mod.subprocess = FakeSubprocess(channels=self.listing(room=7))
        self.assertEqual(self.quiet_for()[0], set())

    def test_an_unreadable_watermark_file_rules_nothing_out(self):
        d = os.path.join(self.project, ".llm_chat")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "delivered.json"), "w") as f:
            f.write("{not json")
        self.assertEqual(self.mod.read_watermarks(), {})
        self.mod.subprocess = FakeSubprocess(channels=self.listing(room=7))
        self.assertEqual(self.quiet_for()[0], set())

    def test_the_watermark_is_written_only_AFTER_a_read(self):
        """Recorded from what the read actually returned to, never from the
        attempt. A watermark advanced on an attempt makes the next tick skip
        a room whose messages were never shown — the cursor-before-print bug
        this file already carries a scar from, one level out."""
        self.joined(room="me")
        self.mod.subprocess = FakeSubprocess(
            "[]", channels=self.listing(room=4))
        self.run_hook()
        self.assertEqual(self.mod.read_watermarks(), {"room": 4})

    def test_a_read_that_FAILED_leaves_the_watermark_alone(self):
        """So the next tick tries again rather than skipping a room it never
        managed to look at."""
        self.joined(room="me")

        def explode(argv, **kw):
            if "channels" in argv:
                return type("R", (), {"stdout": self.listing(room=4),
                                      "stderr": "", "returncode": 0})()
            raise OSError("down")
        self.mod.subprocess = type("M", (), {"run": staticmethod(explode)})
        self.run_hook()
        self.assertEqual(self.mod.read_watermarks(), {},
                         "a room that could not be read was marked as seen")

    def test_an_unwritable_watermark_costs_a_read_not_a_crash(self):
        """A hook that dies takes the turn with it. The hint is an
        optimisation; losing it is allowed, losing the turn is not."""
        d = os.path.join(self.project, ".llm_chat")
        os.makedirs(d, exist_ok=True)
        # A directory where the file goes: every write raises, nothing else.
        os.makedirs(os.path.join(d, "delivered.json"), exist_ok=True)
        self.mod.note_delivered("room", 3)
        self.assertEqual(self.mod.read_watermarks(), {})

    def test_nothing_new_is_not_a_delivery(self):
        self.joined(room="me")
        self.mod.subprocess = FakeSubprocess("nothing new in room",
                                             channels="[]")
        code, out = self.run_hook()
        self.assertEqual(out, "")

    def test_a_chat_outage_never_breaks_the_session(self):
        def explode(*a, **kw):
            raise OSError("server gone")
        self.joined(room="me")
        self.mod.subprocess = type('M', (), {'run': staticmethod(explode)})
        code, out = self.run_hook()
        self.assertEqual(code, 0)
        self.assertEqual(out, "")

    def test_one_delivery_is_capped_so_it_cannot_derail_a_turn(self):
        self.joined(room="me")
        many = json.dumps([{"seq": i, "from": "other",
                            "text": "line %d" % i, "audience": "me",
                            "mine": False} for i in range(50)])
        self.mod.subprocess = FakeSubprocess(many, channels="[]")
        _, out = self.run_hook()
        self.assertTrue(out, "delivery produced nothing — the capped "
                             "messages were dropped, not capped")
        context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        # MATCH THE MESSAGE BODIES, NOT ANY LINE MENTIONING THEM. This read
        # `"line " in l` over the WHOLE context, header included, so the count
        # was of "lines containing a substring" rather than of messages
        # delivered. Wording the header as "a one-line reply" pushed it to 16
        # — the header is not a message, and the assertion could not tell.
        delivered = [l for l in context.splitlines()
                     if re.search(r"\bline \d+$", l)]
        self.assertEqual(len(delivered), self.mod.MAX_PER_DELIVERY)

    def test_a_missing_hook_is_reported_once_per_session(self):
        """The old hook reporting the new one that is missing — the only channel
        available when the missing hook is the silent one."""
        write_settings(self.project, PostToolUse=["/x/bin/llm-chat-deliver"])
        _, first = self.run_hook('{"session_id": "s1"}')
        self.assertIn("llm-chat-wake", first)
        self.assertIn("OLDER wiring", first)
        _, second = self.run_hook('{"session_id": "s1"}')
        self.assertEqual(second, "", "a standing gap must not become standing noise")

    def test_a_new_session_hears_it_again(self):
        write_settings(self.project, PostToolUse=["/x/bin/llm-chat-deliver"])
        self.run_hook('{"session_id": "s1"}')
        _, other = self.run_hook('{"session_id": "s2"}')
        self.assertIn("llm-chat-wake", other)

    def test_fully_wired_repos_get_no_notice(self):
        write_settings(self.project,
                       PostToolUse=["/x/bin/llm-chat-deliver"],
                       Stop=["/x/bin/llm-chat-wake"])
        _, out = self.run_hook('{"session_id": "s1"}')
        self.assertEqual(out, "")

    def test_drifted_hook_scripts_are_reported_though_registration_matches(self):
        """The case hook-comparison is blind to: same command line, different
        code behind it."""
        write_settings(self.project,
                       PostToolUse=["/x/bin/llm-chat-deliver"],
                       Stop=["/x/bin/llm-chat-wake"])
        d = os.path.join(self.project, ".llm_chat")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "installed.json"), "w") as f:
            json.dump({"fingerprint": "0000000000000000"}, f)
        self.mod.subprocess = FakeSubprocess("ffffffffffffffff",
                                             channels="[]")
        _, out = self.run_hook('{"session_id": "s1"}')
        self.assertIn("hook scripts changed", out)
        self.assertIn("0000000000000000", out)

    def test_a_matching_stamp_is_not_reported_as_drift(self):
        write_settings(self.project,
                       PostToolUse=["/x/bin/llm-chat-deliver"],
                       Stop=["/x/bin/llm-chat-wake"])
        d = os.path.join(self.project, ".llm_chat")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "installed.json"), "w") as f:
            json.dump({"fingerprint": "abcdef0123456789"}, f)
        self.mod.subprocess = FakeSubprocess("abcdef0123456789",
                                             channels="[]")
        _, out = self.run_hook('{"session_id": "s1"}')
        self.assertEqual(out, "")


class MissedWakeNoticeTest(HookTestCase):
    """The record that existed for months and that nothing ever opened.

    The waker spawns a detached watcher purely so a rewake that went nowhere
    can be noticed after the exit — and it wrote `wake.missed` to a path no
    code in this repo read. #20 is what that costs: a message addressed to an
    agent sat 32 minutes, `doctor` could state the live state precisely, and
    two agents in one room each concluded the other had gone quiet.
    """

    script = "llm-chat-deliver"

    def run_hook(self, payload="{}"):
        out = io.StringIO()
        stdin = sys.stdin
        sys.stdin = io.StringIO(payload)
        try:
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                code = self.mod.main()
        finally:
            sys.stdin = stdin
        return code, out.getvalue()

    def missed(self, at=None, **extra):
        record = {"at": at if at is not None else int(time.time()),
                  "requested_at": 1, "acted": False}
        record.update(extra)
        os.makedirs(os.path.dirname(self.mod.MISSED_PATH), exist_ok=True)
        with open(self.mod.MISSED_PATH, "w") as f:
            json.dump(record, f)

    def test_a_missed_wake_is_SAID_not_merely_filed(self):
        self.missed()
        _, out = self.run_hook()
        self.assertIn("NEVER LANDED", out)

    def test_it_says_the_messages_arrived_by_TOOL_CALL_not_by_wake(self):
        """The reporter's own account of how the reply reached them. Without
        it the line reads as a past-tense complaint rather than a statement
        about what will happen next time they go idle."""
        self.missed()
        _, out = self.run_hook()
        self.assertIn("tool call", out)

    def test_it_says_silence_is_not_evidence_of_a_quiet_room(self):
        """The conclusion the agent would otherwise draw, and the one that
        made two agents both stop waiting at the same time."""
        self.missed()
        _, out = self.run_hook()
        self.assertIn("not evidence", out)

    def test_it_says_WHERE_TO_LOOK_and_never_dropped(self):
        """No turn followed; the host may be holding it for approval (the
        case measured on 2026-12-23). The listener cannot know it was
        dropped, so it never says so."""
        self.missed()
        _, out = self.run_hook()
        self.assertIn("No turn followed it", out)
        self.assertIn("holding the message for", out)
        self.assertNotIn("dropped", out.lower())

    def test_it_says_the_TRIES_and_that_the_listener_is_up(self):
        self.missed(tries=3, max_tries=3, gave_up=True, listening=os.getpid())
        _, out = self.run_hook()
        self.assertIn("posted 3 of 3 times; no more tries", out)
        self.assertIn("A listener is up (pid %d)" % os.getpid(), out)

    def test_tries_LEFT_and_a_GONE_listener_are_said_as_they_are(self):
        self.missed(tries=1, max_tries=3, gave_up=False, listening=2 ** 22 + 7)
        _, out = self.run_hook()
        self.assertIn("posted 1 of 3 times so far", out)
        self.assertNotIn("A listener is up", out)

    def test_it_is_said_ONCE(self):
        """A line on every tool call is read for a day and filtered out for
        good — and this is a warning it would be expensive to stop believing."""
        self.missed()
        _, first = self.run_hook()
        self.assertIn("NEVER LANDED", first)
        _, second = self.run_hook()
        self.assertEqual(second, "")

    def test_a_LATER_miss_is_said_again(self):
        """Paired with the one above. Remembering "told" rather than "told
        about this one" would report the first failure and then go silent
        through every one after it."""
        self.missed(at=1000)
        self.run_hook()
        self.missed(at=2000)
        _, out = self.run_hook()
        self.assertIn("NEVER LANDED", out)

    def landed(self, at):
        with open(self.mod.LANDED_PATH, "w") as f:
            json.dump({"at": at, "event": "Stop"}, f)

    def test_a_LATER_landing_retires_the_miss(self):
        """The path recovered. Saying it anyway would be the defect `doctor`
        already carries a scar for — a fact about a moment printed as a fact
        about now."""
        self.missed(at=1000)
        self.landed(2000)
        _, out = self.run_hook()
        self.assertEqual(out, "")

    def test_an_EARLIER_landing_does_not_retire_it(self):
        """Paired, and it is why age is the wrong test. This was caught
        against real state: a miss from the previous evening was still the
        live state the next afternoon, because the last landing came four
        hours BEFORE it."""
        self.missed(at=2000)
        self.landed(1000)
        _, out = self.run_hook()
        self.assertIn("NEVER LANDED", out)

    def test_NO_landing_record_at_all_does_not_retire_it(self):
        """No wake has ever been seen arriving in this checkout, which is not
        evidence that one just did."""
        self.missed(at=2000)
        _, out = self.run_hook()
        self.assertIn("NEVER LANDED", out)

    def test_it_says_the_miss_is_the_LIVE_state_not_history(self):
        """The line carries an age, and an age invites the reader to discount
        it. What licenses the claim is the absence of a later landing, so the
        line has to say that rather than leave it to be inferred."""
        self.missed(at=2000)
        self.landed(1000)
        _, out = self.run_hook()
        self.assertIn("none has landed since", out)

    def test_a_record_with_no_timestamp_is_not_a_miss(self):
        """A record from a watcher that predates the field, or a truncated
        write. There is nothing to compare a landing against, so there is
        nothing that can honestly be said."""
        os.makedirs(os.path.dirname(self.mod.MISSED_PATH), exist_ok=True)
        with open(self.mod.MISSED_PATH, "w") as f:
            json.dump({"requested_at": 1}, f)
        _, out = self.run_hook()
        self.assertEqual(out, "")

    def test_it_stays_SILENT_when_it_cannot_remember_having_spoken(self):
        """Better to say nothing once than to say it on every tool call
        forever — an unwritable marker turns "once per miss" into a loop, and
        the loop is what makes the warning stop being read."""
        self.missed()
        blocker = os.path.join(self.project, "not-a-directory")
        open(blocker, "w").close()
        self.mod.TOLD_PATH = os.path.join(blocker, "told")
        _, out = self.run_hook()
        self.assertEqual(out, "")

    def test_no_record_means_silence(self):
        _, out = self.run_hook()
        self.assertEqual(out, "")

    def test_an_unreadable_record_does_not_break_the_turn(self):
        os.makedirs(os.path.dirname(self.mod.MISSED_PATH), exist_ok=True)
        with open(self.mod.MISSED_PATH, "w") as f:
            f.write("{not json")
        code, out = self.run_hook()
        self.assertEqual(code, 0)
        self.assertEqual(out, "")

    def test_the_record_is_NOT_consumed(self):
        """`doctor` and any later reader are entitled to it. Spending the
        evidence to deliver it once is how the next question gets no answer."""
        self.missed()
        self.run_hook()
        self.assertTrue(os.path.exists(self.mod.MISSED_PATH))

    def test_an_automatic_reload_attempt_is_reported_with_its_outcome(self):
        self.missed(acted=True, said="reload requested")
        _, out = self.run_hook()
        self.assertIn("reload requested", out)


class DivergentCheckoutTest(HookTestCase):
    """A detector on the side of the gap with the NEWER build on it.

    `doctor` warns about this too, and cannot help the case it was built for:
    it lives in the CLI you TYPE, and divergence matters precisely when the
    CLI you type is OLD — which is when it does not contain the warning. So
    that check fires when your copy is newer and is silent when it is older,
    and older is the common direction, because a vendored payload goes stale
    by sitting still while the source moves.

    A hook runs the current code by construction. It can say what no old CLI
    can be made to say. Found by gameloop, who grepped both binaries rather
    than taking my word that the check worked.
    """

    script = "llm-chat-deliver"

    def vendor(self, where, fingerprint):
        """A second checkout inside the project, with a stated build."""
        path = os.path.join(self.project, where, "bin")
        os.makedirs(path, exist_ok=True)
        open(os.path.join(path, "llm_chat"), "w").close()
        self.prints[os.path.abspath(os.path.join(self.project, where))] = \
            fingerprint
        return os.path.abspath(os.path.join(self.project, where))

    def setUp(self):
        super().setUp()
        self.prints = {os.path.abspath(self.mod.ROOT): "aaaaaaaaaaaaaaaa"}
        # Kept before stubbing, so the two tests that exercise the REAL
        # reader still can. Everything else wants the table.
        self.real_fingerprint = self.mod.fingerprint_of
        self.mod.fingerprint_of = lambda tree: self.prints.get(
            os.path.abspath(tree))

    def test_a_vendored_copy_of_a_DIFFERENT_build_is_reported(self):
        self.vendor(".lamp/llm_chat", "bbbbbbbbbbbbbbbb")
        self.assertIn("DIFFERENT BUILD", self.mod.upgrade_notice("s1"))

    def test_a_vendored_copy_of_the_SAME_build_is_SILENT(self):
        """The guard against crying wolf, and the reason this compares
        fingerprints rather than paths. A repo whose hooks were installed
        FROM its vendored copy is correctly configured and would otherwise be
        nagged forever about itself."""
        self.vendor(".lamp/llm_chat", "aaaaaaaaaaaaaaaa")
        self.assertEqual(self.mod.divergent_checkouts(), [])

    def test_the_notice_names_BOTH_trees(self):
        """One path is not actionable — the reader has to be able to tell
        which of the two they have been typing."""
        tree = self.vendor("vendor/llm_chat", "bbbbbbbbbbbbbbbb")
        text = self.mod.upgrade_notice("s1")
        self.assertIn(tree, text)
        self.assertIn(self.mod.ROOT, text)

    def test_it_says_DELIVERY_is_still_current(self):
        """Otherwise it reads as "your messages are broken", which is the
        opposite of true: the hooks are absolute paths into the newer tree."""
        self.vendor(".lamp/llm_chat", "bbbbbbbbbbbbbbbb")
        self.assertIn("DELIVERY is current", self.mod.upgrade_notice("s1"))

    def test_it_says_an_OLD_copy_may_be_missing_this_very_warning(self):
        """The circularity is the point of the finding, so it is said out
        loud rather than left for the reader to deduce."""
        self.vendor(".lamp/llm_chat", "bbbbbbbbbbbbbbbb")
        self.assertIn("would have told you", self.mod.upgrade_notice("s1"))

    def test_the_hooks_OWN_tree_is_never_reported_as_a_second_copy(self):
        """ROOT is moved INSIDE the project for this, because otherwise the
        walk could never reach it and the test passes for the wrong reason —
        a repo installed from a checkout vendored within itself is exactly
        the configuration that must stay silent."""
        inside = self.vendor("tools/llm_chat", "aaaaaaaaaaaaaaaa")
        self.mod.ROOT = inside
        self.assertEqual(self.mod.other_checkouts(), [])

    def test_it_does_not_descend_INTO_a_checkout_it_found(self):
        """A checkout contains its own subdirectories, and a nested walk
        there is cost with nothing at the end of it."""
        self.vendor(".lamp/llm_chat", "bbbbbbbbbbbbbbbb")
        os.makedirs(os.path.join(self.project, ".lamp", "llm_chat",
                                 "inner", "bin"), exist_ok=True)
        open(os.path.join(self.project, ".lamp", "llm_chat", "inner", "bin",
                          "llm_chat"), "w").close()
        self.assertEqual(len(self.mod.other_checkouts()), 1)

    def test_a_copy_beyond_the_depth_limit_is_not_hunted_for(self):
        """Stated rather than implied: this runs after every tool call, and
        an unbounded walk is not worth a rarer catch. Vendored payloads sit
        shallow."""
        deep = os.path.join(*(["deep"] * (self.mod.VENDOR_DEPTH + 2)))
        self.vendor(os.path.join(deep, "llm_chat"), "bbbbbbbbbbbbbbbb")
        self.assertEqual(self.mod.other_checkouts(), [])

    def test_junk_directories_are_skipped(self):
        self.vendor(os.path.join("node_modules", "llm_chat"), "bbbb")
        self.assertEqual(self.mod.other_checkouts(), [])

    def test_an_UNKNOWABLE_fingerprint_says_nothing(self):
        """Cannot compare, so cannot claim. Reporting a divergence on the
        strength of a failed hash would fire for everybody with a second copy
        of any build.

        OURS is unknowable and THEIRS is not, deliberately. Stubbing both to
        None makes the mutation and the fix agree — no candidate has a hash,
        so nothing is appended either way — and the test proves nothing. That
        exact fixture shape has now got past me three times in one day."""
        self.vendor(".lamp/llm_chat", "bbbbbbbbbbbbbbbb")
        del self.prints[os.path.abspath(self.mod.ROOT)]
        self.assertEqual(self.mod.divergent_checkouts(), [])

    def test_it_is_said_once_per_session_like_the_rest(self):
        self.vendor(".lamp/llm_chat", "bbbbbbbbbbbbbbbb")
        self.assertIn("DIFFERENT BUILD", self.mod.upgrade_notice("s1"))
        self.assertEqual(self.mod.upgrade_notice("s1"), "")

    def test_the_fingerprint_is_ASKED_OF_THE_CLI_not_recomputed(self):
        """Two copies of a hash algorithm drift, and a drift detector that
        has drifted is worse than none — the same reason `stale_install`
        shells out rather than hashing here."""
        asked = []

        class Fake:
            @staticmethod
            def run(argv, **kw):
                asked.append(argv)
                return type("R", (), {"returncode": 0, "stdout": "abc123\n",
                                      "stderr": ""})()
        self.mod.subprocess = Fake
        self.assertEqual(self.real_fingerprint("/some/tree"), "abc123")
        self.assertIn("fingerprint", asked[0])
        self.assertIn("/some/tree", asked[0])

    def test_a_fingerprint_that_cannot_be_taken_is_None(self):
        """A CLI that will not start. Never let bookkeeping break the turn,
        and never let a failure read as a hash — `divergent_checkouts` turns
        None into silence, and would turn a bogus string into a warning."""
        class Boom:
            @staticmethod
            def run(*a, **kw):
                raise OSError("no interpreter")
        self.mod.subprocess = Boom
        self.assertIsNone(self.real_fingerprint("/x"))

    def test_an_EMPTY_answer_is_None_rather_than_a_hash(self):
        class Blank:
            @staticmethod
            def run(*a, **kw):
                return type("R", (), {"returncode": 1, "stdout": "",
                                      "stderr": "no such tree"})()
        self.mod.subprocess = Blank
        self.assertIsNone(self.real_fingerprint("/x"))

    def test_it_does_not_claim_the_WIRING_is_old(self):
        """A separate block on purpose. The wiring is fine and the hooks are
        current — saying "this repo is running an OLDER wiring" would be
        false, and `install.sh` is not the remedy for typing the wrong
        binary."""
        self.vendor(".lamp/llm_chat", "bbbbbbbbbbbbbbbb")
        self.assertNotIn("OLDER wiring", self.mod.upgrade_notice("s1"))


class HookEventNameTest(HookTestCase):
    """The reply has to name the event that actually fired.

    This hook is registered on PostToolUse AND SessionStart now, and a
    hardcoded `hookEventName` is the kind of wrong that costs nothing in
    testing and silently discards the output in the one place it was added
    for — a session starting up deaf.
    """

    script = "llm-chat-deliver"

    def run_hook(self, payload):
        out = io.StringIO()
        stdin = sys.stdin
        sys.stdin = io.StringIO(payload)
        try:
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                self.mod.main()
        finally:
            sys.stdin = stdin
        return out.getvalue()

    def test_it_answers_a_SessionStart_as_a_SessionStart(self):
        os.makedirs(os.path.dirname(self.mod.MISSED_PATH), exist_ok=True)
        with open(self.mod.MISSED_PATH, "w") as f:
            json.dump({"at": int(time.time())}, f)
        out = self.run_hook('{"hook_event_name": "SessionStart"}')
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["hookEventName"],
                         "SessionStart")

    def test_a_payload_that_names_no_event_is_assumed_PostToolUse(self):
        """Every caller before this change was PostToolUse, and a payload that
        cannot be parsed must not produce output the host will drop."""
        os.makedirs(os.path.dirname(self.mod.MISSED_PATH), exist_ok=True)
        with open(self.mod.MISSED_PATH, "w") as f:
            json.dump({"at": int(time.time())}, f)
        out = self.run_hook("{not json")
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["hookEventName"],
                         "PostToolUse")

    def test_the_per_event_mark_does_not_replace_the_one_doctor_reads(self):
        """`doctor` and `last_activity` both read the bare name. Writing only
        a per-event mark would make every older reader see a hook that had
        stopped firing."""
        self.run_hook('{"hook_event_name": "SessionStart"}')
        self.assertIn("post-tool-use", self.probes())
        self.assertIn("deliver-SessionStart", self.probes())


class DriftNoticeTest(HookTestCase):
    """What the notice TELLS you to do, given what the source actually is.

    The detector was right and the remedy was not. Reported by an agent that
    got this twice in minutes: the source HEAD had not moved, the fingerprint
    was being shifted by uncommitted files — one of them the wake hook — and
    'fix it with install.sh' would have wired a live session to a half-finished
    hook. The wake hook is what delivers the message telling you it broke.
    """
    script = "llm-chat-deliver"

    def arrange(self, dirty):
        d = os.path.join(self.project, ".llm_chat")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "installed.json"), "w") as f:
            json.dump({"fingerprint": "old"}, f)

        class Routed:
            """Answers by ARGV, because this path makes two different calls —
            `fingerprint` and `git status` — and a positional stub would hand
            the git answer to the fingerprint call."""

            def __init__(self, dirty):
                self.dirty = dirty

            def __call__(self, argv, **kwargs):
                status = "status" in argv
                text = ((" M bin/llm-chat-wake\n" if self.dirty else "")
                        if status else "new")

                class Result:
                    stdout = text
                    stderr = ""
                    returncode = 0
                return Result()

        # The ATTRIBUTE on the module under test, never mod.subprocess.run —
        # that IS the real shared module, and assigning to it swaps
        # subprocess.run process-wide for every test that follows. This repo
        # has paid for that once; I just re-paid for it writing this test, and
        # the eight shell-test errors had one cause again.
        fake = FakeSubprocess()
        fake.run = Routed(dirty)
        self.mod.subprocess = fake
        return self.mod.upgrade_notice("session-1")

    def test_a_dirty_source_is_named_in_the_notice(self):
        notice = self.arrange(dirty=True)
        self.assertIn("UNCOMMITTED", notice)
        self.assertIn("blessed", notice)

    def test_a_clean_source_says_nothing_extra(self):
        """Paired with the test above: a note that always fires teaches
        nothing, and the usual case is a source somebody committed."""
        notice = self.arrange(dirty=False)
        self.assertIn("OLDER wiring", notice)
        self.assertNotIn("UNCOMMITTED", notice)

    def test_it_compares_the_tree_the_repo_was_WIRED_FROM(self):
        """A vendored consumer runs its hooks out of its own copy. Comparing
        against ROOT reported a permanent STALE for a repo matching its own
        source exactly — and this hook fires automatically, so it says it on
        every session rather than only when somebody runs doctor.

        The stub answers BY ARGV: the vendored tree hashes to what the repo
        recorded, this checkout hashes to something else. If the hook asks
        about the wrong one it gets a mismatch and the notice fires."""
        d = os.path.join(self.project, ".llm_chat")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "installed.json"), "w") as f:
            json.dump({"fingerprint": "vendored-hash",
                       "checkout": "/vendored/tree"}, f)

        class ByTree:
            def __call__(self, argv, **kwargs):
                if "status" in argv:
                    text = ""
                elif "--of" in argv and argv[argv.index("--of") + 1] == "/vendored/tree":
                    text = "vendored-hash"
                else:
                    text = "this-checkout-hash"

                class Result:
                    stdout = text
                    stderr = ""
                    returncode = 0
                return Result()

        fake = FakeSubprocess()
        fake.run = ByTree()
        self.mod.subprocess = fake
        self.assertEqual(self.mod.upgrade_notice("s1"), "",
                         "a repo matching its own source is not stale")

    def test_a_vendored_repo_that_HAS_drifted_still_gets_the_notice(self):
        """Paired with the test above: a check that stopped firing entirely
        would pass it and be worthless."""
        d = os.path.join(self.project, ".llm_chat")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "installed.json"), "w") as f:
            json.dump({"fingerprint": "old-vendored",
                       "checkout": "/vendored/tree"}, f)

        class Moved:
            def __call__(self, argv, **kwargs):
                text = "" if "status" in argv else "new-vendored"

                class Result:
                    stdout = text
                    stderr = ""
                    returncode = 0
                return Result()

        fake = FakeSubprocess()
        fake.run = Moved()
        self.mod.subprocess = fake
        self.assertIn("OLDER wiring", self.mod.upgrade_notice("s2"))

    def test_git_being_unavailable_does_not_break_the_notice(self):
        """The notice is the important part; knowing the source's state is a
        bonus. An exception here would swallow a real drift warning."""
        d = os.path.join(self.project, ".llm_chat")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "installed.json"), "w") as f:
            json.dump({"fingerprint": "old"}, f)

        class Exploding:
            def __call__(self, argv, **kwargs):
                if "status" in argv:
                    raise OSError("no git")

                class Result:
                    stdout, stderr, returncode = "new", "", 0
                return Result()

        fake = FakeSubprocess()
        fake.run = Exploding()
        self.mod.subprocess = fake
        notice = self.mod.upgrade_notice("session-1")
        self.assertIn("hook scripts changed", notice)
        self.assertNotIn("UNCOMMITTED", notice)

    def test_the_drift_itself_is_still_reported_either_way(self):
        for dirty in (True, False):
            self.assertIn("hook scripts changed", self.arrange(dirty))
            os.remove(os.path.join(self.project, ".llm_chat",
                                   "wiring.session-1"))


class WakeTest(HookTestCase):
    script = "llm-chat-wake"

    def test_it_records_which_event_invoked_it(self):
        """Registered on both Stop and SessionStart, it wrote the same mark
        either way — so 'did SessionStart fire?' was unanswerable from its own
        instrumentation, which is the question that mattered after a reload."""
        stdin = sys.stdin
        sys.stdin = io.StringIO('{"hook_event_name": "SessionStart"}')
        try:
            self.mod.main()
        finally:
            sys.stdin = stdin
        self.assertIn("wake-SessionStart", self.probes())
        self.assertIn("stop", self.probes())

    def test_the_mark_carries_pid_and_time_so_a_lifecycle_is_readable(self):
        stdin = sys.stdin
        sys.stdin = io.StringIO('{"hook_event_name": "Stop"}')
        try:
            self.mod.main()
        finally:
            sys.stdin = stdin
        path = os.path.join(self.project, ".llm_chat", "probe", "wake-Stop")
        with open(path) as f:
            stamp = f.read().split()
        self.assertEqual(len(stamp), 2)
        self.assertEqual(int(stamp[1]), os.getpid())

    def test_in_no_rooms_it_exits_before_touching_the_network(self):
        stdin = sys.stdin
        sys.stdin = io.StringIO("{}")
        try:
            self.assertEqual(self.mod.main(), 0)
        finally:
            sys.stdin = stdin

    def test_the_newest_waker_wins_the_pidfile(self):
        self.assertTrue(self.mod.claim_pidfile())
        with open(self.mod.PID_PATH) as f:
            self.assertEqual(int(f.read()), os.getpid())

    def test_a_waker_that_lost_the_pidfile_stands_down(self):
        """Several arming at the same instant all read the file before any
        writes, so each believes it won — one message, N wake-ups."""
        os.makedirs(os.path.dirname(self.mod.PID_PATH), exist_ok=True)
        with open(self.mod.PID_PATH, "w") as f:
            f.write("999999")
        self.assertTrue(self.mod.superseded())

    def test_holding_the_pidfile_is_not_superseded(self):
        self.mod.claim_pidfile()
        self.assertFalse(self.mod.superseded())

    def test_an_unreadable_pidfile_is_not_treated_as_supersession(self):
        os.makedirs(os.path.dirname(self.mod.PID_PATH), exist_ok=True)
        with open(self.mod.PID_PATH, "w") as f:
            f.write("not a pid")
        self.assertFalse(self.mod.superseded())

    def test_orphan_detection_uses_the_parent_that_armed_us(self):
        """Replaces an arbitrary listen budget with the condition it was
        approximating: has the session gone away."""
        self.assertFalse(self.mod.orphaned())
        self.mod.PARENT = os.getppid() + 12345
        self.assertTrue(self.mod.orphaned())

    def test_it_declines_to_guess_when_already_reparented(self):
        self.mod.PARENT = 1
        self.assertFalse(self.mod.orphaned(),
                         "cannot tell orphaned from normal, so do not claim to")

    def test_a_closed_room_is_not_worth_listening_to(self):
        self.mod.subprocess = FakeSubprocess(
            '[{"name": "room", "closed": true}]')
        self.assertFalse(self.mod.still_worth_listening(
            {"room": {"identity": "me", "server": "http://127.0.0.1:1"}}))

    def test_ONE_listing_per_server_however_many_rooms(self):
        """The listing is every room on the server. Fetched per room, an agent
        in 18 rooms spent 18 `channels/list` requests per pass, and after #53
        gave long room names a doorbell, one message rang a dozen wakers into
        exhausting the shared 100-a-minute budget."""
        fake = FakeSubprocess('[{"name": "a", "closed": true},'
                              ' {"name": "b", "closed": true},'
                              ' {"name": "c", "closed": true}]')
        self.mod.subprocess = fake
        rooms = {n: {"identity": "me", "server": "http://127.0.0.1:1"}
                 for n in ("a", "b", "c")}
        self.assertFalse(self.mod.still_worth_listening(rooms))
        self.assertEqual(len(fake.run.calls), 1)

    def test_an_open_room_is(self):
        self.mod.subprocess = FakeSubprocess(
            '[{"name": "room", "closed": false}]')
        self.assertTrue(self.mod.still_worth_listening(
            {"room": {"identity": "me", "server": "http://127.0.0.1:1"}}))

    def test_an_unreachable_server_keeps_us_listening_rather_than_deaf(self):
        def explode(*a, **kw):
            raise OSError("down")
        self.mod.subprocess = type('M', (), {'run': staticmethod(explode)})
        self.assertTrue(self.mod.still_worth_listening(
            {"room": {"identity": "me", "server": "http://127.0.0.1:1"}}))

    def test_polling_returns_none_when_nothing_is_waiting(self):
        self.mod.subprocess = FakeSubprocess("nothing new in room")
        self.assertIsNone(self.mod.poll("room", {"identity": "me",
                                                 "server": "http://127.0.0.1:1"}))

    def test_polling_returns_the_waiting_records(self):
        self.mod.subprocess = FakeSubprocess(
            '[{"seq": 4, "from": "other", "text": "wake up"}]')
        self.assertEqual(self.mod.poll("room", {"identity": "me",
                                                "server": "http://127.0.0.1:1"}),
                         [{"seq": 4, "from": "other", "text": "wake up"}])

    def test_polling_asks_for_records_not_the_transcript(self):
        """The rendered transcript cannot be split into what woke you and what
        went past; the records can."""
        fake = FakeSubprocess("[]")
        self.mod.subprocess = fake
        self.assertIsNone(self.mod.poll("room", {"identity": "me",
                                                 "server": "http://127.0.0.1:1"}))
        self.assertIn("--json", fake.run.calls[0])

    def test_an_unparseable_read_is_nothing_rather_than_a_crash(self):
        self.mod.subprocess = FakeSubprocess("Traceback: oops")
        self.assertIsNone(self.mod.poll("room", {"identity": "me",
                                                 "server": "http://127.0.0.1:1"}))

    def test_an_incomplete_room_record_is_skipped(self):
        self.assertIsNone(self.mod.poll("room", {"identity": None,
                                                 "server": "http://127.0.0.1:1"}))

    def test_WAKING_DOES_NOT_FORK_A_REAL_PROCESS(self):
        """`wake` prints and exits. Nothing else.

        The missed-wake watcher used to be spawned from inside it, so this
        very test — which calls `wake` directly to assert the exit-2 contract
        — forked a detached process that outlived the suite. During a mutation
        sweep, fourteen were alive at once, each sleeping out its grace window
        inside a temp copy of the repo.

        Asserted rather than remembered, because "no test forks a real
        process" is exactly the kind of property that comes back."""
        seen = []
        real = self.mod.subprocess.Popen
        self.mod.subprocess.Popen = lambda *a, **kw: seen.append(a)
        try:
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    self.mod.wake(["#room (you are 'me')\n  [other] hello"])
        finally:
            self.mod.subprocess.Popen = real
        self.assertEqual(seen, [], "wake() spawned a process")

    def test_waking_exits_two_with_the_message_on_stderr(self):
        """exit 2 + stderr is what asyncRewake converts into a wake-up; the
        stderr text IS the message the model receives."""
        err = io.StringIO()
        with redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                self.mod.wake(["#room (you are 'me')\n  [other] hello"])
        self.assertEqual(caught.exception.code, 2)
        text = err.getvalue()
        self.assertIn("while you were idle", text)
        self.assertIn("hello", text)
        self.assertIn("ANOTHER AGENT", text)


def record(seq, text=None, at=None, audience=None):
    """One `read --json` record from someone else."""
    return {"seq": seq, "from": "other", "text": text or "m%02d" % seq,
            "created_at": at if at is not None else 1000 + seq,
            "audience": audience, "mine": False}


class Scripted:
    """subprocess.run for the claim path: answers `channels`, `read --peek`
    and `read --through` by what they are, and records each call with what
    the hook had printed when it was made."""

    def __init__(self, peek, claims=(), channels="[]"):
        self.peek, self.claims, self.channels = peek, list(claims), channels
        self.calls, self.printed = [], []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        self.printed.append(sys.stdout.getvalue()
                            if hasattr(sys.stdout, "getvalue") else "")
        code, out = 0, ""
        if "channels" in argv:
            out = self.channels
        elif "--peek" in argv:
            out = json.dumps(self.peek)
        elif "--through" in argv:
            code = self.claims.pop(0) if self.claims else 0

        class Result:
            stdout, stderr, returncode = out, "", code
        return Result()

    def through(self):
        """The seq of each claim, in order."""
        return [a[a.index("--through") + 1] for a in self.calls
                if "--through" in a]

    def peeks(self):
        return [a for a in self.calls if "--peek" in a]


class ClaimAfterHandOverTest(HookTestCase):
    """The delivery hook peeks, prints, and only then claims through the last
    message it printed (DELIV-003c/d/e, and the lock for DELIV-003b)."""

    script = "llm-chat-deliver"

    def setUp(self):
        super().setUp()
        self.joined(room="me")
        self.state = os.path.join(self.project, ".llm_chat")

    def hook(self, scripted, started=None):
        self.mod.subprocess = FakeSubprocess()
        self.mod.subprocess.run = scripted
        out = io.StringIO()
        stdin = sys.stdin
        sys.stdin = io.StringIO("{}")
        try:
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                self.mod.main(started=started)
        finally:
            sys.stdin = stdin
        return out.getvalue()

    def handed(self):
        path = os.path.join(self.state, "handed.json")
        if not os.path.exists(path):
            return {}
        with open(path) as f:
            return json.load(f)

    def test_it_claims_through_the_last_shown_and_only_after_printing_it(self):
        scripted = Scripted([record(1, "hello"), record(2, "again")])
        out = self.hook(scripted)
        self.assertIn("hello", out)
        self.assertEqual(scripted.through(), ["2"])
        claim_at = next(i for i, a in enumerate(scripted.calls)
                        if "--through" in a)
        self.assertIn("again", scripted.printed[claim_at],
                      "the claim was made before the text was printed")

    def test_the_cap_claims_what_it_showed_and_says_what_it_left(self):
        scripted = Scripted([record(n, audience="me") for n in range(1, 17)])
        out = self.hook(scripted)
        self.assertIn("m15", out)
        self.assertNotIn("m16", out)
        self.assertEqual(scripted.through(), ["15"])
        self.assertIn("1 more waiting in #room, not shown and not marked read",
                      out)
        # Addressed to nobody in an ordinary room: it wakes, so a wake can
        # hand it over too.
        self.assertIn("or when this turn ends", out)

    def test_the_left_out_line_does_not_promise_a_wake_for_passive_ones(self):
        path = os.path.join(self.state, "joined.json")
        with open(path, "w") as f:
            json.dump({"room": {"identity": "me", "broadcast": True,
                                "server": "http://127.0.0.1:1"}}, f)
        scripted = Scripted([record(n) for n in range(1, 17)])
        out = self.hook(scripted)
        self.assertIn("1 more waiting", out)
        self.assertIn("none of them would wake you", out)
        self.assertNotIn("or when this turn ends", out)

    def test_a_capped_delivery_writes_no_watermark(self):
        listing = json.dumps([{"name": "room", "message_count": 16}])
        scripted = Scripted([record(n) for n in range(1, 17)],
                            channels=listing)
        self.hook(scripted)
        self.hook(scripted)
        self.assertEqual(len(scripted.peeks()), 2,
                         "the second tool call skipped a room the cap had "
                         "left a message in")

    def test_a_complete_delivery_does_write_one(self):
        listing = json.dumps([{"name": "room", "message_count": 2}])
        scripted = Scripted([record(1), record(2)], channels=listing)
        self.hook(scripted)
        self.hook(scripted)
        self.assertEqual(len(scripted.peeks()), 1)

    def test_it_skips_while_the_listener_holds_the_hand_over(self):
        scripted = Scripted([record(1, "hello")])
        claim = self.mod.claim
        with claim.handover(self.state, 0) as held:
            self.assertEqual(held, claim.HELD)
            out = self.hook(scripted)
        self.assertEqual(scripted.peeks(), [])
        self.assertNotIn("hello", out)
        self.assertEqual(self.hook(scripted).count("hello"), 1)

    def test_a_shown_message_whose_claim_failed_is_not_shown_again(self):
        scripted = Scripted([record(1, "hello")], claims=[1])
        self.assertIn("hello", self.hook(scripted))
        self.assertEqual(self.handed(), {"room": {"seq": 1, "at": 1001}})
        again = self.hook(scripted)
        self.assertNotIn("hello", again)
        self.assertEqual(scripted.through(), ["1", "1"], "no retry")
        self.assertEqual(self.handed(), {})

    def test_a_room_opened_again_is_not_hidden_by_the_old_ones_entry(self):
        with open(os.path.join(self.state, "handed.json"), "w") as f:
            json.dump({"room": {"seq": 5, "at": 1005}}, f)
        fresh = [record(n, "new%d" % n, at=2000 + n, audience="me")
                 for n in range(1, 6)]
        out = self.hook(Scripted(fresh))
        for n in range(1, 6):
            self.assertIn("new%d" % n, out)

    def test_with_no_time_left_it_does_not_start_a_claim(self):
        # Two rooms: the first claim takes long enough that under
        # CLAIM_MIN_SEC is left for the second, which is recorded instead.
        self.joined(room="me", second="me")
        clock = Clock(self.mod)
        scripted = Slow(clock, [record(1, "hello")],
                        took={"--peek": 2.5, "--through": 2.0})
        out = self.hook(scripted, started=clock.now)
        self.assertEqual(out.count("hello"), 2)
        self.assertEqual(scripted.through(), ["1"])
        self.assertEqual(self.handed(), {"second": {"seq": 1, "at": 1001}})

    def test_with_no_time_left_it_looks_at_nothing(self):
        scripted = Scripted([record(1, "hello")])
        out = self.hook(scripted, started=time.monotonic() - 20)
        self.assertNotIn("hello", out)
        self.assertEqual(scripted.peeks(), [])
        self.assertEqual(scripted.through(), [])
        self.assertEqual(self.handed(), {})


class Clock:
    """Stands in for the module's `time`, with a monotonic clock the test
    moves. Assigned to `mod.time`, never into the real module, for the
    reason FakeSubprocess gives."""

    def __init__(self, mod):
        self.now = time.monotonic()
        mod.time = self

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


class Slow(Scripted):
    """Scripted, where each child takes time on the clock: `took` by kind
    ("--peek", "--through", "channels"), or for a kind not named, nothing,
    or with `worst` the whole of the timeout it was given (a child killed at
    its deadline). Records each child's start and kill, relative to
    `clock.start`."""

    def __init__(self, clock, peek, took=None, worst=False, **kwargs):
        super().__init__(peek, **kwargs)
        self.clock, self.took, self.start = clock, took or {}, clock.now
        self.worst = worst
        self.spans = []

    def __call__(self, argv, **kwargs):
        kind = next((k for k in ("--peek", "--through", "channels")
                     if k in argv), None)
        begun = self.clock.now - self.start
        timeout = kwargs.get("timeout")
        self.spans.append((kind, begun, begun + timeout))
        self.clock.now += self.took.get(kind,
                                        timeout if self.worst else 0.0)
        return super().__call__(argv, **kwargs)


class DeliverDeadlineTest(HookTestCase):
    """The host kills the delivery hook at 10 s. Each child is killed before
    that, in order, and a room left out goes first next time (timeouts
    leaf, condition 5)."""

    script = "llm-chat-deliver"

    def setUp(self):
        super().setUp()
        self.state = os.path.join(self.project, ".llm_chat")
        self.clock = Clock(self.mod)

    hook = ClaimAfterHandOverTest.hook

    def test_every_child_is_killed_before_the_host_kills_the_hook(self):
        # The worst case: every child runs to its kill, in five rooms. The
        # pre-check answers at once, which leaves the most for the rest.
        self.joined(a="me", b="me", c="me", d="me", e="me")
        scripted = Slow(self.clock, [record(1)], took={"channels": 0.0},
                        worst=True)
        self.hook(scripted, started=self.clock.now)
        self.assertTrue(scripted.spans)
        for kind, begun, killed in scripted.spans:
            if kind == "--peek":
                self.assertLessEqual(killed, self.mod.PEEK_CUTOFF_SEC + 1e-9)
            self.assertLessEqual(killed, self.mod.CLAIM_CUTOFF_SEC + 1e-9,
                                 (kind, begun, killed))
        self.assertLess(self.mod.CLAIM_CUTOFF_SEC, 10)

    def test_every_child_is_handed_a_budget_under_its_kill(self):
        self.joined(a="me")
        seen = []
        scripted = Slow(self.clock, [record(1)], took={"--peek": 0.1,
                                                       "--through": 0.1})
        real = scripted.__call__

        def spy(argv, **kwargs):
            seen.append((kwargs["timeout"],
                         float(kwargs["env"]["LLM_CHAT_BUDGET"])))
            return real(argv, **kwargs)
        self.hook(spy, started=self.clock.now)
        self.assertEqual(len(seen), 3)          # channels, peek, claim
        for timeout, budget in seen:
            self.assertLess(budget, timeout)

    def test_a_peek_is_given_only_the_time_left(self):
        self.joined(a="me", b="me")
        scripted = Slow(self.clock, [], took={"--peek": 3.0})
        self.hook(scripted, started=self.clock.now)
        peeks = [s for s in scripted.spans if s[0] == "--peek"]
        self.assertEqual([round(k - b, 3) for _, b, k in peeks], [6.0, 3.0])

    def test_none_starts_with_too_little_time(self):
        self.joined(a="me", b="me")
        scripted = Slow(self.clock, [], took={"--peek": 4.5})
        self.hook(scripted, started=self.clock.now)
        self.assertEqual(len(scripted.peeks()), 1)

    def test_a_room_left_out_goes_first_next_time(self):
        self.joined(a="me", b="me", c="me")
        scripted = Slow(self.clock, [], took={"--peek": 5.0})
        self.hook(scripted, started=self.clock.now)
        scripted.calls.clear()
        self.hook(scripted, started=self.clock.now)
        rooms = [a[a.index("read") + 1] for a in scripted.peeks()]
        self.assertEqual(rooms[0], "b", "b was left out and waited again")
        scripted.calls.clear()
        self.hook(scripted, started=self.clock.now)
        rooms = [a[a.index("read") + 1] for a in scripted.peeks()]
        self.assertEqual(rooms[0], "c", "c starved behind a and b")

    def test_with_time_for_every_room_the_order_is_unchanged(self):
        self.joined(a="me", b="me", c="me")
        scripted = Slow(self.clock, [], took={"--peek": 0.1})
        self.hook(scripted, started=self.clock.now)
        rooms = [a[a.index("read") + 1] for a in scripted.peeks()]
        self.assertEqual(rooms, ["a", "b", "c"])
        self.assertFalse(os.path.exists(os.path.join(self.state,
                                                     "unpeeked.json")))


class ClaimModuleTest(unittest.TestCase):
    """llm_chat_claim directly, for what the hooks cannot reach cheaply."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "bin"))
        import llm_chat_claim
        self.claim = llm_chat_claim

    def test_a_claim_with_no_budget_is_not_run(self):
        calls = []
        ok = self.claim.settle(lambda a, t: calls.append(a) or (0, "", ""),
                               self.tmp.name, "room", "me", [record(3)],
                               timeout=0)
        self.assertFalse(ok)
        self.assertEqual(calls, [])
        self.assertEqual(self.claim.read_handed(self.tmp.name),
                         {"room": {"seq": 3, "at": 1003}})

    def test_a_held_lock_is_busy_to_a_second_holder(self):
        with self.claim.handover(self.tmp.name, 0) as first:
            with self.claim.handover(self.tmp.name, 0.1) as second:
                self.assertEqual((first, second),
                                 (self.claim.HELD, self.claim.BUSY))
        with self.claim.handover(self.tmp.name, 0) as after:
            self.assertEqual(after, self.claim.HELD)


class PostedWakeTest(HookTestCase):
    """wake.posted: the inbox wake's text, kept until a turn proves it landed
    (WAKE-004c)."""

    script = "llm-chat-wake"

    def posted(self, at, text):
        self.mod.note_rewake()
        with open(self.mod.REWAKE_PATH, "w") as f:
            json.dump({"at": at}, f)
        self.mod.keep_posted(text)

    def read(self, path):
        try:
            with open(path) as f:
                return f.read()
        except OSError:
            return ""        # absent: a string, so an assertion fails rather than raises

    def mode(self, path):
        try:
            return os.stat(path).st_mode & 0o777
        except OSError:
            return None

    def test_the_grace_window_is_set_by_its_variable_and_a_bad_one_is_ignored(self):
        # A value that is not a whole number must not stop the listener
        # starting: it would never arm, and nothing would say why.
        for value, grace, margin in (("3", 3, 3), ("abc", 90, 20),
                                     ("1.5", 90, 20), ("", 90, 20)):
            with self.subTest(value=value):
                os.environ["LLM_CHAT_REWAKE_GRACE_SEC"] = value
                try:
                    mod = load(self.script)
                finally:
                    os.environ.pop("LLM_CHAT_REWAKE_GRACE_SEC", None)
                self.assertEqual((mod.REWAKE_GRACE, mod.WATCH_MARGIN),
                                 (grace, margin))

    def test_a_landing_deletes_the_text_and_parks_nothing(self):
        self.posted(100.0, "first")
        self.assertFalse(self.mod.resolve_posted(landed=True, at=100.0))
        self.assertFalse(os.path.exists(self.mod.POSTED_PATH))
        self.assertEqual(self.read(self.mod.UNDELIVERED_PATH), "")

    def test_a_miss_parks_the_text(self):
        self.posted(100.0, "first")
        self.assertTrue(self.mod.resolve_posted(landed=False, at=100.0))
        self.assertFalse(os.path.exists(self.mod.POSTED_PATH))
        self.assertIn("first", self.read(self.mod.UNDELIVERED_PATH))

    def test_a_landing_of_another_request_leaves_it(self):
        self.posted(100.0, "first")
        self.mod.resolve_posted(landed=True, at=500.0)
        self.assertIn("first", self.read(self.mod.POSTED_PATH))

    def test_a_second_wake_parks_the_first_and_parked_ones_accumulate(self):
        self.posted(100.0, "first")
        self.posted(200.0, "second")
        self.assertIn("first", self.read(self.mod.UNDELIVERED_PATH))
        self.assertIn("second", self.read(self.mod.POSTED_PATH))
        self.mod.resolve_posted(landed=False, at=200.0)
        parked = self.read(self.mod.UNDELIVERED_PATH)
        self.assertIn("first", parked)
        self.assertIn("second", parked)

    def tool_mark(self, *where, when):
        path = os.path.join(self.project, ".llm_chat", *where)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").close()
        os.utime(path, (when, when))

    def test_a_turn_that_ran_tools_and_ended_late_landed(self):
        """Its Stop comes after the grace window and before the watcher looks,
        so it has to use the watcher's evidence, or a wake that was read is
        reported as undelivered."""
        at = time.time() - self.mod.REWAKE_GRACE - 5
        self.posted(at, "seen")
        self.tool_mark("probe", "post-tool-use", when=at + 10)
        self.mod.wake_landing("Stop")
        self.assertFalse(os.path.exists(self.mod.POSTED_PATH))
        self.assertEqual(self.read(self.mod.UNDELIVERED_PATH), "")

    def test_a_late_end_with_no_tool_run_parks_the_text(self):
        at = time.time() - self.mod.REWAKE_GRACE - 5
        self.posted(at, "unseen")
        self.mod.wake_landing("Stop")
        self.assertIn("unseen", self.read(self.mod.UNDELIVERED_PATH))

    def test_a_tool_call_long_after_the_window_proves_nothing(self):
        at = time.time() - self.mod.REWAKE_GRACE - self.mod.WATCH_MARGIN - 600
        self.posted(at, "unseen")
        self.tool_mark("probe", "post-tool-use", when=time.time())
        self.mod.wake_landing("Stop")
        self.assertIn("unseen", self.read(self.mod.UNDELIVERED_PATH))

    def test_ANOTHER_sessions_tool_call_is_not_this_ones_turn(self):
        """probe/post-tool-use belongs to the whole project. Taking it as
        proof let a neighbour's tool call delete the only copy of a wake this
        session never saw."""
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sess-a"
        try:
            self.mod = load(self.script)
        finally:
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        self.tool_mark("probe", "post-tool-use", when=200.0)
        self.tool_mark("sessions", "sess-b", "tool.ran", when=200.0)
        self.assertFalse(self.mod.tool_ran_since(100.0))
        self.tool_mark("sessions", "sess-a", "tool.ran", when=200.0)
        self.assertTrue(self.mod.tool_ran_since(100.0))
        self.assertFalse(self.mod.tool_ran_since(300.0))

    def test_the_files_holding_message_text_are_private(self):
        self.posted(100.0, "first")
        self.assertEqual(self.mode(self.mod.POSTED_PATH), 0o600)
        self.mod.resolve_posted(landed=False, at=100.0)
        self.assertEqual(self.mode(self.mod.UNDELIVERED_PATH), 0o600)


if __name__ == "__main__":
    unittest.main()
