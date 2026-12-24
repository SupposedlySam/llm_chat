"""Saying things: the one-line rule, audiences, the loop gate and the cap."""
import os

from .harness import Case, proves


class SayTest(Case):
    @proves("SAY-001")
    def test_say_posts_and_reports_the_sequence_number(self):
        room = self.opened()
        first = self.ok("say", room, "hello")
        self.assertIn("sent #1 to %s as acme" % room, first.out)
        self.assertIn("(5 chars)", first.out)
        second = self.ok("say", room, "again")
        self.assertIn("sent #2 to %s as acme" % room, second.out)
        messages = self.transcript(room)
        self.assertEqual([(m["seq"], m["from"], m["text"]) for m in messages],
                         [(1, "acme", "hello"), (2, "acme", "again")])
        self.assertEqual(self.room_info(room)["message_count"], 2)

    @proves("SAY-018")
    def test_a_message_may_begin_with_a_dash(self):
        room = self.opened()
        for text in ("-1", "- a bullet", "--dry-run is what I used"):
            self.ok("say", room, text)
        self.ok("say", room, "--as", "acme", "--", "-v", agent=None)
        self.assertEqual([m["text"] for m in self.transcript(room)],
                         ["-1", "- a bullet", "--dry-run is what I used", "-v"])

    @proves("SAY-002")
    def test_a_long_positional_message_is_refused_and_not_sent(self):
        room = self.opened()
        self.ok("say", room, "x" * 400)
        result = self.cli("say", room, "y" * 401)
        self.assertEqual(result.code, 1, result)
        self.assertIn("NOT SENT", result.err)
        self.assertIn("401 chars", result.err)
        self.assertEqual(result.out, "")
        self.assertEqual([m["text"] for m in self.transcript(room)], ["x" * 400])

    @proves("SAY-002")
    def test_a_positional_message_with_a_newline_is_refused(self):
        room = self.opened()
        result = self.cli("say", room, "line one\nline two")
        self.assertEqual(result.code, 1, result)
        self.assertIn("NOT SENT", result.err)
        self.assertIn("several lines", result.err)
        self.assertEqual(self.transcript(room), [])

    @proves("SAY-003")
    def test_file_dash_reads_the_message_from_stdin(self):
        room = self.opened()
        text = "first line\n`kept` and $(kept)\n" + "z" * 500
        self.ok("say", room, "--file", "-", stdin=text)
        self.assertEqual([m["text"] for m in self.transcript(room)], [text])

    @proves("SAY-003")
    def test_file_reads_the_message_from_a_path(self):
        room = self.opened()
        path = os.path.join(self.sandbox, "tmp", "message.txt")
        with open(path, "w") as f:
            f.write("from a file\nsecond line")
        self.ok("say", room, "--file", path)
        self.assertEqual([m["text"] for m in self.transcript(room)],
                         ["from a file\nsecond line"])

    @proves("SAY-004")
    def test_both_a_positional_message_and_file_is_refused(self):
        room = self.opened()
        result = self.cli("say", room, "inline", "--file", "-", stdin="piped")
        self.assertEqual(result.code, 1, result)
        self.assertIn("OR --file", result.err)
        self.assertEqual(self.transcript(room), [])

    @proves("SAY-005")
    def test_saying_in_a_room_not_joined_is_refused(self):
        room = self.opened()
        result = self.cli("say", room, "hi", agent="bob")
        self.assertEqual(result.code, 1, result)
        self.assertIn("bob has not joined %s" % room, result.err)
        self.assertIn("join %s --as bob" % room, result.err)
        self.assertEqual(self.transcript(room), [])

    @proves("SAY-005")
    def test_saying_in_a_room_that_does_not_exist_is_refused(self):
        result = self.cli("say", self.room("nope"), "hi")
        self.assertEqual(result.code, 1, result)
        self.assertEqual(result.out, "")
        self.assert_no_write("messages")

    @proves("SAY-006", "CLOSE-001")
    def test_saying_in_a_closed_room_is_refused(self):
        room = self.opened()
        self.ok("close", room, "--reason", "done")
        before = len(self.transcript(room))
        result = self.cli("say", room, "too late")
        self.assertEqual(result.code, 1, result)
        self.assertIn("%s is closed" % room, result.err)
        self.assertIn("done", result.err)
        self.assertEqual(len(self.transcript(room)), before)

    @proves("SAY-007")
    def test_a_project_speaks_only_as_the_name_it_joined_as(self):
        room = self.opened()
        self.joined(room, "bob")
        # bob's project is bob; speaking from it as acme is refused.
        result = self.cli("say", room, "impostor", "--as", "acme", agent="bob")
        self.assertEqual(result.code, 1, result)
        self.assertIn("refusing to speak as 'acme'", result.err)
        self.assertEqual(self.transcript(room), [])

    @proves("SAY-008")
    def test_thread_is_recorded_on_the_message(self):
        room = self.opened()
        self.ok("say", room, "in a thread", "--thread", "1700000000.000100")
        (message,) = self.transcript(room)
        self.assertEqual(message["thread"], "1700000000.000100")


class AudienceTest(Case):
    def audiences(self, room):
        return [m["audience"] for m in self.transcript(room)]

    @proves("ADDR-001")
    def test_no_flag_wakes_everyone_by_default(self):
        room = self.opened()
        self.ok("say", room, "to all by default")
        self.assertIn(self.audiences(room)[0], (None, "", "*"))

    @proves("ADDR-002")
    def test_to_names_the_members_to_wake_and_repeats_add(self):
        room = self.opened()
        self.joined(room, "bob")
        self.joined(room, "carol")
        self.ok("say", room, "two of you", "--to", "carol", "--to", "bob")
        audience = self.audiences(room)[0]
        names = audience if isinstance(audience, list) else audience.split(",")
        self.assertEqual(sorted(names), ["bob", "carol"])

    @proves("ADDR-002")
    def test_to_a_name_that_is_not_a_member_is_refused(self):
        room = self.opened()
        result = self.cli("say", room, "hello?", "--to", "zed")
        self.assertEqual(result.code, 1, result)
        self.assertIn("no 'zed' in #%s" % room, result.err)
        self.assertEqual(self.transcript(room), [])

    @proves("ADDR-003")
    def test_to_none_and_to_all_are_distinct_and_recorded(self):
        room = self.opened()
        self.ok("say", room, "nobody", "--to-none")
        self.ok("say", room, "everybody", "--to-all")
        none, every = self.audiences(room)
        self.assertNotEqual(none, every)
        self.assertIn(none, ("-", []))
        self.assertEqual(every, "*")

    @proves("ADDR-004")
    def test_in_a_session_addressing_someone_without_an_audience_is_refused(self):
        self.session = "conf-session-addr"
        room = self.opened()
        self.joined(room, "bob")
        self.joined(room, "carol")
        for text in ("@carol can you look", "carol: can you look"):
            result = self.cli("say", room, text)
            self.assertEqual(result.code, 1, result)
            self.assertIn("addressing carol", result.err)
        self.assertEqual(self.transcript(room), [])
        # ...and naming her as the audience sends it.
        self.ok("say", room, "@carol can you look", "--to", "carol")


class LoopGateTest(Case):
    @proves("LOOP-001", "EXIT-006")
    def test_a_loop_shaped_message_needs_one_confirmation(self):
        self.session = "conf-session-loop"
        room = self.opened()
        self.joined(room, "bob")
        self.joined(room, "carol")
        held = self.cli("say", room, "thanks!")
        self.assertEqual(held.code, 6, held)
        self.assertEqual(self.transcript(room), [])
        code = held.err.split("--confirm", 1)[1].split()[0]
        self.ok("say", room, "thanks!", "--confirm", code)
        self.assertEqual([m["text"] for m in self.transcript(room)], ["thanks!"])

    @proves("LOOP-001")
    def test_a_confirmation_code_is_for_that_exact_text(self):
        self.session = "conf-session-loop2"
        room = self.opened()
        self.joined(room, "bob")
        self.joined(room, "carol")
        held = self.cli("say", room, "thanks!")
        self.assertEqual(held.code, 6, held)
        code = held.err.split("--confirm", 1)[1].split()[0]
        other = self.cli("say", room, "thank you!", "--confirm", code)
        self.assertNotEqual(other.code, 0, other)
        self.assertEqual(self.transcript(room), [])


class CapTest(Case):
    @proves("CAP-001")
    def test_the_message_after_the_cap_is_refused_and_closes_the_room(self):
        room = self.opened("--max-messages", "3")
        for word in ("one", "two", "three"):
            self.ok("say", room, word)
        over = self.cli("say", room, "four")
        self.assertEqual(over.code, 1, over)
        self.assertIn("3-message cap", over.err)
        info = self.room_info(room)
        self.assertTrue(info["closed"])
        self.assertIn("cap", info["closed_reason"])
        self.assertEqual([m["text"] for m in self.transcript(room)],
                         ["one", "two", "three"])
        late = self.cli("join", room, agent="bob")
        self.assertEqual(late.code, 1, late)
        self.assertIn("cap", late.err)

    @proves("CAP-002", "REOPEN-001")
    def test_a_capped_room_reopens_only_with_a_higher_cap(self):
        room = self.opened("--max-messages", "1")
        self.ok("say", room, "one")
        self.cli("say", room, "two")
        refused = self.cli("reopen", room, agent=None)
        self.assertEqual(refused.code, 1, refused)
        self.ok("reopen", room, "--max-messages", "5", agent=None)
        info = self.room_info(room)
        self.assertFalse(info["closed"])
        self.assertEqual(info["max_messages"], 5)
        self.ok("say", room, "two")
