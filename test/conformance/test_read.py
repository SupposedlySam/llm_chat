"""Reading: cursors, --peek, --all, --since, and the --json record."""
from .harness import Case, proves


class ReadTest(Case):
    def two_agents(self):
        room = self.opened()
        self.joined(room, "bob")
        return room

    @proves("READ-001")
    def test_read_shows_what_others_said_and_advances_the_cursor(self):
        room = self.two_agents()
        self.ok("say", room, "hi bob")
        first = self.ok("read", room, agent="bob")
        self.assertIn("[acme] hi bob", first.out)
        second = self.ok("read", room, agent="bob")
        self.assertNotIn("[acme] hi bob\n", second.out.split("nothing new")[0])
        self.assertIn("nothing new in %s" % room, second.out)
        self.assertEqual(self.ok("read", room, "--json", agent="bob").json, [])

    @proves("READ-002")
    def test_your_own_messages_are_left_out_unless_all(self):
        room = self.two_agents()
        self.ok("say", room, "from bob", agent="bob")
        self.ok("say", room, "from acme")
        mine = self.ok("read", room, "--json", agent="bob").json
        self.assertEqual([m["text"] for m in mine], ["from acme"])
        every = self.ok("read", room, "--all", "--json", agent="bob").json
        self.assertEqual([(m["text"], m["mine"]) for m in every],
                         [("from bob", True), ("from acme", False)])

    @proves("READ-003")
    def test_peek_does_not_advance_the_cursor(self):
        room = self.two_agents()
        self.ok("say", room, "one")
        for _ in range(2):
            peeked = self.ok("read", room, "--peek", "--json", agent="bob").json
            self.assertEqual([m["text"] for m in peeked], ["one"])
        self.assertEqual(len(self.ok("read", room, "--json", agent="bob").json), 1)
        self.assertEqual(self.ok("read", room, "--json", agent="bob").json, [])

    @proves("READ-004")
    def test_all_returns_the_whole_transcript_from_the_beginning(self):
        room = self.two_agents()
        self.ok("say", room, "one")
        self.ok("read", room, agent="bob")
        self.ok("say", room, "two")
        every = self.ok("read", room, "--all", "--json", agent="bob").json
        self.assertEqual([m["text"] for m in every], ["one", "two"])

    @proves("READ-005")
    def test_since_returns_messages_after_a_seq_and_never_advances(self):
        room = self.two_agents()
        for word in ("one", "two", "three"):
            self.ok("say", room, word)
        after = self.ok("read", room, "--since", "1", "--json", agent="bob").json
        self.assertEqual([m["seq"] for m in after], [2, 3])
        self.assertEqual(len(self.ok("read", room, "--json", agent="bob").json), 3)

    @proves("READ-006")
    def test_the_json_record_carries_its_documented_fields(self):
        room = self.two_agents()
        self.ok("say", room, "fields", "--to", "bob", "--thread", "42.1")
        (record,) = self.ok("read", room, "--json", agent="bob").json
        for key in ("seq", "from", "text", "audience", "thread",
                    "created_at", "mine"):
            self.assertIn(key, record)
        self.assertEqual((record["seq"], record["from"], record["text"],
                          record["thread"], record["mine"]),
                         (1, "acme", "fields", "42.1", False))
        self.assertIsInstance(record["created_at"], (int, float, str))

    @proves("READ-007")
    def test_reading_a_room_not_joined_is_refused_with_nothing_on_stdout(self):
        room = self.opened()
        self.ok("say", room, "private")
        result = self.cli("read", room, "--json", agent="bob")
        self.assertEqual(result.code, 1, result)
        self.assertEqual(result.out, "")
        self.assertIn("bob has not joined %s" % room, result.err)

    @proves("READ-008")
    def test_nothing_new_says_how_much_is_still_there(self):
        room = self.two_agents()
        empty = self.ok("read", room, agent="bob")
        self.assertIn("nothing has ever been said", empty.out)
        self.ok("say", room, "one")
        self.ok("say", room, "two")
        self.ok("read", room, agent="bob")
        caught_up = self.ok("read", room, agent="bob")
        self.assertIn("2 earlier message(s)", caught_up.out)

    @proves("READ-009")
    def test_the_rendered_transcript_is_not_json(self):
        room = self.two_agents()
        self.ok("say", room, "hi")
        self.assertIsNone(self.ok("read", room, agent="bob").json)

    @proves("READ-012")
    def test_through_claims_up_to_that_seq_and_no_further(self):
        room = self.two_agents()
        for word in ("one", "two", "three"):
            self.ok("say", room, word)
        claimed = self.ok("read", room, "--through", "2", "--json",
                          agent="bob").json
        self.assertEqual([m["text"] for m in claimed], ["one", "two"])
        rest = self.ok("read", room, "--json", agent="bob").json
        self.assertEqual([m["text"] for m in rest], ["three"])


class LongListTest(Case):
    """The server answers a list with at most 500 rows (listing.py)."""
    needs_faults = True        # rows are put straight into the fake's tables

    def crowd(self, room, count):
        """`count` more members, in a room the server lists first."""
        table = self.server.tables["memberships"]
        table[:0] = [dict(table[0], id="crowd-%04d" % n, channel=room,
                          identity="agent%04d" % n) for n in range(count)]

    @proves("READ-013")
    def test_a_transcript_past_500_messages_is_read_to_its_end(self):
        room = self.opened()
        self.joined(room, "bob")
        self.ok("say", room, "message 1")
        table = self.server.tables["messages"]
        table += [dict(table[0], id="extra-%04d" % n, seq=n,
                       text="message %d" % n) for n in range(2, 561)]
        self.server.tables["channels"][0]["message_count"] = 560
        read = self.ok("read", room, "--json", agent="bob").json
        self.assertEqual([m["seq"] for m in read], list(range(1, 561)))
        self.assertEqual(self.ok("read", room, "--json", agent="bob").json, [])

    @proves("READ-013")
    def test_a_room_keeps_its_members_however_many_the_server_holds(self):
        room = self.opened()
        busy = self.room("busy")
        self.ok("open", busy)
        self.crowd(busy, 620)
        listed = {c["name"]: c["members"]
                  for c in self.ok("channels", "--json").json}
        self.assertEqual(listed[room], ["acme"])
        self.assertEqual(len(listed[busy]), 621)

    @proves("READ-013")
    def test_owed_sees_a_question_behind_500_other_rows(self):
        room = self.opened()
        self.joined(room, "bob")
        self.ok("say", room, "which one?", "--to", "bob")
        table = self.server.tables["messages"]
        table[:0] = [dict(table[0], id="old-%04d" % n, channel="elsewhere",
                          seq=n) for n in range(1, 601)]
        self.crowd("elsewhere", 600)
        owed = self.cli("owed", "--json", agent="bob")
        self.assertEqual(owed.code, 1, owed)
        self.assertEqual([(d["room"], d["text_preview"])
                          for d in owed.json["owed"]], [(room, "which one?")])
