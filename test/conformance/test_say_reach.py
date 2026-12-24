"""What `say` tells the sender: rejoining, the one-time reminder, the cap."""
from .harness import Case, proves


class ReminderTest(Case):
    @proves("SAY-010")
    def test_speaking_in_a_room_you_left_rejoins_it_and_says_so(self):
        room = self.opened()
        self.joined(room, "bob")
        self.ok("leave", room, agent="bob")
        self.assertIn("bob", self.room_info(room)["done"])
        back = self.ok("say", room, "one more thing", agent="bob")
        self.assertIn("rejoins", back.out)
        self.assertNotIn("bob", self.room_info(room)["done"])
        again = self.ok("say", room, "and another", agent="bob")
        self.assertNotIn("rejoins", again.out)

    @proves("SAY-012")
    def test_the_first_unaddressed_message_to_three_says_it_woke_everyone(self):
        room = self.opened()
        self.joined(room, "bob")
        self.joined(room, "carol")
        first = self.ok("say", room, "the build is green")
        self.assertIn("woke all of them", first.out)
        self.assertIn("--to", first.out.partition("woke all of them")[2])
        second = self.ok("say", room, "and the tests too")
        self.assertNotIn("woke all of them", second.out)

    @proves("SAY-012")
    def test_a_room_of_two_gets_no_reminder(self):
        room = self.opened()
        self.joined(room, "bob")
        said = self.ok("say", room, "the build is green")
        self.assertNotIn("woke all of them", said.out)


class CapWarningTest(Case):
    @proves("CAP-004")
    def test_say_warns_from_90_percent_of_the_cap(self):
        room = self.opened("--max-messages", "10")
        for n in range(1, 9):
            said = self.ok("say", room, "message %d" % n)
            self.assertNotIn("left before", said.out + said.err, n)
        ninth = self.ok("say", room, "message 9")
        self.assertIn("1 messages left before %s closes" % room,
                      ninth.out + ninth.err)
