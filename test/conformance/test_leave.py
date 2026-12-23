"""Ending: leave, leave --ask, leave --local, close and reopen."""
from .harness import Case, proves


class LeaveTest(Case):
    def two_agents(self):
        room = self.opened()
        self.joined(room, "bob")
        return room

    @proves("LEAVE-001")
    def test_leave_marks_you_done_and_says_goodbye_without_waking_anyone(self):
        room = self.two_agents()
        result = self.ok("leave", room, agent="bob")
        self.assertIn("bob is done with %s (still talking: acme)" % room, result.out)
        info = self.room_info(room)
        self.assertIn("bob", info["done"])
        self.assertFalse(info["closed"])
        (goodbye,) = self.transcript(room)
        self.assertEqual(goodbye["from"], "bob")
        self.assertIn(goodbye["audience"], ("-", []))

    @proves("LEAVE-001")
    def test_leaving_is_not_final_speaking_again_rejoins(self):
        room = self.two_agents()
        self.ok("leave", room, agent="bob")
        self.ok("say", room, "back again", agent="bob")
        self.assertNotIn("bob", self.room_info(room)["done"])

    @proves("LEAVE-002")
    def test_the_creator_of_an_open_room_cannot_leave_it(self):
        room = self.two_agents()
        result = self.cli("leave", room)
        self.assertEqual(result.code, 1, result)
        self.assertIn("CREATED", result.err)
        info = self.room_info(room)
        self.assertNotIn("acme", info["done"])
        self.assertEqual(self.transcript(room), [])

    @proves("LEAVE-003")
    def test_ask_posts_the_question_and_stays_a_member(self):
        room = self.two_agents()
        result = self.ok("leave", room, "--ask", agent="bob")
        self.assertIn("still a member", result.out)
        info = self.room_info(room)
        self.assertIn("bob", info["members"])
        self.assertNotIn("bob", info["done"])
        self.assertEqual([m["from"] for m in self.transcript(room)], ["bob"])

    @proves("LEAVE-004")
    def test_local_forgets_the_record_only(self):
        self.session = "conf-session-local"
        room = self.two_agents()
        result = self.ok("leave", room, "--local", agent="bob")
        self.assertIn("nothing posted", result.out)
        self.assertNotIn(room, self.joined_file("bob") or {})
        info = self.room_info(room)
        self.assertIn("bob", info["members"])
        self.assertNotIn("bob", info["done"])
        self.assertEqual(self.transcript(room), [])

    @proves("LEAVE-002")
    def test_a_room_created_by_join_is_also_its_creators_to_close(self):
        room = self.room("handoff")
        self.joined(room, "bob")      # bob creates it by joining
        self.joined(room, "carol")
        self.ok("leave", room, agent="carol")
        self.assertFalse(self.room_info(room)["closed"])
        self.assertEqual(self.cli("leave", room, agent="bob").code, 1)


class CloseTest(Case):
    @proves("CLOSE-001")
    def test_close_announces_itself_then_refuses_new_messages(self):
        room = self.opened()
        self.joined(room, "bob")
        result = self.ok("close", room, "--reason", "finished")
        self.assertIn("closed %s" % room, result.out)
        self.assertIn("finished", result.out)
        info = self.room_info(room)
        self.assertTrue(info["closed"])
        self.assertEqual(info["closed_reason"], "finished")
        (notice,) = self.transcript(room)
        self.assertIn("is now CLOSED", notice["text"])
        self.assertIn("finished", notice["text"])
        refused = self.cli("say", room, "more", agent="bob")
        self.assertEqual(refused.code, 1, refused)
        # The transcript stays readable after the close.
        self.assertEqual(len(self.transcript(room, agent="bob")), 1)

    @proves("CLOSE-002")
    def test_close_needs_a_reason(self):
        room = self.opened()
        result = self.cli("close", room)
        self.assertEqual(result.code, 2, result)
        self.assertEqual(result.out, "")
        self.assertFalse(self.room_info(room)["closed"])

    @proves("CLOSE-003")
    def test_only_a_member_can_close(self):
        room = self.opened()
        result = self.cli("close", room, "--reason", "not mine", agent="bob")
        self.assertEqual(result.code, 1, result)
        self.assertFalse(self.room_info(room)["closed"])

    @proves("REOPEN-001")
    def test_reopen_prints_the_reason_back_and_accepts_messages(self):
        room = self.opened()
        self.ok("close", room, "--reason", "over")
        result = self.ok("reopen", room, agent=None)
        self.assertIn("%s reopened (was closed: over)" % room, result.out)
        self.assertFalse(self.room_info(room)["closed"])
        self.ok("say", room, "alive again")
