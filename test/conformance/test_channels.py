"""Listing rooms, and naming the server to list them from."""
from .harness import Case, proves

SESSION = "d4c3b2a1-0000-4000-8000-0000000000dd"
RECORD = {"name", "topic", "closed", "closed_reason", "broadcast", "briefing",
          "briefing_by", "message_count", "max_messages", "created_at",
          "members", "done"}


class ListTest(Case):
    def setUp(self):
        super().setUp()
        self.session = SESSION
        self.mine = self.opened(room=self.room("team-mine"))
        self.left = self.opened(room=self.room("team-left"), agent="bob")
        self.ok("join", self.left)
        self.ok("leave", self.left)
        self.other = self.opened(room=self.room("other"), agent="bob")
        self.shut = self.opened(room=self.room("team-shut"), agent="bob")
        self.ok("close", self.shut, "--reason", "finished", agent="bob")
        self.known = {self.mine, self.left, self.other, self.shut}

    def names(self, *flags):
        result = self.ok("channels", *flags, agent=None)
        return {line.split()[0] for line in result.out.splitlines()
                if line and not line[0].isspace()} & self.known

    @proves("CHAN-001")
    def test_open_rooms_by_default_and_closed_ones_on_request(self):
        self.assertEqual(self.names(), {self.mine, self.left, self.other})
        self.assertEqual(self.names("--all"), self.known)
        self.assertEqual(self.names("--closed"), {self.shut})
        self.assertEqual(self.names("--prefix", self.room("team-")[:5]),
                         {self.mine, self.left})

    @proves("CHAN-001")
    def test_the_default_listing_shows_members(self):
        result = self.ok("channels", agent=None)
        block = result.out.partition(self.other)[2]
        self.assertIn("bob", block.split("\n\n")[0])

    @proves("CHAN-001")
    def test_mine_counts_every_name_and_awaiting_me_drops_rooms_left(self):
        # The same session in another room under a second name.
        self.ok("join", self.other, "--as", "acme-two", agent=None)
        self.assertEqual(self.names("--mine"),
                         {self.mine, self.left, self.other})
        self.assertEqual(self.names("--awaiting-me"), {self.mine, self.other})


class RecordTest(Case):
    @proves("CHAN-002")
    def test_json_gives_one_full_record_per_room_closed_ones_too(self):
        room = self.opened("--topic", "t", "--briefing", "b")
        shut = self.opened(room=self.room("shut"))
        self.ok("close", shut, "--reason", "finished")
        result = self.ok("channels", "--json", agent=None)
        found = {r["name"]: r for r in result.json}
        self.assertEqual(set(found), {room, shut})
        for record in found.values():
            self.assertEqual(set(record), RECORD, record)
        self.assertTrue(found[shut]["closed"])
        self.assertEqual(found[room]["members"], ["acme"])
        self.assertEqual(found[room]["briefing"], "b")

    @proves("CHAN-002")
    def test_counts_gives_only_the_counts_and_asks_for_no_members(self):
        room = self.opened()
        self.ok("say", room, "one")
        if self.server:
            asked = len(self.server.wire)
        result = self.ok("channels", "--counts", agent=None)
        (record,) = [r for r in result.json if r["name"] == room]
        self.assertEqual(set(record),
                         {"name", "message_count", "closed", "created_at"})
        self.assertEqual(record["message_count"], 1)
        if self.server:
            tables = {w[1] for w in self.server.wire[asked:]}
            self.assertNotIn("memberships", tables)


class ServerTest(Case):
    @proves("SERVER-001")
    def test_the_environment_names_the_server(self):
        room = self.opened()
        result = self.cli_without_server_flag(
            "channels", "--json", env={"LLM_CHAT_SERVER": self.url},
            agent=None)
        self.assertEqual(result.code, 0, result)
        self.assertIn(room, [r["name"] for r in result.json])

    @proves("SERVER-001")
    def test_server_before_the_command_wins_over_the_environment(self):
        room = self.opened()
        # The environment names a port nothing listens on.
        nowhere = "http://127.0.0.1:9"
        result = self.cli("channels", "--json", agent=None,
                          env={"LLM_CHAT_SERVER": nowhere})
        self.assertEqual(result.code, 0, result)
        self.assertIn(room, [r["name"] for r in result.json])
        unreachable = self.cli_without_server_flag(
            "channels", "--json", env={"LLM_CHAT_SERVER": nowhere},
            agent=None)
        self.assertNotEqual(unreachable.code, 0, unreachable)
