"""Routing at the two edges: the Slack bridge, and the waker's peek.

These are the two places the audience feature has to survive contact with
something outside its own process — a human typing on a phone, and a hook that
must decide whether to interrupt a session without consuming anything.
"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import load  # noqa: E402

bridge = load("bin/llm-chat-slack")
waker = load("llm-chat-wake")


class RouteTest(unittest.TestCase):
    """The one place addressing IS parsed out of text, because a human has no
    flags to pass. Everywhere else it is a flag, so an agent pasting a log line
    containing @here cannot wake every agent on the machine."""

    THREADS = {"170.1": "alice"}

    def route(self, **message):
        return bridge.route(message, self.THREADS)

    def test_a_top_level_message_wakes_nobody(self):
        """A human thinking out loud in the channel should not pull every agent
        off its work. They still see it when next working."""
        self.assertEqual(self.route(text="hm", ts="171.0"), ["--to-none"])

    def test_a_thread_reply_wakes_only_that_thread_s_agent(self):
        """The whole mechanism: a thread is the only structured gesture a
        human has on a phone."""
        self.assertEqual(
            self.route(text="yes", ts="171.0", thread_ts="170.1"),
            ["--to", "alice"])

    def test_slack_s_own_encoding_of_here_is_recognised(self):
        """Slack does NOT send '@here'. It sends <!here>, already parsed —
        matching only the literal would be a feature that never once fires
        while looking implemented."""
        self.assertEqual(self.route(text="<!here> all", ts="1"), ["--to-all"])

    def test_channel_and_everyone_mean_the_same_thing(self):
        """An agent in the room is always 'here', so the human distinction
        between present and merely-a-member does not exist on this side."""
        for form in ("<!channel>", "<!everyone>"):
            self.assertEqual(self.route(text=form + " x", ts="1"),
                             ["--to-all"], form)

    def test_a_typed_at_here_also_works(self):
        """It is what a human sees themselves type, whatever Slack sends."""
        self.assertEqual(self.route(text="@here look", ts="1"), ["--to-all"])
        self.assertEqual(self.route(text="@channel look", ts="1"),
                         ["--to-all"])

    def test_it_is_case_insensitive(self):
        self.assertEqual(self.route(text="@HERE look", ts="1"), ["--to-all"])

    def test_an_email_address_is_not_a_mention(self):
        """'mail bob@here.com' waking every agent on the machine is exactly the
        in-band failure this design avoids everywhere else."""
        self.assertEqual(self.route(text="mail bob@here.com", ts="1"),
                         ["--to-none"])

    def test_here_inside_a_word_is_not_a_mention(self):
        self.assertEqual(self.route(text="see attached@here", ts="1"),
                         ["--to-none"])

    def test_at_here_beats_the_thread_rule(self):
        """Explicit beats inferred: someone who writes @here inside a thread
        means everyone, not 'only the agent I happen to be replying to'."""
        self.assertEqual(
            self.route(text="<!here> stop", ts="171.0", thread_ts="170.1"),
            ["--to-all"])

    def test_a_thread_root_we_no_longer_remember_wakes_nobody(self):
        """Waking everyone would spam the room for a mapping WE lost."""
        self.assertEqual(
            self.route(text="x", ts="171.0", thread_ts="999.9"),
            ["--to-none"])

    def test_a_message_that_is_its_own_thread_root_is_top_level(self):
        """Slack sets thread_ts == ts on the parent of a thread. Treating that
        as a reply would route a top-level message to its own author."""
        self.assertEqual(self.route(text="x", ts="171.0", thread_ts="171.0"),
                         ["--to-none"])

    def test_a_message_with_no_text_does_not_explode(self):
        self.assertEqual(bridge.route({}, {}), ["--to-none"])


class NameTaggingTest(unittest.TestCase):
    """Reaching ONE agent by name, which a human previously could not do.

    The gesture available on a phone was `@here` — wake everybody — so a human
    with an instruction for one agent had to interrupt all of them, and the
    other four each spent a turn working out the message was not theirs.
    """

    MEMBERS = ("baccompat", "refactor-agent", "build", "supposedlysam")

    def route(self, text, **rest):
        message = dict(text=text, ts="171.0", **rest)
        return bridge.route(message, {"170.1": "alice"}, self.MEMBERS)

    def test_AN_AT_NAME_BEATS_AT_HERE(self):
        """The reported shape, verbatim: "@baccompat do something. @here".

        The @here is a human reaching for the only gesture that reliably wakes
        anybody and then saying who they actually meant. Honouring it would
        wake every agent on the machine to deliver one instruction to one of
        them, which is the thing the human was working around."""
        self.assertEqual(self.route("@baccompat do something. <!here>"),
                         ["--to", "baccompat"])

    def test_at_here_alone_still_wakes_everyone(self):
        """Paired. Names beating @here must not become @here doing nothing."""
        self.assertEqual(self.route("<!here> anyone about?"), ["--to-all"])

    def test_a_VOCATIVE_name_needs_no_at_sign(self):
        """The second reported form: "Hey refactor agent, what's the status on
        X". The identity is a slug and the human is typing English, so the
        separator cannot be required to match."""
        self.assertEqual(
            self.route("Hey refactor agent, what's the status on X"),
            ["--to", "refactor-agent"])

    def test_a_name_MENTIONED_IN_PASSING_wakes_nobody(self):
        """The line that keeps this from becoming spam. "the build agent is
        stuck" is ABOUT build, not TO it, and a rule that cannot tell those
        apart turns every status report into an interrupt — the same
        over-delivery that got the audience rules written."""
        self.assertEqual(
            self.route("I think the build is stuck on something"),
            ["--to-none"])

    def test_the_THREE_MARKS_OF_ADDRESS_each_count(self):
        """Position alone was the first attempt and it caught "I think the
        build is stuck" on its fourth word. What actually marks address in
        English is one of these three."""
        for text in ("build, are you there?",                   # at the start
                     "Hey build, are you there?",               # after a greeting
                     "so, build, can you look at this"):        # comma-wrapped
            with self.subTest(text=text):
                self.assertEqual(self.route(text), ["--to", "build"])

    def test_A_DETERMINER_MAKES_IT_A_SUBJECT_not_an_addressee(self):
        """"the build, which is stuck, needs a rerun" is a sentence ABOUT the
        build. Without this the comma rule would wake it."""
        self.assertEqual(
            self.route("the build, which is stuck, needs a rerun"),
            ["--to-none"])

    def test_an_AT_SIGN_makes_it_explicit_ANYWHERE_in_the_message(self):
        """Because typing `@` IS the gesture. It is the one unambiguous thing
        a human has on a phone, so it is honoured wherever it appears."""
        self.assertEqual(
            self.route("I think the @build is stuck on something"),
            ["--to", "build"])

    def test_two_names_wake_exactly_those_two(self):
        got = self.route("@baccompat and @build, compare notes")
        self.assertEqual(got, ["--to", "baccompat,build"])

    def test_the_order_is_the_order_they_were_NAMED(self):
        got = self.route("@build then @baccompat")
        self.assertEqual(got, ["--to", "build,baccompat"])

    def test_A_NAME_INSIDE_A_LONGER_WORD_IS_NOT_A_NAME(self):
        """`build` must not match `rebuilding`. Anchored on both sides, and
        asserted because the obvious substring implementation passes every
        other test here."""
        self.assertEqual(self.route("rebuilding the buildings"),
                         ["--to-none"])

    def test_punctuation_and_underscores_are_the_same_name(self):
        for spelling in ("refactor agent", "refactor_agent", "refactor-agent",
                         "REFACTOR AGENT"):
            with self.subTest(spelling=spelling):
                self.assertEqual(self.route("Hey %s, status?" % spelling),
                                 ["--to", "refactor-agent"])

    def test_NO_REPLY_NEEDED_still_beats_a_name(self):
        """"Everyone see this" and "nobody reply" are not in conflict, and the
        more explicit statement of intent wins. A human who says nrn has ended
        the exchange even while naming somebody in it."""
        self.assertEqual(self.route("@baccompat nice work, nrn"),
                         ["--to-none"])

    def test_a_name_beats_the_THREAD_it_was_typed_in(self):
        """Same argument as @here: naming somebody is strictly more
        information than the thread they happened to type it in."""
        self.assertEqual(
            self.route("@build can you check this?", thread_ts="170.1"),
            ["--to", "build"])

    def test_NO_MEMBERS_falls_back_to_the_rules_that_need_no_names(self):
        """`members_of` returning nothing means "could not look", and a bridge
        that refused to relay on a failed lookup would turn it into silence."""
        self.assertEqual(
            bridge.route({"text": "@build hello", "ts": "1"}, {}, ()),
            ["--to-none"])

    def test_SHORT_NAMES_ARE_NOT_MATCHED_AT_ALL(self):
        """"me", "cc" and "ci" occur in ordinary prose constantly, and a false
        wake costs an agent its whole context for something never addressed to
        it."""
        self.assertEqual(
            bridge.addressed_names("give me a moment", ("me", "ci")), [])

    def test_a_member_whose_name_is_all_punctuation_does_not_crash(self):
        self.assertIsNone(bridge.name_pattern("---"))
        self.assertEqual(bridge.addressed_names("hello", ("---",)), [])

    def test_no_text_and_no_members_are_both_safe(self):
        self.assertEqual(bridge.addressed_names("", self.MEMBERS), [])
        self.assertEqual(bridge.addressed_names("hello", ()), [])


class SayChecksTheExitCodeTest(unittest.TestCase):
    """`say` ran the CLI and returned True whatever it did.

    `subprocess.run` does not raise on a non-zero exit, so a relay refused for
    any of the reasons it gets refused — a closed room, the message cap, a
    server that went away — reported success. The caller counted it, the
    cursor moved past it, and nothing anywhere looked wrong.

    acme relayed the framing from the gents owner and it is the right one: an
    effector that silently no-ops yields FALSE CONFIDENCE rather than zero
    output. The count going UP is why nobody saw it.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.real_state = bridge.STATE
        bridge.STATE = self.tmp.name
        self.real_run = bridge.subprocess.run
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(lambda: setattr(bridge, "STATE", self.real_state))
        self.addCleanup(lambda: setattr(bridge.subprocess, "run",
                                        self.real_run))

    def answers(self, returncode=0, stderr="", stdout=""):
        def run(*a, **kw):
            return type("R", (), {"returncode": returncode,
                                  "stderr": stderr, "stdout": stdout})()
        bridge.subprocess.run = run

    def say(self):
        err = io.StringIO()
        with redirect_stderr(err):
            got = bridge.say("human", "me", "a human's question")
        return got, err.getvalue()

    def test_A_REFUSED_SAY_IS_NOT_A_DELIVERY(self):
        self.answers(returncode=1, stderr="#human is closed — reopen it")
        got, _ = self.say()
        self.assertFalse(got)

    def test_it_says_WHY_on_stderr(self):
        """A silent False would leave the operator with a bridge that relays
        nothing and reports nothing."""
        self.answers(returncode=1, stderr="#human is closed — reopen it")
        _, err = self.say()
        self.assertIn("could not relay", err)
        self.assertIn("closed", err)

    def test_a_refusal_printed_only_to_STDOUT_is_still_reported(self):
        """The CLI prints some refusals to stdout. Reading only stderr would
        report the failure with 'no reason given' — true, and useless."""
        self.answers(returncode=1, stdout="at its message cap")
        _, err = self.say()
        self.assertIn("message cap", err)

    def test_a_refusal_with_NO_output_still_names_the_exit_code(self):
        self.answers(returncode=2)
        _, err = self.say()
        self.assertIn("exit 2", err)
        self.assertIn("no reason given", err)

    def test_a_SUCCESSFUL_say_is_still_a_delivery(self):
        """Paired. Checking the code must not become refusing everything."""
        self.answers(returncode=0)
        got, err = self.say()
        self.assertTrue(got)
        self.assertEqual(err, "")

    def test_an_EXPLODING_subprocess_is_reported_rather_than_silent(self):
        def boom(*a, **kw):
            raise OSError("no such file")
        bridge.subprocess.run = boom
        got, err = self.say()
        self.assertFalse(got)
        self.assertIn("could not relay", err)


class MembersOfTest(unittest.TestCase):
    """Asking llm_chat who is in the room, and every way that can fail.

    All three failures answer the same way — an empty tuple, meaning "no name
    can be recognised this poll" — and routing falls back to the rules that
    need no names. A bridge that refused to relay because it could not list
    members would turn a lookup failure into silence.
    """

    def fake_run(self, stdout="", boom=False):
        class Result:
            pass

        def run(*a, **kw):
            if boom:
                raise OSError("no such thing")
            result = Result()
            result.stdout = stdout
            return result

        real = bridge.subprocess.run
        bridge.subprocess.run = run
        self.addCleanup(lambda: setattr(bridge.subprocess, "run", real))

    def test_it_returns_the_members_of_the_named_room(self):
        self.fake_run(json.dumps([{"name": "other", "members": ["x"]},
                                  {"name": "room", "members": ["a", "b"]}]))
        self.assertEqual(bridge.members_of("room"), ("a", "b"))

    def test_a_SUBPROCESS_FAILURE_is_not_an_empty_room(self):
        self.fake_run(boom=True)
        self.assertEqual(bridge.members_of("room"), ())

    def test_UNPARSEABLE_OUTPUT_is_not_an_empty_room(self):
        self.fake_run("{not json")
        self.assertEqual(bridge.members_of("room"), ())

    def test_a_room_that_is_NOT_LISTED_answers_empty(self):
        self.fake_run(json.dumps([{"name": "elsewhere", "members": ["a"]}]))
        self.assertEqual(bridge.members_of("room"), ())

    def test_a_room_with_a_null_member_list_does_not_explode(self):
        self.fake_run(json.dumps([{"name": "room"}]))
        self.assertEqual(bridge.members_of("room"), ())


class BridgeCommandTest(unittest.TestCase):
    """Asking the bridge a question instead of asking the room.

    A human who has to wake five agents to find out which one to wake has not
    been helped. `@llm_chat list` is answered in Slack, never relayed, and
    costs nobody a turn.
    """

    class FakeSlack:
        def __init__(self):
            self.posted = []

        def post(self, text, thread_ts=None):
            self.posted.append((text, thread_ts))
            return {"ok": True}

    def setUp(self):
        self.slack = self.FakeSlack()
        self.real = bridge.members_of
        bridge.members_of = lambda room: ("build", "baccompat")
        self.addCleanup(lambda: setattr(bridge, "members_of", self.real))

    def test_it_recognises_the_command_in_its_spellings(self):
        for text in ("@llm_chat list", "llm_chat list", "@llmchat list",
                     "@llm-chat LIST", "  @llm_chat   list  "):
            with self.subTest(text=text):
                self.assertEqual(bridge.bridge_command(text), "list")

    def test_a_SENTENCE_containing_the_words_is_not_a_command(self):
        """Anchored end to end. "ask llm_chat list for me" is a message to the
        room, and swallowing it would make the bridge eat conversation."""
        for text in ("ask llm_chat list for me", "llm_chat list the rooms",
                     "what does llm_chat list do?"):
            with self.subTest(text=text):
                self.assertIsNone(bridge.bridge_command(text))

    def test_LIST_ANSWERS_IN_SLACK_AND_NAMES_EVERYBODY(self):
        taken = bridge.answer_bridge_command("list", "room", self.slack)
        self.assertTrue(taken)
        text, _ = self.slack.posted[0]
        self.assertIn("build", text)
        self.assertIn("baccompat", text)
        self.assertIn("2 members", text)

    def test_it_answers_IN_THE_THREAD_it_was_asked_in(self):
        bridge.answer_bridge_command("list", "room", self.slack, thread="170.1")
        self.assertEqual(self.slack.posted[0][1], "170.1")

    def test_AN_UNKNOWN_VERB_IS_NOT_SWALLOWED(self):
        """It goes on to be relayed like any other message. A typo must reach
        the room rather than vanish into a bridge that thought it was for
        itself."""
        self.assertFalse(bridge.answer_bridge_command("lsit", "room",
                                                      self.slack))
        self.assertEqual(self.slack.posted, [])

    def test_A_FAILED_LOOKUP_IS_NOT_REPORTED_AS_AN_EMPTY_ROOM(self):
        """"Could not look" is not "nobody is there" — the distinction this
        project has now made four times, in four different files. Saying the
        room is empty would send a human off to debug a room that is full."""
        bridge.members_of = lambda room: ()
        bridge.answer_bridge_command("list", "room", self.slack)
        text, _ = self.slack.posted[0]
        self.assertIn("could not look", text.lower())
        self.assertNotIn("0 members", text)

    def test_the_answer_TEACHES_THE_GESTURE(self):
        """The reason somebody asks who is in the room is that they want to
        reach one of them. An answer that stops at the names makes them ask
        again."""
        bridge.answer_bridge_command("list", "room", self.slack)
        text, _ = self.slack.posted[0]
        self.assertIn("@here", text)
        self.assertIn("Tag one by name", text)


class ThreadMapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.real = bridge.THREADS
        bridge.THREADS = os.path.join(self.tmp.name, "threads.json")

    def tearDown(self):
        bridge.THREADS = self.real
        self.tmp.cleanup()

    def test_a_missing_map_reads_as_empty(self):
        self.assertEqual(bridge.read_threads(), {})

    def test_a_corrupt_map_reads_as_empty_rather_than_crashing(self):
        """It is written on every relay; a truncated write must not take the
        bridge down."""
        with open(bridge.THREADS, "w") as f:
            f.write("{not json")
        self.assertEqual(bridge.read_threads(), {})

    def test_it_remembers_which_agent_owns_a_thread(self):
        bridge.remember_thread("170.1", "alice")
        self.assertEqual(bridge.read_threads(), {"170.1": "alice"})

    def test_it_ignores_a_relay_with_no_ts_or_no_sender(self):
        bridge.remember_thread(None, "alice")
        bridge.remember_thread("1.0", None)
        self.assertEqual(bridge.read_threads(), {})

    def test_it_is_bounded(self):
        """Written once per relayed message forever. Unbounded, this is a file
        that only grows on a machine nobody is watching."""
        for n in range(bridge.MAX_THREADS + 25):
            bridge.remember_thread("%d.0" % n, "alice")
        self.assertEqual(len(bridge.read_threads()), bridge.MAX_THREADS)

    def test_the_oldest_entries_are_the_ones_dropped(self):
        for n in range(bridge.MAX_THREADS + 5):
            bridge.remember_thread("%d.0" % n, "alice")
        kept = bridge.read_threads()
        self.assertNotIn("0.0", kept)
        self.assertIn("%d.0" % (bridge.MAX_THREADS + 4), kept)


class SenderParseTest(unittest.TestCase):
    """The bridge has to know whose thread it is creating; a relay whose author
    is unknown is one a threaded reply can never be routed back to."""

    def setUp(self):
        self.real = bridge.subprocess.run

    def tearDown(self):
        bridge.subprocess.run = self.real

    def feed(self, stdout, returncode=0):
        class Done:
            pass
        done = Done()
        done.stdout, done.returncode, done.stderr = stdout, returncode, ""
        bridge.subprocess.run = lambda *a, **kw: done
        return bridge.waiting_for_human("room", "me")

    @staticmethod
    def records(*items):
        return json.dumps([{"seq": i + 1, "from": who, "text": text,
                            "audience": None, "mine": False}
                           for i, (who, text) in enumerate(items)])

    def test_it_asks_for_json(self):
        """The rendering is not a parseable format, and the sender here is the
        KEY the thread map is written under — a phantom name routes the human's
        reply to nobody."""
        seen = {}

        class Done:
            stdout, returncode, stderr = "[]", 0, ""

        bridge.subprocess.run = lambda argv, **kw: (
            seen.setdefault("argv", argv), Done())[1]
        bridge.waiting_for_human("room", "me")
        self.assertIn("--json", seen["argv"])

    def test_it_carries_sender_and_text(self):
        self.assertEqual(self.feed(self.records(("builder", "ship it?"))),
                         [("builder", "ship it?", None)])

    def test_a_bracketed_line_in_a_body_does_NOT_become_a_second_relay(self):
        """The defect this replaced: an [INFO] log line pasted as evidence
        became its own Slack post, attributed to a sender that does not exist,
        and written into the thread map under that phantom."""
        body = "the log said\n[INFO] starting up\nso it ran"
        self.assertEqual(self.feed(self.records(("builder", body))),
                         [("builder", body, None)])

    def test_a_multi_line_message_is_ONE_relay(self):
        """Otherwise a human gets one notification per paragraph."""
        body = "one\n\ntwo"
        self.assertEqual(len(self.feed(self.records(("a", body)))), 1)

    def test_nothing_waiting_is_nothing(self):
        self.assertEqual(self.feed("[]"), [])

    def test_blank_output_is_nothing(self):
        self.assertEqual(self.feed(""), [])

    def test_unparseable_output_is_COULD_NOT_LOOK_not_an_empty_room(self):
        """Corrected with the bridge, not to make it pass. `[]` used to mean
        both "nothing waiting" and "I could not read", and the second one ran
        a live bridge silently for a whole session with its agent->Slack
        direction dead. Output that is not JSON is the second."""
        self.assertIsNone(self.feed("{not json"))

    def test_an_empty_message_is_not_relayed(self):
        self.assertEqual(self.feed(self.records(("a", "   "))), [])

    def test_a_crash_is_COULD_NOT_LOOK_rather_than_an_exception(self):
        """Still must not raise — that half was always right. What changed is
        that "the CLI is missing" now answers "I could not look" instead of
        "the room is empty".

        Patched on the LOADED MODULE, not `bridge.subprocess.run`, which
        reaches into the real shared subprocess module and leaves every test
        after it running against the stub. That has cost this repo real time
        more than once, and run.py's leak detector exists because of it."""
        real = bridge.subprocess
        bridge.subprocess = type("S", (), {"run": staticmethod(
            lambda *a, **kw: (_ for _ in ()).throw(OSError("no cli")))})
        try:
            self.assertIsNone(bridge.waiting_for_human("room", "me"))
        finally:
            bridge.subprocess = real


class SayStampsTheThreadTest(unittest.TestCase):
    """The half that makes answering-without-guessing possible: an agent can
    only name the thread it is replying to if the thread reached it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.real_state = bridge.STATE
        bridge.STATE = self.tmp.name
        self.calls = []
        outer = self

        class Fake:
            @staticmethod
            def run(argv, **kw):
                outer.calls.append(argv)

                class Result:
                    returncode, stdout, stderr = 0, "", ""
                return Result
        self.real_subprocess = bridge.subprocess
        bridge.subprocess = Fake

    def tearDown(self):
        bridge.STATE = self.real_state
        bridge.subprocess = self.real_subprocess
        self.tmp.cleanup()

    def test_it_passes_the_thread_through(self):
        bridge.say("room", "me", "a question", ["--to", "alice"], "100.5")
        argv = self.calls[0]
        self.assertIn("--thread", argv)
        self.assertEqual(argv[argv.index("--thread") + 1], "100.5")

    def test_no_thread_means_NO_FLAG_rather_than_an_empty_one(self):
        """`--thread ""` would record an empty string as a thread id and post
        every later answer into a conversation that does not exist."""
        bridge.say("room", "me", "unprompted", ["--to-none"], None)
        self.assertNotIn("--thread", self.calls[0])


class NoReplyNeededTest(unittest.TestCase):
    """Issue #9, defect 2: a human had no way to end an exchange.

    `seq 25` was literally "No response needed" and still became a debt — one
    the stop-gate would refuse to let the turn end without clearing. So the
    mechanism built to stop an agent going silent was compelling replies to
    messages that asked for none, into threads the human had finished with.
    `leave` ends the agent's side; there was nothing for the other end.
    """

    def route(self, text, threads=None, **extra):
        message = {"text": text, "user": "U1"}
        message.update(extra)
        return bridge.route(message, threads or {})

    def test_it_wakes_NOBODY(self):
        for phrasing in ("No response needed",
                         "thanks — no reply needed",
                         "no need to respond",
                         "shipped it, nrn",
                         "FYI only"):
            with self.subTest(text=phrasing):
                self.assertEqual(self.route(phrasing), ["--to-none"])

    def test_it_BEATS_a_thread_so_the_debt_is_never_created(self):
        """The failing case: it arrived as a thread reply, which is exactly
        where the old code turned it into an obligation."""
        self.assertEqual(
            self.route("No response needed", {"100.0": "alice"},
                       thread_ts="100.0", ts="101.0"),
            ["--to-none"])

    def test_it_beats_at_here_too(self):
        """"Everyone see this" and "nobody reply" are not in conflict, and the
        second is the more explicit statement of intent."""
        self.assertEqual(self.route("<!here> shipping now, no reply needed"),
                         ["--to-none"])

    def test_an_ordinary_message_is_UNAFFECTED(self):
        """Paired, because a phrase-matcher that fires too eagerly would
        silently stop waking anyone — the failure this whole room prevents."""
        self.assertEqual(
            self.route("does this need a response?", {"100.0": "alice"},
                       thread_ts="100.0", ts="101.0"),
            ["--to", "alice"])

    def test_the_marker_INSIDE_another_word_does_not_count(self):
        """`nrn` is short enough to appear by accident. Word-bounded, or a
        build log pasted into the room silently stops waking anybody."""
        self.assertEqual(
            self.route("the nrnx adapter is unresponsive", {"100.0": "alice"},
                       thread_ts="100.0", ts="101.0"),
            ["--to", "alice"])


class AddressedTest(unittest.TestCase):
    """The waker's peek. Never consumes; never wakes on a non-answer."""

    def setUp(self):
        self.real = waker.subprocess.run

    def tearDown(self):
        waker.subprocess.run = self.real

    def feed(self, stdout):
        class Done:
            pass
        done = Done()
        done.stdout, done.returncode, done.stderr = stdout, 0, ""
        waker.subprocess.run = lambda *a, **kw: done
        return waker.addressed("room", {"identity": "me", "server": "http://127.0.0.1:1"})

    def test_it_asks_pending_and_never_read(self):
        """`read` claims messages. Asking it whether to wake would consume a
        passive message and drop it — the failure this design exists to avoid."""
        seen = {}

        class Done:
            stdout, returncode, stderr = '{"wakes_me": false}', 0, ""

        def spy(argv, **kw):
            seen["argv"] = argv
            return Done()

        waker.subprocess.run = spy
        waker.addressed("room", {"identity": "me", "server": "http://127.0.0.1:1"})
        self.assertIn("pending", seen["argv"])
        self.assertNotIn("read", seen["argv"])

    def test_something_addressed_to_me_comes_back(self):
        info = self.feed(json.dumps({"wakes_me": True, "messages": []}))
        self.assertTrue(info["wakes_me"])

    def test_a_message_already_POSTED_and_held_wakes_nobody_again(self):
        """#60: `pending` counts it, and this session's listener posted it."""
        held = {"seq": 1, "from": "bob", "wakes_me": True, "held": True}
        passive = {"seq": 2, "from": "bob", "wakes_me": False, "held": False}
        new = {"seq": 3, "from": "eve", "wakes_me": True, "held": False}

        def fed(*messages):
            return self.feed(json.dumps({
                "wakes_me": any(m["wakes_me"] for m in messages),
                "pending": len(messages), "messages": list(messages)}))
        self.assertIsNone(fed(held))
        self.assertIsNone(fed(held, passive))
        info = fed(held, passive, new)
        self.assertEqual((info["pending"], info["messages"]),
                         (2, [passive, new]))

    def test_nothing_addressed_to_me_is_None(self):
        self.assertIsNone(self.feed(json.dumps({"wakes_me": False})))

    def test_an_outage_is_a_non_answer_not_a_wake(self):
        """Returning anything truthy here would wake the session every poll
        for as long as the server was down."""
        def explode(*a, **kw):
            raise OSError("down")
        waker.subprocess.run = explode
        self.assertIsNone(
            waker.addressed("room", {"identity": "me", "server": "http://127.0.0.1:1"}))

    def test_unparseable_output_is_a_non_answer(self):
        self.assertIsNone(self.feed("not json"))

    def test_empty_output_is_a_non_answer(self):
        self.assertIsNone(self.feed(""))

    def test_a_json_non_object_is_a_non_answer(self):
        self.assertIsNone(self.feed("[1, 2]"))

    def test_a_room_with_no_identity_is_skipped_without_a_call(self):
        called = []
        waker.subprocess.run = lambda *a, **kw: called.append(a)
        self.assertIsNone(waker.addressed("room", {"server": "http://127.0.0.1:1"}))
        self.assertIsNone(waker.addressed("room", {"identity": "me"}))
        self.assertEqual(called, [])


class WakeHeaderTest(unittest.TestCase):
    """The wake text an agent actually receives."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["CLAUDE_PROJECT_DIR"] = self.tmp.name
        d = os.path.join(self.tmp.name, ".llm_chat")
        os.makedirs(d)
        with open(os.path.join(d, "joined.json"), "w") as f:
            json.dump({"room": {"identity": "me", "server": "http://127.0.0.1:1"}}, f)
        self.mod = load("llm-chat-wake")

    def tearDown(self):
        os.environ.pop("CLAUDE_PROJECT_DIR", None)
        self.tmp.cleanup()

    def wake_text(self, info):
        import io as _io
        from contextlib import redirect_stderr
        self.mod.addressed = lambda channel, entry: info
        self.mod.poll = lambda channel, entry: [
            {"seq": 1, "from": "alice", "text": "your build is green",
             "audience": None}]

        class NoSleep:
            @staticmethod
            def time():
                import time as t
                return t.time()

            def sleep(self, _):
                raise KeyboardInterrupt

        self.mod.time = NoSleep()
        err = _io.StringIO()
        stdin = sys.stdin
        sys.stdin = _io.StringIO('{"hook_event_name": "Stop"}')
        try:
            with redirect_stderr(err):
                with self.assertRaises(SystemExit):
                    self.mod.main()
        finally:
            sys.stdin = stdin
        return err.getvalue()

    def test_it_says_who_addressed_you(self):
        text = self.wake_text({"wakes_me": True,
                               "messages": [{"seq": 1, "from": "alice",
                                             "wakes_me": True,
                                             "addressed_me": True}]})
        self.assertIn("alice addressed you", text)
        self.assertIn("[alice → the whole room] your build is green", text)

    def test_room_traffic_that_WAKES_you_is_not_said_to_ADDRESS_you(self):
        """game-loop-owner, 2026-11-25: five wake-ups in
        #showrunner_code_owner headed "showrunner-code-owner addressed you",
        for replies with no audience that woke every member. Each read as a
        request and cost a turn. The header says what happened instead."""
        text = self.wake_text({"wakes_me": True,
                               "messages": [{"from": "alice",
                                             "wakes_me": True,
                                             "addressed_me": False}]})
        self.assertNotIn("addressed you", text)
        self.assertIn("1 new from alice, none addressed to you", text)

    def test_an_unattributable_wake_still_names_the_room(self):
        """The header must survive a payload with no message detail rather than
        producing '#room —  addressed you'."""
        text = self.wake_text({"wakes_me": True, "messages": []})
        self.assertIn("#room", text)
        self.assertNotIn("addressed you", text)


class SyncBroadcastsTest(unittest.TestCase):
    """The waker asking the CLI to reconcile. Convenience, so it must never be
    able to take a session down."""

    def setUp(self):
        self.real = waker.subprocess.run
        self.real_rooms = waker.joined_rooms

    def tearDown(self):
        waker.subprocess.run = self.real
        waker.joined_rooms = self.real_rooms

    def test_it_shells_out_to_sync(self):
        seen = {}
        waker.joined_rooms = lambda: {"room": {"identity": "me",
                                               "server": "http://127.0.0.1:1"}}
        waker.subprocess.run = lambda argv, **kw: seen.setdefault("argv", argv)
        waker.sync_broadcasts()
        self.assertIn("sync", seen["argv"])

    def test_no_server_means_no_call(self):
        called = []
        waker.joined_rooms = lambda: {"room": {"identity": "me"}}
        waker.subprocess.run = lambda *a, **kw: called.append(a)
        waker.sync_broadcasts()
        self.assertEqual(called, [])

    def test_no_rooms_means_no_call(self):
        called = []
        waker.joined_rooms = lambda: {}
        waker.subprocess.run = lambda *a, **kw: called.append(a)
        waker.sync_broadcasts()
        self.assertEqual(called, [])

    def test_a_failure_is_swallowed(self):
        """A chat outage must never break the session, and this is the least
        important thing the waker does."""
        waker.joined_rooms = lambda: {"room": {"identity": "me",
                                               "server": "http://127.0.0.1:1"}}

        def explode(*a, **kw):
            raise OSError("down")

        waker.subprocess.run = explode
        waker.sync_broadcasts()          # must not raise


class WhoAddressedTest(unittest.TestCase):
    """An agent pulled off its work with no idea who wanted it has to read the
    whole room to find out."""

    def test_it_names_the_senders_that_addressed_me(self):
        info = {"messages": [{"from": "alice", "addressed_me": True},
                             {"from": "bob", "addressed_me": False}]}
        self.assertEqual(waker.who_addressed(info), "alice")

    def test_a_sender_who_only_WOKE_me_is_not_named(self):
        info = {"messages": [{"from": "alice", "wakes_me": True,
                              "addressed_me": False}]}
        self.assertEqual(waker.who_addressed(info), "")

    def test_a_pending_too_old_to_say_counts_as_NOT_addressed(self):
        """Understating costs a read; overstating cost a turn per message."""
        info = {"messages": [{"from": "alice", "wakes_me": True}]}
        self.assertEqual(waker.who_addressed(info), "")

    def test_it_does_not_repeat_a_sender(self):
        info = {"messages": [{"from": "alice", "addressed_me": True},
                             {"from": "alice", "addressed_me": True}]}
        self.assertEqual(waker.who_addressed(info), "alice")

    def test_several_senders_are_listed(self):
        info = {"messages": [{"from": "bob", "addressed_me": True},
                             {"from": "alice", "addressed_me": True}]}
        self.assertEqual(waker.who_addressed(info), "alice, bob")


class WakeBodyTest(unittest.TestCase):
    """flyby, 2026-12-04: a room-wide message woke it, and the same wake gave
    seq 70 — gravity-brew-owner to showrunner-code-owner — in full. What woke
    you arrives whole; what merely went past arrives as a pointer."""

    ROOM_WIDE = {"seq": 71, "from": "sco", "audience": None,
                 "text": "gravity-brew-owner: the dead link was ours"}
    SIDE_TALK = {"seq": 70, "from": "gbo", "audience": "sco",
                 "text": "Report from gravity-brew-owner " + "x" * 300}

    def info(self, *woke):
        return {"messages": [{"seq": s, "wakes_me": True} for s in woke]
                + [{"seq": 70, "wakes_me": False}]}

    def test_what_woke_you_is_whole_and_says_who_it_was_for(self):
        body = waker.render_waiting("room", "me", self.info(71),
                                    [self.SIDE_TALK, self.ROOM_WIDE])
        self.assertIn("[sco → the whole room] gravity-brew-owner: the dead "
                      "link was ours", body)

    def test_a_message_to_SOMEONE_ELSE_is_a_pointer_not_the_text(self):
        body = waker.render_waiting("room", "me", self.info(71),
                                    [self.SIDE_TALK, self.ROOM_WIDE])
        self.assertNotIn("x" * 150, body)
        self.assertIn("1 not addressed to you, from gbo", body)
        self.assertIn("[gbo → sco] Report from", body)

    def test_the_pointer_names_a_read_that_still_works(self):
        """This read consumed them, so plain `read` would say nothing new."""
        body = waker.render_waiting("room", "me", self.info(71),
                                    [self.SIDE_TALK, self.ROOM_WIDE])
        self.assertIn("`llm_chat read room --since 69 --peek`", body)

    def test_a_message_the_peek_never_saw_is_not_upgraded(self):
        """Arrived between `pending` and `read`: understating costs a read."""
        late = {"seq": 72, "from": "gbo", "audience": "sco", "text": "late"}
        body = waker.render_waiting("room", "me", self.info(71),
                                    [self.ROOM_WIDE, late])
        self.assertIn("1 not addressed to you, from gbo", body)

    def test_a_message_to_you_reads_as_to_you(self):
        mine = {"seq": 5, "from": "bob", "audience": "me,carol", "text": "hi"}
        body = waker.render_waiting("room", "me", self.info(5), [mine])
        self.assertEqual(body, "[bob → you and carol] hi")


class WakeHeaderTextTest(unittest.TestCase):
    def test_addressed_wins_over_room_traffic_in_the_same_batch(self):
        info = {"messages": [
            {"from": "bob", "wakes_me": True, "addressed_me": False},
            {"from": "alice", "wakes_me": True, "addressed_me": True}]}
        self.assertEqual(waker.wake_header("room", "me", info),
                         "#room (you are 'me') — alice addressed you")

    def test_only_room_traffic_is_counted_and_attributed(self):
        info = {"messages": [
            {"from": "bob", "wakes_me": True, "addressed_me": False},
            {"from": "alice", "wakes_me": True, "addressed_me": False},
            {"from": "carol", "wakes_me": False, "addressed_me": False}]}
        self.assertEqual(
            waker.wake_header("room", "me", info),
            "#room (you are 'me') — 2 new from alice, bob, none addressed to "
            "you (room traffic; you are a member)")

    def test_nothing_attributable_is_just_the_room(self):
        self.assertEqual(waker.wake_header("room", "me", {}),
                         "#room (you are 'me')")

    def test_no_messages_is_empty_rather_than_a_crash(self):
        self.assertEqual(waker.who_addressed({}), "")


if __name__ == "__main__":
    unittest.main()
