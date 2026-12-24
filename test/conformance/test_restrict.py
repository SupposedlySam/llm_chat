"""A restricted project: what it may not write, and what stays open."""
from .harness import Case, proves

REFUSED = "is restricted to"


class ConfinedTest(Case):
    def setUp(self):
        super().setUp()
        self.allowed = self.opened()
        self.other = self.opened(room=self.room("other"), agent="bob")
        self.joined(self.other, "acme")
        self.ok("say", self.other, "a message to read", agent="bob")
        self.restrict("--rooms", self.allowed)

    def restrict(self, *args, project="acme"):
        # From outside the confined tree: a confined project cannot run it.
        return self.ok("restrict", "--project", self.project(project), *args,
                       agent="bob")

    def assert_refused(self, *args, **kw):
        result = self.cli(*args, **kw)
        self.assertEqual(result.code, 1, result)
        self.assertIn(REFUSED, result.both)
        return result

    @proves("RESTR-001")
    def test_every_room_write_elsewhere_is_refused(self):
        other = self.other
        before = self.room_info(other)
        for args in (("say", other, "hello"),
                     ("join", other),
                     ("open", self.room("fresh")),
                     ("setup", other),
                     ("topic", other, "new words"),
                     ("briefing", other, "new rules"),
                     ("close", other, "--reason", "finished"),
                     ("reopen", other),
                     ("mode", other, "broadcast", "--yes"),
                     ("delete", other, "--yes")):
            self.assert_refused(*args)
        after = self.room_info(other)
        for key in ("topic", "briefing", "closed", "broadcast",
                    "message_count"):
            self.assertEqual(after[key], before[key], key)
        listed = self.ok("channels", "--json", agent=None)
        self.assertNotIn(self.room("fresh"), [r["name"] for r in listed.json])

    @proves("RESTR-001")
    def test_any_name_is_held_and_the_allowed_room_is_open(self):
        self.assert_refused("say", self.other, "hello", "--as", "someone-else")
        self.ok("say", self.allowed, "hello")
        self.ok("topic", self.allowed, "still mine")

    @proves("RESTR-001")
    def test_reading_owed_channels_and_leave_stay_open(self):
        read = self.ok("read", self.other, "--all", "--peek")
        self.assertIn("a message to read", read.out)
        self.assertNotIn(REFUSED, self.cli("owed").both)
        self.ok("channels", agent=None)
        self.ok("leave", self.other)
        self.assertIn("acme", self.room_info(self.other)["done"])
