"""Rooms: names, open and join, judged from the outside."""
import os

from .harness import Case, proves


class NameTest(Case):
    @proves("NAME-001")
    def test_a_name_outside_the_rule_is_refused_and_nothing_is_created(self):
        for bad in ("Bad Name", "_leading", ".leading", "x" * 65, "acme/bob"):
            result = self.cli("open", bad)
            self.assertEqual(result.code, 1, result)
            self.assertEqual(result.out, "", result)
        self.assert_no_write("channels")

    @proves("NAME-001")
    def test_an_identity_outside_the_rule_is_refused(self):
        result = self.cli("open", self.room(), "--as", "Not Ok")
        self.assertEqual(result.code, 1, result)
        self.assert_no_write("channels")

    @proves("NAME-001")
    def test_the_whole_alphabet_of_the_rule_is_accepted(self):
        self.ok("open", self.room("a0.b_c-d"))


class OpenTest(Case):
    @proves("OPEN-001", "OPEN-005")
    def test_open_creates_the_room_and_joins_its_creator(self):
        room = self.room()
        result = self.ok("open", room)
        self.assertIn("acme joined %s" % room, result.out)
        self.assertIn("members: acme", result.out)
        info = self.room_info(room)
        self.assertEqual(info["members"], ["acme"])
        self.assertFalse(info["closed"])
        self.assertEqual(info["message_count"], 0)
        self.assertEqual(info["max_messages"], 600)

    @proves("OPEN-002")
    def test_open_prints_an_invite_naming_the_room_and_the_join_command(self):
        room = self.room()
        result = self.ok("open", room, "--topic", "the topic")
        self.assertIn("invited to an llm_chat channel: %s" % room, result.out)
        self.assertIn("Topic: the topic", result.out)
        self.assertIn("join %s --as" % room, result.out)
        # The invite carries the server, so a reader elsewhere reaches it.
        self.assertIn(self.url, result.out)

    @proves("OPEN-003")
    def test_topic_and_briefing_are_stored_and_the_briefing_is_attributed(self):
        room = self.room()
        result = self.ok("open", room, "--topic", "t1", "--briefing", "be kind")
        self.assertIn("HOUSE RULES", result.out)
        self.assertIn("written by 'acme'", result.out)
        self.assertIn("be kind", result.out)
        info = self.room_info(room)
        self.assertEqual((info["topic"], info["briefing"], info["briefing_by"]),
                         ("t1", "be kind", "acme"))

    @proves("OPEN-003", "JOIN-001")
    def test_a_joiner_is_shown_the_house_rules(self):
        room = self.opened("--briefing", "be kind")
        result = self.joined(room, "bob")
        self.assertIn("HOUSE RULES", result.out)
        self.assertIn("be kind", result.out)

    @proves("OPEN-004")
    def test_opening_an_existing_room_fills_only_what_it_is_missing(self):
        room = self.opened("--topic", "first")
        result = self.ok("open", room, "--topic", "second",
                         "--briefing", "rules", agent="bob")
        # What was not applied is SAID, not silently dropped (#27).
        self.assertIn("NOTE: topic NOT applied", result.out)
        self.assertIn("bob joined %s" % room, result.out)
        info = self.room_info(room)
        self.assertEqual(info["topic"], "first")
        self.assertEqual((info["briefing"], info["briefing_by"]), ("rules", "bob"))
        self.assertEqual(sorted(info["members"]), ["acme", "bob"])

    @proves("OPEN-005")
    def test_max_messages_sets_the_cap(self):
        room = self.opened("--max-messages", "7")
        self.assertEqual(self.room_info(room)["max_messages"], 7)


class JoinTest(Case):
    @proves("JOIN-001")
    def test_join_adds_a_member_and_lists_everyone(self):
        room = self.opened()
        result = self.joined(room, "bob")
        self.assertIn("bob joined %s (members: acme, bob)" % room, result.out)
        self.assertEqual(sorted(self.room_info(room)["members"]), ["acme", "bob"])

    @proves("JOIN-002")
    def test_join_creates_a_room_that_does_not_exist(self):
        room = self.room("zeta")
        self.joined(room, "bob")
        info = self.room_info(room)
        self.assertEqual(info["members"], ["bob"])

    @proves("JOIN-003")
    def test_joining_starts_at_the_end_of_the_room(self):
        room = self.opened()
        self.ok("say", room, "said before bob arrived")
        self.joined(room, "bob")
        result = self.ok("read", room, "--json", agent="bob")
        self.assertEqual(result.json, [])
        # ...and the backlog is still there when asked for.
        texts = [m["text"] for m in self.transcript(room, agent="bob")]
        self.assertEqual(texts, ["said before bob arrived"])

    @proves("JOIN-004", "CLOSE-001")
    def test_a_closed_room_refuses_a_join_naming_why(self):
        room = self.opened()
        self.ok("close", room, "--reason", "finished")
        result = self.cli("join", room, agent="bob")
        self.assertEqual(result.code, 1, result)
        self.assertIn("closed", result.err)
        self.assertIn("finished", result.err)
        self.assertEqual(self.room_info(room)["members"], ["acme"])

    @proves("JOIN-005")
    def test_join_records_the_room_in_the_project(self):
        room = self.room()
        self.joined(room, "bob")
        record = self.joined_file("bob")
        self.assertEqual(record[room]["identity"], "bob")
        self.assertEqual(record[room]["server"], self.url)

    @proves("JOIN-005")
    def test_in_a_session_the_record_is_the_sessions_own(self):
        self.session = "conf-session-1"
        room = self.room()
        self.joined(room, "bob")
        record = self.joined_file("bob")
        self.assertEqual(record[room]["identity"], "bob")


class DamagedRecordTest(Case):
    def setUp(self):
        super().setUp()
        self.first = self.opened(agent="bob")
        self.joined(self.first, "acme")
        self.path = os.path.join(self.project("acme"), ".llm_chat",
                                 "joined.json")
        self.torn = '{"%s": {"identity": "ac' % self.first

    def damage(self, text):
        with open(self.path, "w") as f:
            f.write(text)

    @proves("JOIN-005b")
    def test_it_is_not_taken_for_no_rooms(self):
        for text in (self.torn, "[]"):
            with self.subTest(text=text):
                self.damage(text)
                owed = self.cli("owed", "--json")
                self.assertEqual(owed.code, 2, owed)
                self.assertIn(self.path, owed.json["unreachable"][0]["why"])
                self.assertIn(self.path, self.cli("say", self.first, "hello",
                                                  "--as", "acme").err)
                self.assertIn(self.path, self.cli("doctor").out)

    @proves("JOIN-005b")
    def test_the_next_join_keeps_it_aside(self):
        self.damage(self.torn)
        second = self.opened(room=self.room("second"), agent="bob")
        joined = self.joined(second, "acme")
        self.assertIn(self.path + ".damaged", joined.err)
        self.assertTrue(os.path.exists(self.path + ".damaged"),
                        "it said the damaged file was kept, and it was not")
        with open(self.path + ".damaged") as f:
            self.assertEqual(f.read(), self.torn)
        self.assertEqual(list(self.joined_file("acme")), [second])
        self.assertNotIn(".damaged", self.joined(self.first, "acme").err)


class DeleteTest(Case):
    @proves("DEL-001b")
    def test_delete_without_yes_is_refused_and_changes_nothing(self):
        room = self.opened()
        self.ok("say", room, "keep me", "--to-none")
        refused = self.cli("delete", room)
        self.assertEqual(refused.code, 1, refused)
        self.assertEqual(refused.out, "", refused)
        self.assertIn("1 message", refused.err)
        self.assertEqual(self.room_info(room)["message_count"], 1)
        said = self.ok("read", room, "--all", "--peek", "--json").json
        self.assertEqual([m["text"] for m in said], ["keep me"])
