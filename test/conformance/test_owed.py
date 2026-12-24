"""What is waiting, and what is owed: `pending` and `owed`.

Both are read through their documented JSON: `pending <room>` prints it by
default, `owed --json` on request. No session is needed; each agent is its own
project, as two agents in two repos are.
"""
from .harness import Case, FakeZonai, proves


class PendingTest(Case):
    def pending(self, room, agent="bob"):
        result = self.ok("pending", room, agent=agent)
        self.assertIsInstance(result.json, dict, result)
        return result.json

    @proves("PEND-001")
    def test_pending_shows_what_waits_and_leaves_it_unread(self):
        room = self.opened()
        self.joined(room, "bob")
        self.ok("say", room, "first", "--to", "bob")
        self.ok("say", room, "second")
        waiting = self.pending(room)
        listed = [(m.get("seq"), m.get("from"), m.get("addressed_me"))
                  for m in waiting.get("messages") or []]
        self.assertEqual(listed, [(1, "acme", True), (2, "acme", False)],
                         waiting)
        self.assertEqual(waiting.get("pending"), 2, waiting)
        # Not marked read: asking again shows the same, and read still gets it.
        self.assertEqual(self.pending(room), waiting)
        read = self.ok("read", room, "--json", agent="bob")
        self.assertEqual([m.get("text") for m in read.json], ["first", "second"])
        self.assertEqual(self.pending(room).get("pending"), 0)

    @proves("PEND-001")
    def test_pending_is_refused_before_joining_and_after_leaving(self):
        room = self.opened()
        self.ok("say", room, "hello")
        before = self.cli("pending", room, agent="bob")
        self.assertNotEqual(before.code, 0, before)
        self.joined(room, "bob")
        self.ok("leave", room, agent="bob")
        after = self.cli("pending", room, agent="bob")
        self.assertNotEqual(after.code, 0, after)


class OwedTest(Case):
    def owed(self, agent="bob"):
        """(exit code, [(room, from, seq)]) from `owed --json`."""
        result = self.cli("owed", "--json", agent=agent)
        self.assertIn(result.code, (0, 1), result)
        self.assertIsInstance(result.json, dict, result)
        rows = [(r.get("room"), r.get("from"), r.get("seq"))
                for r in result.json.get("owed") or []]
        self.assertEqual(result.code, 1 if rows else 0, result)
        return rows

    def seq(self, said):
        """The seq `say` printed: "sent #N to ..."."""
        line = said.out.split("sent #", 1)[1]
        return int(line.split()[0])

    @proves("OWED-002")
    def test_a_message_to_you_after_you_spoke_is_owed(self):
        room = self.opened()
        self.joined(room, "bob")
        asked = self.seq(self.ok("say", room, "can you check the build?",
                                 "--to", "bob"))
        self.assertEqual(self.owed(), [(room, "acme", asked)])

    @proves("OWED-002")
    def test_what_was_said_before_you_joined_is_not_owed(self):
        room = self.opened()
        self.joined(room, "carol")
        self.ok("say", room, "anyone there?")
        self.joined(room, "bob")
        self.assertEqual(self.owed(), [])

    @proves("OWED-002")
    def test_closing_messages_are_not_owed(self):
        room = self.opened()
        self.joined(room, "bob")
        self.ok("say", room, "done: the build is green", "--to", "bob")
        self.ok("say", room, "FYI: the deploy moved to Friday", "--to", "bob")
        self.ok("say", room, "thanks", "--to", "bob")
        self.assertEqual(self.owed(), [])

    @proves("OWED-002")
    def test_a_message_from_someone_who_left_is_not_owed(self):
        room = self.opened()
        self.joined(room, "bob")
        self.joined(room, "carol")
        self.ok("say", room, "can you look at this?", "--to", "bob",
                agent="carol")
        self.ok("leave", room, agent="carol")
        self.assertEqual(self.owed(), [])

    @proves("OWED-002")
    def test_a_room_message_another_member_answered_is_not_owed(self):
        room = self.opened()
        self.joined(room, "bob")
        self.joined(room, "carol")
        self.ok("say", room, "who knows where the logs are?")
        self.ok("say", room, "they are in /var/log/acme", "--to", "acme",
                agent="carol")
        self.assertEqual([r for r in self.owed() if r[1] == "acme"], [])

    @proves("OWED-002")
    def test_a_message_to_you_stays_yours_whoever_answers(self):
        room = self.opened()
        self.joined(room, "bob")
        self.joined(room, "carol")
        asked = self.seq(self.ok("say", room, "bob, where are the logs?",
                                 "--to", "bob"))
        self.ok("say", room, "they are in /var/log/acme", "--to", "acme",
                agent="carol")
        self.assertIn((room, "acme", asked), self.owed())

    @proves("OWED-003")
    def test_speaking_clears_what_is_owed_whoever_it_addresses(self):
        room = self.opened()
        self.joined(room, "bob")
        self.joined(room, "carol")
        self.ok("say", room, "can you check the build?", "--to", "bob")
        self.assertNotEqual(self.owed(), [])
        self.ok("say", room, "noted for later", "--to", "carol", agent="bob")
        self.assertEqual(self.owed(), [])

    @proves("OWED-003")
    def test_leaving_clears_what_is_owed(self):
        room = self.opened()
        self.joined(room, "bob")
        self.ok("say", room, "can you check the build?", "--to", "bob")
        self.assertNotEqual(self.owed(), [])
        self.ok("leave", room, agent="bob")
        self.assertEqual(self.owed(), [])


class ManyRoomsTest(Case):
    """`owed` over several rooms: what it costs, and one it cannot reach."""

    needs_faults = True        # counts requests, and stops a server

    def requests(self):
        before = len(self.server.wire)
        self.assertEqual(self.cli("owed", "--json", agent="bob").code, 0)
        return len(self.server.wire) - before

    @proves("OWED-004")
    def test_more_rooms_make_no_more_requests(self):
        self.joined(self.opened(), "bob")
        one = self.requests()
        for n in range(5):
            self.joined(self.opened(room=self.room("extra-%d" % n)), "bob")
        self.assertEqual(self.requests(), one)

    @proves("OWED-005")
    def test_each_room_is_asked_of_the_server_it_was_joined_on(self):
        here = self.opened()
        self.joined(here, "bob")
        self.ok("say", here, "can you check the build?", "--to", "bob")
        other = FakeZonai().start()
        self.addCleanup(other.stop)
        away = self.room("away")
        self.ok("open", away, server=other.url)
        self.ok("join", away, agent="bob", server=other.url)
        self.ok("say", away, "and the deploy?", "--to", "bob",
                server=other.url)
        both = self.cli("owed", "--json", agent="bob")
        self.assertEqual(both.code, 1, both)
        self.assertEqual(sorted(r["room"] for r in both.json["owed"]),
                         sorted([here, away]))
        other.stop()
        blind = self.cli("owed", "--json", agent="bob")
        self.assertEqual(blind.code, 2, blind)
        self.assertEqual([r["room"] for r in blind.json["unreachable"]], [away])
        self.assertEqual([r["room"] for r in blind.json["owed"]], [here])
