"""Who a message wakes.

Every message used to wake every idle member of an ordinary room, so a third
agent in a two-agent conversation was pulled off its own work at every turn.
This is the machinery that lets a sender narrow that, and lets a broadcast room
widen it for the one note that genuinely needs an answer.

The load-bearing property is NOT "the right people wake". It is that deciding
who wakes must not CONSUME anything: the waker and the delivery hook share one
server-side cursor, so reading in order to decide would take a passive message
off the cursor and drop it — the wallflower would never see it at all.
"""
import io
import json
import os
import socket
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import FakeServer, load  # noqa: E402

cli = load("llm_chat")


class SentinelTest(unittest.TestCase):
    """The two sentinels share a column with identities and must not collide."""

    def test_neither_sentinel_can_ever_be_a_real_identity(self):
        """Asserted, not trusted. A sentinel that IS a legal value is in-band
        signalling, and an agent called '*' would silently become 'everyone'."""
        self.assertFalse(cli.valid(cli.AUDIENCE_ALL))
        self.assertFalse(cli.valid(cli.AUDIENCE_NONE))

    def test_they_are_distinct(self):
        self.assertNotEqual(cli.AUDIENCE_ALL, cli.AUDIENCE_NONE)


class AbbreviationTest(unittest.TestCase):
    """`--to-a` must not silently mean `--to-all` (#23).

    argparse allows abbreviations by default, and this surface is the worst
    place for that: `--to`, `--to-all` and `--to-none` decide who gets
    interrupted and share a prefix, so `--to-a` and `--to-n` were opposite
    outcomes one keystroke apart, resolved silently. `audience_for` already
    refuses two audience flags TOGETHER because "silently preferring one
    leaves the sender holding a wrong belief about who they just woke" —
    abbreviation reintroduced exactly that one level lower, where that refusal
    cannot see it.

    Found through the mutation harness rather than by reading: the rename of
    `--peek` to `--peek-at` was never caught, because `--peek` parses as a
    prefix of `--peek-at`.
    """

    def parse(self, argv):
        parser = cli.build_parser()
        err = io.StringIO()
        with redirect_stderr(err):
            try:
                return None, parser.parse_args(argv)
            except SystemExit:
                return err.getvalue(), None

    def test_TO_A_DOES_NOT_MEAN_TO_ALL(self):
        message, args = self.parse(["say", "room", "hi", "--to-a"])
        self.assertIsNone(args, "--to-a was accepted")
        self.assertIn("--to-a", message)

    def test_TO_N_DOES_NOT_MEAN_TO_NONE(self):
        message, args = self.parse(["say", "room", "hi", "--to-n"])
        self.assertIsNone(args, "--to-n was accepted")

    def test_the_refusal_names_what_you_probably_meant(self):
        """Turning abbreviations off is only an improvement if the error says
        what you meant, or it has just moved the confusion. The bare argparse
        message is `unrecognized arguments: --to-a` and stops there."""
        message, _ = self.parse(["say", "room", "hi", "--to-a"])
        self.assertIn("--to-all", message)
        self.assertIn("abbreviations are OFF", message)

    def test_the_hint_reaches_flags_defined_on_SUBCOMMANDS(self):
        """`unrecognized arguments` is raised by the TOP-LEVEL parser — the
        subparser consumed what it recognised and handed the rest back — so a
        lookup over the top parser's own actions sees only `--server` and
        matches nothing. Measured: the refusal fired and the hint did not."""
        message, _ = self.parse(["read", "room", "--pe"])
        self.assertIn("--peek", message)

    def test_the_full_flags_still_work(self):
        """Paired, and the point of the whole change: refusing everything
        would pass every test above and break the tool."""
        _, args = self.parse(["say", "room", "hi", "--to-all"])
        self.assertTrue(args.to_all)
        _, args = self.parse(["say", "room", "hi", "--to-none"])
        self.assertTrue(args.to_none)

    def test_SUBPARSERS_get_it_too_not_just_the_top_level(self):
        """Every flag that matters lives on a subparser, so setting
        allow_abbrev on the root alone left `--to-a` still meaning
        `--to-all`. Measured that way before `Parser.__init__` carried the
        default — which is why it is on the CLASS rather than at each
        `add_parser` call, a list whose next entry is the one that forgets."""
        import argparse
        parser = cli.build_parser()
        subs = [a for a in parser._actions
                if isinstance(a, argparse._SubParsersAction)]
        self.assertTrue(subs, "the CLI has no subcommands")
        for name, sub in subs[0].choices.items():
            with self.subTest(verb=name):
                self.assertFalse(sub.allow_abbrev,
                                 "%s still abbreviates" % name)


class AudienceForTest(unittest.TestCase):
    def test_no_flags_lets_the_room_decide(self):
        self.assertIsNone(cli.audience_for(None, False, False))

    def test_to_all_and_to_none(self):
        self.assertEqual(cli.audience_for(None, True, False), cli.AUDIENCE_ALL)
        self.assertEqual(cli.audience_for(None, False, True), cli.AUDIENCE_NONE)

    def test_a_single_name(self):
        self.assertEqual(cli.audience_for("bob", False, False), "bob")

    def test_several_names_and_stray_whitespace(self):
        self.assertEqual(cli.audience_for(" bob , carol ", False, False),
                         "bob,carol")

    def test_refuses_two_flags_rather_than_picking_one(self):
        """Silently preferring one leaves the sender holding a wrong belief
        about who it just woke, which is the thing this feature exists to fix."""
        with self.assertRaises(SystemExit) as caught:
            cli.audience_for("bob", True, False)
        self.assertIn("pick one", str(caught.exception))

    def test_refuses_all_three(self):
        with self.assertRaises(SystemExit):
            cli.audience_for("bob", True, True)

    def test_refuses_to_with_no_names(self):
        with self.assertRaises(SystemExit) as caught:
            cli.audience_for(" , ", False, False)
        self.assertIn("no names", str(caught.exception))

    def test_refuses_an_invalid_identity(self):
        """Otherwise a name containing a comma or a space becomes two
        recipients, or one that can never match."""
        with self.assertRaises(SystemExit) as caught:
            cli.audience_for("not a name", False, False)
        self.assertIn("not a valid identity", str(caught.exception))

    def test_a_sentinel_passed_as_a_name_is_refused(self):
        """The collision guard, from the other direction: --to '*' must not be
        a back door to waking everyone."""
        with self.assertRaises(SystemExit):
            cli.audience_for(cli.AUDIENCE_ALL, False, False)


class WakesTest(unittest.TestCase):
    ORDINARY = {"broadcast": False}
    BROADCAST = {"broadcast": True}

    def test_an_unaddressed_message_wakes_everyone_in_an_ordinary_room(self):
        """The default is unchanged on purpose: if you are in a channel you
        should never NOT be notified of a reply. Narrowing is opt-in."""
        self.assertTrue(cli.wakes({"audience": None}, "bob", self.ORDINARY))

    def test_an_unaddressed_message_wakes_nobody_in_a_broadcast_room(self):
        self.assertFalse(cli.wakes({"audience": None}, "bob", self.BROADCAST))

    def test_to_all_wakes_even_in_a_broadcast_room(self):
        """The escape hatch. Without it the one note that genuinely needs an
        answer is the one thing a broadcast room cannot deliver."""
        self.assertTrue(cli.wakes({"audience": cli.AUDIENCE_ALL}, "bob",
                                  self.BROADCAST))

    def test_to_none_wakes_nobody_even_in_an_ordinary_room(self):
        self.assertFalse(cli.wakes({"audience": cli.AUDIENCE_NONE}, "bob",
                                   self.ORDINARY))

    def test_a_named_recipient_wakes(self):
        self.assertTrue(cli.wakes({"audience": "bob,carol"}, "bob",
                                  self.ORDINARY))

    def test_everyone_else_does_not(self):
        self.assertFalse(cli.wakes({"audience": "bob,carol"}, "dave",
                                   self.ORDINARY))

    def test_a_named_recipient_wakes_inside_a_broadcast_room(self):
        """The whole reason the waker no longer skips broadcast rooms."""
        self.assertTrue(cli.wakes({"audience": "bob"}, "bob", self.BROADCAST))

    def test_a_name_is_matched_whole_not_by_prefix(self):
        """'bob' must not be woken by a message addressed to 'bobby'."""
        self.assertFalse(cli.wakes({"audience": "bobby"}, "bob",
                                   self.ORDINARY))


class DescribeTest(unittest.TestCase):
    def test_nothing_to_say_when_the_room_decides(self):
        self.assertEqual(cli.describe_audience(None), "")

    def test_the_sentinels_read_as_words(self):
        self.assertEqual(cli.describe_audience(cli.AUDIENCE_ALL), "everyone")
        self.assertEqual(cli.describe_audience(cli.AUDIENCE_NONE), "nobody")

    def test_it_says_you_when_you_are_the_recipient(self):
        """An agent scanning a transcript needs 'answer this' to be visually
        different from 'this went past you'."""
        self.assertEqual(cli.describe_audience("bob", "bob"), "you")

    def test_it_names_the_others_alongside_you(self):
        self.assertEqual(cli.describe_audience("bob,carol", "bob"),
                         "you and carol")

    def test_it_names_them_plainly_when_you_are_not_included(self):
        self.assertEqual(cli.describe_audience("bob,carol", "dave"),
                         "bob, carol")


class RepeatedToTest(unittest.TestCase):
    """`--to a --to b` addresses BOTH. argparse's default kept only the last.

    Reported by game_loop's owner against a message of their own: they wrote
    `--to auditor --to owner`, and the person who had filed the report they
    were answering was the one person not woken. The name was accepted,
    discarded, and never mentioned — and `say` then printed `wakes owner`,
    true about a narrower set than the sender had named.

    The README states the rule this broke, about the neighbouring case: "a
    mention that silently no-ops is the worst failure available here: the
    sender believes it delivered and waits for an answer that was never going
    to come."
    """

    def to(self, *argv):
        return cli.build_parser().parse_args(
            ["say", "room", "hi"] + list(argv)).to

    def test_REPEATING_THE_FLAG_ADDS_rather_than_replaces(self):
        self.assertEqual(self.to("--to", "auditor", "--to", "owner"),
                         "auditor,owner")

    def test_the_comma_form_is_unchanged(self):
        """The documented spelling must keep working exactly as before — this
        fix is not allowed to buy its correctness by moving everyone else."""
        self.assertEqual(self.to("--to", "a,b"), "a,b")

    def test_the_two_forms_MIX(self):
        self.assertEqual(self.to("--to", "a,b", "--to", "c"), "a,b,c")

    def test_a_name_given_twice_is_carried_once(self):
        """Nobody is woken twice by one message, and the audience string does
        not grow a duplicate that every reader then has to de-duplicate."""
        self.assertEqual(self.to("--to", "a,b", "--to", "b"), "a,b")
        self.assertEqual(self.to("--to", "a", "--to", "a"), "a")

    def test_ORDER_IS_PRESERVED(self):
        """The audience is rendered to the sender, so a stable order means the
        line they read matches the order they typed."""
        self.assertEqual(self.to("--to", "z", "--to", "a"), "z,a")

    def test_whitespace_around_names_is_dropped(self):
        """`--to ' a , b '` is what a human types on a phone-sized keyboard,
        and a leading space would make the name match nothing."""
        self.assertEqual(self.to("--to", " a , b "), "a,b")

    def test_no_flag_at_all_is_still_None(self):
        """None is the sentinel for 'wake the room's default audience'. An
        empty string would be a different audience entirely."""
        self.assertIsNone(self.to())

    def test_every_name_reaches_the_recipient_check(self):
        """The refusal for a name that is not in the room has to see ALL of
        them. Under the old behaviour it could only ever have judged the last
        one, so a typo in the first name was accepted twice over: dropped,
        and then not refused."""
        names = self.to("--to", "ghost", "--to", "real")
        self.assertIn("ghost", names.split(","))
        self.assertIn("real", names.split(","))


class RepeatedFileTest(unittest.TestCase):
    """`--file a --file b` is refused. The dropped value is the MESSAGE.

    Not a new rule: `message_text` already refuses a positional message beside
    `--file` — "otherwise you cannot know which one was sent" — and two
    `--file`s are the same wrong belief with the same cost. argparse resolved
    it to the last one.

    Found by applying game_loop's owner's rule after they reported the `--to`
    drop: AFTER YOU FIX THE PRODUCER YOU MEASURED, MEASURE THE ONES YOU DID
    NOT. Twelve options in this parser keep only the last value when repeated;
    ten are selectors where nothing a caller can be surprised by is lost, and
    they are deliberately unchanged — one logged failure, not twelve.
    """

    def parse(self, *argv):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            try:
                return cli.build_parser().parse_args(list(argv)), ""
            except SystemExit:
                return None, stderr.getvalue()

    def test_ONE_file_is_unaffected(self):
        args, _ = self.parse("say", "room", "--file", "a.txt")
        self.assertEqual(args.file, "a.txt")

    def test_TWO_files_are_refused_not_resolved(self):
        args, why = self.parse("say", "room", "--file", "a", "--file", "b")
        self.assertIsNone(args, "the second --file was silently accepted")
        self.assertIn("given twice", why)

    def test_the_refusal_says_WHY_it_is_not_resolved(self):
        """A refusal that does not say what was at stake reads as pedantry,
        and the next person routes around it."""
        _, why = self.parse("say", "room", "--file", "a", "--file", "b")
        self.assertIn("MESSAGE", why)
        self.assertIn("did not choose", why)

    def test_it_covers_BRIEFING_too_not_just_say(self):
        """Both verbs take a `--file` whose contents are stored and read by
        other agents. Fixing only the one that was reported is how a rule
        ends up applying to the case somebody happened to hit."""
        args, why = self.parse("briefing", "room", "--file", "a", "--file", "b")
        self.assertIsNone(args)
        self.assertIn("given twice", why)

    def test_the_SELECTORS_are_deliberately_left_alone(self):
        """The decision, asserted so it is visible rather than assumed.

        `--as`, `--server` and the rest still keep the last value, because
        repeating them loses nothing a caller can be surprised by — you can
        only speak as one identity or talk to one server. No gate without a
        logged failure; there is one here, not twelve. If that stops being
        true, this test is where the reasoning is written down.
        """
        args, _ = self.parse("say", "room", "hi", "--as", "a", "--as", "b")
        self.assertEqual(args.identity, "b")


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer()
        self.real = cli.call
        cli.call = self.server.call
        # A THROWAWAY PROJECT. `do_say` writes a room hint and `do_read` takes
        # the read lock, both as FILES — so without this they land in whatever
        # repo the suite is run from, under the live session id inherited from
        # the environment. It never showed here because `.llm_chat/hint.room`
        # and that lock already exist on any machine that has used llm_chat;
        # the first cold-clone run reported the suite modifying the repo it
        # tests.
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["CLAUDE_PROJECT_DIR"] = self.tmp.name
        self.chan = self.server.channel("room")
        for who in ("alice", "bob", "carol"):
            self.server.membership("room", who)

        # THE HOST IS NOT ASKED IN A UNIT TEST. `say` now consults
        # live_identities() so it can tell a wake from a message left for
        # somebody who is gone (#19), and the unstubbed version shells out to
        # `claude agents --json` — which would make every assertion in this
        # file depend on which sessions happen to be running on the machine,
        # and bob and carol are never among them. The default stub says
        # everyone in the room is alive because that is the ordinary case; the
        # tests that care about death say so explicitly.
        self.real_live = cli.live_identities
        self.alive({who: [{"sessionId": who}] for who in
                    ("alice", "bob", "carol")})

    def alive(self, live):
        cli.live_identities = lambda: live

    def tearDown(self):
        cli.call = self.real
        cli.live_identities = self.real_live
        os.environ.pop("CLAUDE_PROJECT_DIR", None)
        self.tmp.cleanup()

    def say(self, text, identity="alice", audience=None):
        out = io.StringIO()
        with redirect_stdout(out):
            cli.do_say("srv", "room", identity, text, audience)
        return out.getvalue()


class RecipientTest(ServerTest):
    def test_a_member_is_accepted(self):
        cli.check_recipients("srv", "room", "bob")

    def test_the_sentinels_are_not_looked_up_as_names(self):
        cli.check_recipients("srv", "room", cli.AUDIENCE_ALL)
        cli.check_recipients("srv", "room", cli.AUDIENCE_NONE)
        cli.check_recipients("srv", "room", None)

    def test_a_non_member_is_refused(self):
        """A mention that silently no-ops is the worst failure available here:
        the sender believes it delivered and waits, the recipient is never
        woken, and nothing reports a problem."""
        with self.assertRaises(SystemExit) as caught:
            cli.check_recipients("srv", "room", "dave")
        self.assertIn("dave", str(caught.exception))

    def test_the_refusal_lists_who_IS_in_the_room(self):
        """So the fix is one read rather than a second guess."""
        with self.assertRaises(SystemExit) as caught:
            cli.check_recipients("srv", "room", "dave")
        self.assertIn("alice", str(caught.exception))

    def test_the_refusal_says_nothing_was_sent(self):
        with self.assertRaises(SystemExit) as caught:
            cli.check_recipients("srv", "room", "dave")
        self.assertIn("Nothing sent", str(caught.exception))

    def test_one_bad_name_among_good_ones_refuses_the_whole_send(self):
        with self.assertRaises(SystemExit):
            cli.check_recipients("srv", "room", "bob,dave")

    def test_nothing_is_written_when_a_recipient_is_unknown(self):
        with self.assertRaises(SystemExit):
            self.say("hello", audience="dave")

    def test_a_departed_member_is_refused(self):
        """`leave` sets done; it does not delete the membership row. A
        name-only check would call carol a valid recipient forever."""
        self.server.get_membership("room", "carol")["done"] = 1
        with self.assertRaises(SystemExit) as caught:
            cli.check_recipients("srv", "room", "carol")
        message = str(caught.exception)
        self.assertIn("carol", message)
        self.assertIn("left", message)
        self.assertIn("Nothing sent", message)

    def test_a_departed_member_is_distinguished_from_a_non_member(self):
        """Two different failures need two different remedies: rejoin vs.
        address someone who was never here at all."""
        self.server.get_membership("room", "carol")["done"] = 1
        with self.assertRaises(SystemExit) as gone:
            cli.check_recipients("srv", "room", "carol")
        with self.assertRaises(SystemExit) as missing:
            cli.check_recipients("srv", "room", "dave")
        self.assertNotEqual(str(gone.exception), str(missing.exception))

    def test_a_departed_member_the_refusal_names_who_is_still_here(self):
        self.server.get_membership("room", "carol")["done"] = 1
        with self.assertRaises(SystemExit) as caught:
            cli.check_recipients("srv", "room", "carol")
        message = str(caught.exception)
        self.assertIn("alice", message)
        self.assertIn("bob", message)
        self.assertNotIn("still here: carol", message)
        self.assertEqual(self.server.tables.get("messages", []), [])


class EchoTest(ServerTest):
    """`say` echoes what it STORED, on the success path.

    It reported routing, cost and a sequence number and not one byte of the
    text — so a shell-mangled message and an intact one printed identically,
    and the send genuinely succeeded, so there was no error to notice.

    llms.txt has carried the incident for weeks: an agent found it only by
    re-reading its own message with `--all` after noticing a sentence had lost
    its subject. The same paragraph says `--file` "cannot remove it for a
    caller who does not use it". The design knew the gap and knew the remedy
    was caller-dependent, and the success path still said nothing.

    gameloop's general form, from the identical shape in a different verb: a
    verb that echoes its input on FAILURE but not on success has its blind
    spot exactly where a corrupted input becomes a believed result.
    """

    def test_THE_STORED_TEXT_IS_ECHOED(self):
        out = self.say("the sentence that was actually stored")
        self.assertIn("the sentence that was actually stored", out)

    def test_the_length_is_reported_too(self):
        """The first line would not show a truncation that keeps it intact;
        the count does, and costs four characters."""
        self.assertIn("(37 chars)", self.say("x" * 37))

    def test_two_messages_differing_only_in_the_BODY_print_differently(self):
        """The property, stated as the thing that failed. Routing, cost and
        seq are identical for a mangled message and an intact one — that is
        precisely why the old output could not tell them apart."""
        intact = self.say("the check fires when nothing went wrong")
        mangled = self.say("the check  fires when nothing went wrong")
        self.assertNotEqual(intact, mangled)

    def test_only_the_FIRST_line_is_echoed(self):
        """These rooms cost context and this is the sender's own output. One
        line is what catches the reported incident; the whole body would
        double every send."""
        out = self.say("first line here\nsecond line must not appear")
        self.assertIn("first line here", out)
        self.assertNotIn("second line must not appear", out)

    def test_a_long_first_line_is_truncated_rather_than_dropped(self):
        """Dropped, a long opening sentence would leave exactly the messages
        most worth checking with nothing echoed at all."""
        out = self.say("y" * 200)
        self.assertIn("y" * 40, out)
        self.assertIn("…", out)

    def test_an_empty_message_does_not_print_an_empty_stored_line(self):
        """Nothing was stored worth showing, and a blank `stored:` reads as a
        message that vanished."""
        out = self.say("   ")
        self.assertNotIn("stored:", out)

    def test_the_routing_line_still_says_everything_it_did(self):
        """Added to, not replaced. The blast radius is why this output exists
        and the echo must not have cost it."""
        out = self.say("hi")
        self.assertIn("sent #", out)
        self.assertIn("wakes", out)


class StoreTest(ServerTest):
    def test_the_audience_is_persisted(self):
        self.say("hi", audience="bob")
        self.assertEqual(self.server.tables["messages"][0]["audience"], "bob")

    def test_an_unaddressed_message_stores_null(self):
        """NULL means 'the room decides' and must stay distinguishable from
        the sentinels — storing '*' here would silently make broadcast rooms
        wake everyone."""
        self.say("hi")
        self.assertIsNone(self.server.tables["messages"][0]["audience"])

    def test_it_reports_who_was_actually_LISTENING(self):
        """Woken and reachable-right-now are different facts. A member with no
        waker is still woken in the audience sense — it just picks the message
        up later — so the send says how many doorbells actually rang."""
        real = cli.ring
        cli.ring = lambda channel, who, server=None: who == "bob"
        try:
            out = self.say("hi")
        finally:
            cli.ring = real
        self.assertIn("rang 1 listening now: bob", out)

    def test_it_says_nothing_about_ringing_when_nobody_is_listening(self):
        """The common case. A line reporting zero would be noise on every
        message sent while the other agents are working."""
        real = cli.ring
        cli.ring = lambda channel, who, server=None: False
        try:
            out = self.say("hi")
        finally:
            cli.ring = real
        self.assertNotIn("rang", out)

    def test_the_sender_is_told_who_it_woke(self):
        """An agent that cannot see who it just interrupted cannot learn to
        interrupt fewer people."""
        self.assertIn("wakes bob, carol", self.say("hi"))

    def test_the_sender_is_told_who_it_only_reached_passively(self):
        out = self.say("hi", audience="bob")
        self.assertIn("wakes bob", out)
        self.assertIn("passive for carol", out)

    def test_waking_nobody_says_so_and_says_they_still_see_it(self):
        """'wakes nobody' alone reads as 'went nowhere'."""
        out = self.say("hi", audience=cli.AUDIENCE_NONE)
        self.assertIn("wakes nobody", out)
        self.assertIn("when next working", out)

    def test_a_message_to_a_dead_identity_is_not_reported_as_a_wake(self):
        """#19: an orchestrator nudged one agent three times over an hour
        because `say --to` said "wakes lead-ml" for a session that had ended
        four days earlier. The message is still worth leaving — it just must
        not be worded like a delivery that reached somebody."""
        self.alive({"alice": [{}], "carol": [{}]})
        out = self.say("hi", audience="bob")
        self.assertIn("LEFT FOR bob", out)
        self.assertNotIn("wakes bob", out)

    def test_a_dead_addressee_is_worded_differently_from_a_live_one(self):
        """The two states have to be told apart from the line alone. Asserting
        the dead wording in isolation would pass a version that printed it for
        everybody."""
        self.alive({"alice": [{}], "bob": [{}], "carol": [{}]})
        living = self.say("hi", audience="bob")
        self.alive({"alice": [{}], "carol": [{}]})
        dead = self.say("hi", audience="bob")
        self.assertNotEqual(living, dead)
        self.assertIn("wakes bob", living)
        self.assertNotIn("LEFT FOR", living)

    def test_the_live_ones_are_still_reported_as_woken(self):
        """A room with one dead member must not lose the fact that the others
        were genuinely interrupted."""
        self.alive({"alice": [{}], "carol": [{}]})
        out = self.say("hi", audience="bob,carol")
        self.assertIn("wakes carol", out)
        self.assertIn("LEFT FOR bob", out)

    def test_an_unaskable_host_does_not_become_a_liveness_claim(self):
        """None means "could not look", and turning that into "nobody is
        alive" would invent in the same direction the bug ran, just louder."""
        self.alive(None)
        out = self.say("hi", audience="bob")
        self.assertIn("wakes bob", out)
        self.assertNotIn("LEFT FOR", out)

    def test_a_dead_addressee_says_nobody_was_woken(self):
        """The sender's next action turns on this. "LEFT FOR bob" alone still
        reads as delivery to somebody who is merely busy."""
        self.alive({"alice": [{}]})
        out = self.say("hi", audience="bob")
        self.assertIn("no live session", out)

    def test_the_message_is_still_stored_for_a_dead_addressee(self):
        """Not a refusal. Leaving a note for an agent that will resume is most
        of the point of a transcript."""
        self.alive({"alice": [{}]})
        self.say("hi", audience="bob")
        self.assertEqual(self.server.tables["messages"][0]["audience"], "bob")

    # ── #57: a listener the host does not know about ──────────────────────

    def rung(self, *who):
        """Stub `ring` so exactly `who` answer, as a Codex listener would:
        its bell is held, and the host's list of Claude sessions omits it."""
        real = cli.ring
        cli.ring = lambda channel, m, server=None: m in who
        self.addCleanup(lambda: setattr(cli, "ring", real))

    def test_a_RUNG_member_is_not_reported_as_having_no_live_session(self):
        """#57, the contradiction itself: one send printed "LEFT FOR bob — no
        live session, so nobody was woken" AND "rang 1 listening now: bob",
        because the first line asked the host's list of Claude sessions and
        the second asked bob's listener. The listener is the direct evidence."""
        self.alive({"alice": [{}]})
        self.rung("bob")
        out = self.say("hi", audience="bob")
        self.assertIn("rang 1 listening now: bob", out)
        self.assertNotIn("LEFT FOR", out)
        self.assertNotIn("no live session", out)
        self.assertIn("wakes bob", self.reach_line(out))

    def test_an_UNRUNG_member_with_no_session_is_still_LEFT_FOR(self):
        """The pair. Evidence moves only the name it is about; a version that
        dropped LEFT FOR altogether would pass the test above."""
        self.alive({"alice": [{}]})
        self.rung("carol")
        out = self.say("hi", audience="bob,carol")
        self.assertIn("LEFT FOR bob —", out)
        self.assertIn("wakes carol", self.reach_line(out))

    def test_a_rung_member_the_host_lists_WITHOUT_A_PROCESS_wakes(self):
        """CANNOT TELL is about the host's row. A listener that answered has
        settled it, so the line does not still say nobody can tell."""
        self.alive({"alice": [{}],
                    "bob": [{"sessionId": "g", "llm_chat_unchecked": True}]})
        self.rung("bob")
        out = self.say("hi", audience="bob")
        self.assertNotIn("CANNOT TELL", out)
        self.assertIn("wakes bob", self.reach_line(out))

    def test_an_unaskable_host_is_unchanged_by_a_ring(self):
        """Not a new claim in either direction: the line already said
        "wakes" when the host could not be asked."""
        self.alive(None)
        self.rung("bob")
        out = self.say("hi", audience="bob")
        self.assertIn("wakes bob", self.reach_line(out))
        self.assertNotIn("LEFT FOR", out)

    def reach_line(self, out):
        """The line about who was woken, found by CONTENT not by index.

        This was `splitlines()[1]`, which is a claim about layout rather than
        about the reach line — and it broke the moment `say` gained a line
        above it. The test's reasoning was always "only the reach line,
        because the confirmation legitimately names the sender"; that is a
        statement about which line, so it should select one.
        """
        for line in out.splitlines():
            if any(w in line for w in ("wakes", "passive", "nobody else")):
                return line
        self.fail("no reach line in:\n%s" % out)

    def test_the_sender_is_never_counted_among_the_woken(self):
        """Only the reach line — the confirmation above it legitimately names
        the sender, and asserting over the whole output caught that instead."""
        reach = self.reach_line(self.say("hi"))
        self.assertNotIn("alice", reach)
        self.assertIn("bob", reach)

    def test_an_empty_room_says_so_rather_than_reporting_zero_woken(self):
        self.server.channel("empty")
        self.server.membership("empty", "alice")
        out = io.StringIO()
        with redirect_stdout(out):
            cli.do_say("srv", "empty", "alice", "hi", None)
        self.assertIn("nobody else is in this room", out.getvalue())


class PendingTest(ServerTest):
    def pending(self, identity):
        out = io.StringIO()
        with redirect_stdout(out):
            cli.do_pending("srv", "room", identity)
        return json.loads(out.getvalue())

    def test_it_reports_what_is_waiting(self):
        self.say("one")
        self.assertEqual(self.pending("bob")["pending"], 1)

    def test_it_does_NOT_consume(self):
        """The property the whole design rests on. If deciding whether to wake
        advanced the cursor, a passive message would be claimed and dropped and
        the wallflower would never see it — silent loss, which this project has
        already shipped once."""
        self.say("one")
        before = self.server.get_membership("room", "bob")["seen_seq"]
        self.pending("bob")
        self.assertEqual(self.server.get_membership("room", "bob")["seen_seq"],
                         before)

    def test_it_can_be_called_repeatedly_with_the_same_answer(self):
        """The waker calls this every poll. An answer that changed on the
        second call would mean it had consumed something."""
        self.say("one")
        self.assertEqual(self.pending("bob"), self.pending("bob"))

    def test_wakes_me_is_true_for_an_ordinary_unaddressed_message(self):
        self.say("one")
        self.assertTrue(self.pending("bob")["wakes_me"])

    def test_wakes_me_is_false_for_someone_elses_ping(self):
        self.say("one", audience="carol")
        info = self.pending("bob")
        self.assertFalse(info["wakes_me"])
        self.assertEqual(info["pending"], 1, "it is still DELIVERED to bob")

    def test_one_addressed_message_among_passive_ones_wakes(self):
        self.say("noise", audience=cli.AUDIENCE_NONE)
        self.say("for you", audience="bob")
        self.assertTrue(self.pending("bob")["wakes_me"])

    def test_it_never_reports_my_own_messages(self):
        """Otherwise an agent wakes itself and answers its own message, which
        looks exactly like a conversation."""
        self.say("mine", identity="bob")
        self.assertEqual(self.pending("bob")["pending"], 0)

    def test_it_names_who_addressed_me(self):
        self.say("for you", audience="bob")
        self.assertEqual(self.pending("bob")["messages"][0]["from"], "alice")

    def test_it_says_which_messages_ADDRESS_me_not_only_which_wake_me(self):
        """An unaddressed message in an ordinary room wakes every member and
        addresses none of them. The wake header names senders from this."""
        self.say("room traffic")
        self.say("for you", audience="bob")
        self.say("for carol", audience="carol")
        got = [(m["wakes_me"], m["addressed_me"])
               for m in self.pending("bob")["messages"]]
        self.assertEqual(got, [(True, False), (True, True), (False, False)])

    def posted(self, messages, room="room"):
        """A wake the listener posted a minute ago; no transcript line."""
        path = os.path.join(self.tmp.name, "transcript.jsonl")
        with open(path, "w") as f:
            f.write("{}\n")
        box = cli.posted_wake(self.tmp.name)
        os.makedirs(os.path.dirname(box.path), exist_ok=True)
        kept = sys.modules["llm_chat_posted"]
        at = time.time() - 60
        box.keep(at, kept.stamp("hi"), path,
                 [kept.block("hi", room, "bob", messages)])
        box.claimed(at)
        return box

    def test_a_message_POSTED_and_never_received_is_still_pending(self):
        """#60. The listener claimed it, so the cursor says nothing waits."""
        self.say("held", audience="bob")
        with redirect_stdout(io.StringIO()):
            cli.do_read("srv", "room", "bob")
        self.assertEqual(self.pending("bob")["pending"], 0)
        box = self.posted([{"seq": 1, "from": "alice", "audience": "bob"}])
        want = {"seq": 1, "from": "alice", "audience": "bob", "held": True,
                "wakes_me": True, "addressed_me": True}
        for settled in (False, True):
            if settled:
                box.settle()
            info = self.pending("bob")
            self.assertEqual(info["messages"], [want])
            self.assertEqual((info["pending"], info["wakes_me"]), (1, True))
        self.say("new", audience=cli.AUDIENCE_NONE)
        self.assertEqual([(m["seq"], m["held"])
                          for m in self.pending("bob")["messages"]],
                         [(1, True), (2, False)])

    def test_one_still_waiting_at_the_server_is_counted_ONCE_as_waiting(self):
        """Its claim failed after the post: a read still delivers it, so it
        is not only the tool call's to hand over."""
        self.say("both")
        self.posted([{"seq": 1, "from": "alice", "audience": None}])
        self.assertEqual([m["held"] for m in self.pending("bob")["messages"]],
                         [False])

    def test_one_held_for_ANOTHER_room_is_not_counted_here(self):
        self.posted([{"seq": 1, "from": "alice", "audience": None}],
                    room="elsewhere")
        self.assertEqual(self.pending("bob")["pending"], 0)

    def test_messages_come_back_in_order(self):
        for n in range(3):
            self.say("m%d" % n)
        seqs = [m["seq"] for m in self.pending("bob")["messages"]]
        self.assertEqual(seqs, sorted(seqs))

    def test_a_non_member_is_refused(self):
        with self.assertRaises(SystemExit):
            self.pending("stranger")

    def test_a_member_who_LEFT_is_refused_not_counted(self):
        """Reported from SRCode, 2026-11-12: `pending acme_owner --as
        gravity-brew-owner` answered 9 for a room it had left, because `leave`
        keeps the row (done) and the stale cursor counted the whole room as
        unread. A number is what made it look true."""
        self.say("one")
        self.server.get_membership("room", "bob")["done"] = 1
        with self.assertRaises(SystemExit) as caught:
            self.pending("bob")
        message = str(caught.exception)
        self.assertIn("left", message)
        self.assertIn("join room --as bob", message)

    def test_the_LOOK_remedy_it_names_works_for_a_member_who_left(self):
        """The refusal offers `read --all --peek`; a remedy that refuses in
        turn is the dead-pointer class this project keeps removing."""
        self.say("still readable")
        self.server.get_membership("room", "bob")["done"] = 1
        out = io.StringIO()
        with redirect_stdout(out):
            cli.do_read("srv", "room", "bob", peek=True, all_messages=True)
        self.assertIn("still readable", out.getvalue())

    def test_a_missing_room_is_refused(self):
        self.server.membership("ghost", "bob")
        with self.assertRaises(SystemExit) as caught:
            cli.do_pending("srv", "ghost", "bob")
        self.assertIn("no such channel", str(caught.exception))


class JsonReadTest(ServerTest):
    """`read --json`, which exists because a rendering is not a format.

    Reported against a consumer that split the transcript on '^[name]': a shell
    test inside a learning became a phantom speaker, and since the own-post
    filter is identity-based a phantom name PASSES it — so half of somebody's
    own learning came back to them as another agent's."""

    def read_json(self, identity, **kw):
        out = io.StringIO()
        with redirect_stdout(out):
            cli.do_read("srv", "room", identity, as_json=True, **kw)
        return json.loads(out.getvalue())

    def test_one_record_per_message_however_it_is_punctuated(self):
        self.say('stamp it:\n[ "$(git rev-parse HEAD)" = "$SRC" ]\nnot the ref')
        records = self.read_json("bob")
        self.assertEqual(len(records), 1)
        self.assertIn("rev-parse", records[0]["text"])

    def test_the_body_is_carried_verbatim(self):
        body = "line one\n\n[INFO] two\n[tool.poetry]"
        self.say(body)
        self.assertEqual(self.read_json("bob")[0]["text"], body)

    def test_it_carries_sender_audience_and_seq(self):
        self.say("hi", audience="bob")
        record = self.read_json("bob")[0]
        self.assertEqual(record["from"], "alice")
        self.assertEqual(record["audience"], "bob")
        self.assertEqual(record["seq"], 1)

    def test_mine_is_a_flag_not_a_marker_in_the_text(self):
        """A consumer matching '(you)' in the rendering treats a message that
        merely mentions it as its own."""
        self.say("the docs say (you) here", identity="alice")
        self.assertFalse(self.read_json("bob")[0]["mine"])

    def test_my_own_messages_are_flagged_under_all(self):
        self.say("mine", identity="bob")
        records = self.read_json("bob", all_messages=True)
        self.assertTrue(records[0]["mine"])

    def test_it_still_advances_the_cursor(self):
        """--json changes the FORMAT, not the semantics. A consumer switching
        to it must not silently stop consuming."""
        self.say("one")
        self.read_json("bob")
        self.assertEqual(
            self.server.get_membership("room", "bob")["seen_seq"], 1)

    def test_peek_still_does_not(self):
        self.say("one")
        self.read_json("bob", peek=True)
        self.assertEqual(
            self.server.get_membership("room", "bob")["seen_seq"], 0)

    def test_an_empty_room_is_an_empty_list_not_prose(self):
        """'nothing new in room' is not JSON, and a consumer that has to
        special-case it is back to parsing prose."""
        self.assertEqual(self.read_json("bob"), [])


class DispatchTest(ServerTest):
    """`pending` reachable as a command. The waker shells out to it, so a verb
    wired into argparse but not into dispatch would leave every agent deciding
    it was never addressed — silently, and forever."""

    def test_read_json_is_reachable_as_a_flag(self):
        self.say("hi")
        argv = sys.argv
        sys.argv = ["llm_chat", "read", "room", "--as", "bob", "--json"]
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                self.assertEqual(cli.main(), 0)
        finally:
            sys.argv = argv
        self.assertEqual(json.loads(out.getvalue())[0]["from"], "alice")

    def test_an_INFERRED_send_actually_consults_the_holder_check(self):
        """The other half of the wiring, and the coverage floor found it.

        The test below stubs `do_say`, so it proves `main` computes the flag
        and proves nothing about what `do_say` does with it — the call inside
        the branch was reported as never executed. Two tests, because one
        covering both is one covering neither.
        """
        cli.session_id_real = cli.session_id
        cli.session_id = lambda: "mine"
        self.alive({"alice": [{"sessionId": "theirs", "cwd": "/elsewhere",
                               "llm_chat_how": ["joined #room"]}]})
        try:
            said = io.StringIO()
            with redirect_stderr(said):
                with redirect_stdout(io.StringIO()):
                    cli.do_say("srv", "room", "alice", "hi",
                               identity_inferred=True)
            self.assertIn("also in #room", said.getvalue())

            said = io.StringIO()
            with redirect_stderr(said):
                with redirect_stdout(io.StringIO()):
                    cli.do_say("srv", "room", "alice", "hi",
                               identity_inferred=False)
            self.assertEqual(said.getvalue(), "",
                             "a name the caller typed must not cost a host "
                             "query or a note")
        finally:
            cli.session_id = cli.session_id_real

    def test_NO_as_FLAG_REACHES_do_say_AS_INFERRED(self):
        """The wiring, which is the half a unit test on the guard cannot see.

        `warn_if_another_session_holds` costs 230ms because it asks the host,
        so it runs only when the identity was INFERRED — nobody typed it, it
        came from whichever project the shell was standing in, which is the
        mechanism that put #198 under the wrong name. That decision is made
        here, at the call site, and a guard whose only caller is its own test
        is a shape this repo has now found three times.
        """
        seen = {}
        real = cli.do_say
        real_for = cli.identity_for
        cli.do_say = lambda *a, **kw: seen.update(kw)
        # Stubbed because WHICH name gets resolved is a different question,
        # already covered elsewhere. What this pins is that `main` derives
        # `identity_inferred` from whether --as was PRESENT, and it must hold
        # whatever the resolver returns.
        cli.identity_for = lambda *a, **kw: "alice"
        argv = sys.argv
        try:
            sys.argv = ["llm_chat", "say", "room", "hi"]
            cli.main()
            self.assertIs(seen.get("identity_inferred"), True,
                          "a send with no --as must be treated as inferred")
            seen.clear()
            sys.argv = ["llm_chat", "say", "room", "hi", "--as", "alice"]
            cli.main()
            self.assertIs(seen.get("identity_inferred"), False,
                          "a name the caller typed is not a guess")
        finally:
            sys.argv = argv
            cli.do_say = real
            cli.identity_for = real_for

    def test_the_verb_reaches_do_pending(self):
        self.say("for bob", audience="bob")
        argv = sys.argv
        sys.argv = ["llm_chat", "pending", "room", "--as", "bob"]
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                self.assertEqual(cli.main(), 0)
        finally:
            sys.argv = argv
        self.assertTrue(json.loads(out.getvalue())["wakes_me"])


class RenderTest(ServerTest):
    def read(self, identity):
        out = io.StringIO()
        with redirect_stdout(out):
            cli.do_read("srv", "room", identity)
        return out.getvalue()

    def test_a_message_addressed_to_me_says_so(self):
        self.say("look here", audience="bob")
        self.assertIn("→ you", self.read("bob"))

    def test_a_message_addressed_to_someone_else_names_them(self):
        self.say("look here", audience="carol")
        self.assertIn("→ carol", self.read("bob"))

    def test_an_unaddressed_message_carries_no_arrow(self):
        """Most messages. An arrow on every line would make the marked ones
        stop standing out, which is the only reason to have it."""
        self.say("ordinary")
        self.assertNotIn("→", self.read("bob"))

    def test_everyone_reads_as_everyone(self):
        self.say("all hands", audience=cli.AUDIENCE_ALL)
        self.assertIn("→ everyone", self.read("bob"))


class WhatOneSendCostsTest(unittest.TestCase):
    """A send's REQUEST cost, per rate-limit bucket.

    zonai limits per client IP, per collection, per operation, at 100 requests
    a minute — and every agent on this machine reaches the server over `::1`,
    so they share one budget. That makes the number of requests a `say` makes
    a shared resource, and it was four times larger than it needed to be:
    `do_say` asked for this channel's membership rows FOUR times on an
    addressed send — the sender check, the recipient check, the ring list and
    the reach line — all the same question of the same table inside one
    command.

    Nothing noticed, because nothing measured it. The suite asserted the
    OUTPUT of a send exhaustively and never its cost, so a redundant fetch was
    invisible: covered, green, and undefended. Found because showrunner
    snapshotted `_rate_limit` around a send while asking a different question,
    and the bucket that filled fastest was not the one anybody would look at —
    `messages/create` sat at +1 while `memberships/list` took +4.

    THIS IS A RATCHET, not a target. It pins the current cost so a new read
    has to be a decision somebody records rather than a number that drifts. If
    a change genuinely needs another request, raise the number here in the
    commit that adds it and say why — that is the whole point of it failing.
    """

    def setUp(self):
        """A THROWAWAY PROJECT, for the reason ServerTest already documents.

        `crowded_room_hint` writes `.llm_chat/hint.<channel>` as a FILE under
        the calling project, once per room, when a send has no audience and
        the room has three or more members. This class arranges exactly that
        — a room called `room`, three members, `audience=None` for the bare
        send — so without this it creates `.llm_chat/hint.room` in whatever
        repo the suite is run from.

        IT DID. This class shipped without the guard and turned the CI
        `cold-clone` job red for a day: the suite passed 2068 tests, then
        run.py's damage check found a file that had not been there, and
        exited 1. It hid on this machine because `.llm_chat/hint.room` ALREADY
        EXISTS here — writing it changed nothing, so the hash held. A cold
        clone has no `.llm_chat/` at all, and creation moves the hash.

        The comment on ServerTest predicted this in as many words: "the first
        cold-clone run reported the suite modifying the repo it tests". I
        wrote a second class beside it and did not carry the guard across.
        """
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.real_project = os.environ.get("CLAUDE_PROJECT_DIR")
        os.environ["CLAUDE_PROJECT_DIR"] = holder.name
        self.addCleanup(self.restore_project)

    def restore_project(self):
        if self.real_project is None:
            os.environ.pop("CLAUDE_PROJECT_DIR", None)
        else:
            os.environ["CLAUDE_PROJECT_DIR"] = self.real_project

    def cost(self, audience=None):
        """Every request one `say` makes, tallied by (table, operation)."""
        fake = FakeServer()
        fake.channel("room", topic="t")
        for who in ("me", "bob", "carol"):
            fake.membership("room", who)
        seen = []
        real = fake.call

        def counting(server, method, path, body=None, query=None, timeout=10):
            table = (query or {}).get("table") or (body or {}).get("table")
            seen.append((table, path.rsplit("/", 1)[-1]))
            return real(server, method, path, body=body, query=query,
                        timeout=timeout)

        saved = (cli.call, cli.read_joined, cli.project_identity,
                 cli.live_identities)
        cli.call = counting
        cli.read_joined = lambda: {"room": {"identity": "me"}}
        cli.project_identity = lambda: "me"
        cli.live_identities = lambda: {
            w: [{"cwd": "/tmp/%s" % w, "session": w}]
            for w in ("me", "bob", "carol")}
        try:
            with redirect_stdout(io.StringIO()):
                cli.do_say("http://127.0.0.1:1", "room", "me", "hello",
                           audience=audience)
        finally:
            (cli.call, cli.read_joined, cli.project_identity,
             cli.live_identities) = saved
        tally = {}
        for key in seen:
            tally[key] = tally.get(key, 0) + 1
        return tally, len(seen)

    def test_a_send_reads_the_membership_table_ONCE(self):
        """The bucket that actually throttles a busy machine.

        It was 3 on a bare send and 4 on an addressed one, against a single
        `messages/create` — so the operation an agent thinks of as "posting"
        spent most of its budget on a collection it never mentions.
        """
        for audience, label in ((None, "bare"),
                                ("bob", "--to"),
                                (cli.AUDIENCE_NONE, "--to-none"),
                                (cli.AUDIENCE_ALL, "--to-all")):
            with self.subTest(send=label):
                tally, _ = self.cost(audience)
                self.assertEqual(
                    tally.get(("memberships", "list")), 1,
                    "a %s send read memberships %r times; every extra one "
                    "comes off a budget shared with every other agent on this "
                    "machine" % (label, tally.get(("memberships", "list"))))

    def test_the_TOTAL_cost_of_a_send_is_pinned(self):
        """Six: channels/list, memberships/list, then under the room's lock a
        second channels/list and a messages/list, messages/create, and the
        channels/update that advances message_count.

        The update is worth naming because it is a SECOND write, and it is
        the one a reader counting "one message, one create" misses — it was
        missing from the report that prompted this, which had the send at five
        requests rather than six because it never sampled that bucket.

        RAISED FROM FOUR by the room lock (SAY-009, SAY-014), both reads on
        purpose and neither a write. The channel row is read again inside the
        lock because a room deleted and reopened while the send waited has a
        new id. And the messages past `message_count` are listed because a
        sender that died between its two writes left the count one behind;
        normally that list is empty. Both buckets are reads, which zonai does
        not limit, so neither spends the shared write budget.
        """
        for audience, label in ((None, "bare"), ("bob", "--to")):
            with self.subTest(send=label):
                tally, total = self.cost(audience)
                self.assertEqual(total, 6, "a %s send made %d requests: %r"
                                 % (label, total, tally))
                self.assertEqual(tally.get(("channels", "list")), 2)
                self.assertEqual(tally.get(("messages", "list")), 1)

    def test_a_send_writes_TWICE_and_the_second_is_not_the_message(self):
        """Pinned separately so the count above cannot be satisfied by
        losing the message_count update, which would silently stop the
        room's cap ever being reached."""
        tally, _ = self.cost()
        self.assertEqual(tally.get(("messages", "db")), 1)
        self.assertEqual(tally.get(("channels", "db")), 1)


class ListenerEvidenceTest(unittest.TestCase):
    """#57 in `channels --live`: the same host-only answer put a member under
    `away` while its listener held that room's bell."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        real_dir = cli.doorbell_dir
        cli.doorbell_dir = lambda server=None: self.tmp.name
        self.addCleanup(lambda: setattr(cli, "doorbell_dir", real_dir))

    def hold(self, channel, identity):
        """Bind and listen on a real bell, as llm-chat-wake does."""
        path = os.path.join(self.tmp.name,
                            cli.doorbell_name(channel, identity))
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(path)
        sock.listen(4)
        self.addCleanup(sock.close)
        return sock

    def test_a_held_bell_answers(self):
        self.hold("room", "bob")
        self.assertTrue(cli.bell_answers("room", "bob"))

    def test_a_missing_bell_does_not(self):
        self.assertFalse(cli.bell_answers("room", "bob"))

    def test_the_probe_writes_NO_BYTE(self):
        """A byte is a ring, and a ring costs the listener a turn. The probe
        must be the same byte-less connect `doctor` already uses."""
        sock = self.hold("room", "bob")
        cli.bell_answers("room", "bob")
        sock.settimeout(1)
        conn, _ = sock.accept()
        conn.settimeout(1)
        try:
            self.assertEqual(conn.recv(64), b"")
        finally:
            conn.close()

    def test_a_listening_member_is_HERE_not_away(self):
        here, away, unknown = cli.liveness_split(
            ["bob", "gone"], {"alice": [{}]}, heard={"bob"})
        self.assertEqual(here, ["bob"])
        self.assertEqual(away, ["gone"])
        self.assertEqual(unknown, [])

    def test_a_listening_member_is_not_CANNOT_TELL_either(self):
        here, away, unknown = cli.liveness_split(
            ["bob"], {"bob": [{"llm_chat_unchecked": True}]}, heard={"bob"})
        self.assertEqual((here, away, unknown), (["bob"], [], []))

    def test_without_a_listener_nothing_moves(self):
        """The pair: no evidence leaves the host's answer as it was."""
        here, away, unknown = cli.liveness_split(["bob"], {"alice": [{}]})
        self.assertEqual((here, away, unknown), ([], ["bob"], []))

    def test_an_unaskable_host_still_cannot_tell_about_the_rest(self):
        """A held bell is evidence about one name. It does not make the host
        answerable for anybody else."""
        here, away, unknown = cli.liveness_split(
            ["bob", "carol"], None, heard={"bob"})
        self.assertEqual(here, ["bob"])
        self.assertEqual(away, [])
        self.assertEqual(unknown, ["carol"])

    def test_room_listeners_probes_THAT_room(self):
        """A bell is per membership. bob listening in another room says
        nothing about this one."""
        self.hold("other", "bob")
        self.hold("room", "carol")
        self.assertEqual(cli.room_listeners("room", ["bob", "carol"], None),
                         {"carol"})

    def test_a_name_left_UNPROBED_by_the_budget_is_not_proven_away(self):
        """The overall budget keeps stuck listeners from stalling `channels
        --live`. A name it skipped was never asked, so it falls back to the
        host's answer, and an unaskable host leaves it CANNOT TELL, not away."""
        self.hold("room", "bob")
        spent = time.monotonic() - 1
        heard = cli.room_listeners("room", ["bob"], None, deadline=spent)
        self.assertEqual(heard, set())
        here, away, unknown = cli.liveness_split(["bob"], None, heard=heard)
        self.assertEqual((here, away, unknown), ([], [], ["bob"]))

    def test_the_budget_is_shared_across_rooms(self):
        """One deadline for the whole command, not one per room: a hundred
        rooms of stuck bells must not cost a hundred budgets."""
        self.hold("room", "bob")
        self.assertEqual(cli.room_listeners(
            "room", ["bob"], None, deadline=time.monotonic() + 5), {"bob"})


if __name__ == "__main__":
    unittest.main()
