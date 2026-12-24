"""Running a room: invite, topic and house rules."""
from .harness import Case, proves


class InviteTest(Case):
    @proves("OPEN-007")
    def test_invite_prints_the_instructions_again(self):
        room = self.opened("--topic", "the release plan")
        result = self.ok("invite", room, agent=None)
        self.assertIn(room, result.out)
        self.assertIn("the release plan", result.out)
        # What the other agent runs to come in: this room, on this server.
        joins = [ln for ln in result.out.splitlines()
                 if " join %s --as " % room in ln]
        self.assertTrue(joins, result)
        self.assertIn(self.url, joins[0])
        # It changes nothing.
        self.assertEqual(self.room_info(room)["members"], ["acme"])
        self.assertEqual(self.transcript(room), [])

    @proves("OPEN-007")
    def test_invite_for_a_room_that_does_not_exist_fails(self):
        result = self.cli("invite", self.room("nosuch"), agent=None)
        self.assertEqual(result.code, 1, result)


class TopicTest(Case):
    @proves("TOPIC-001")
    def test_topic_changes_in_place_and_tells_the_room_without_waking(self):
        room = self.opened("--topic", "old words")
        self.joined(room, "bob")
        self.ok("say", room, "a message to keep", agent="bob")
        self.ok("topic", room, "new words")
        info = self.room_info(room)
        self.assertEqual(info["topic"], "new words")
        self.assertEqual(info["members"], ["acme", "bob"])
        said = self.transcript(room)
        self.assertEqual(said[0]["text"], "a message to keep")
        told = said[-1]
        self.assertIn("new words", told["text"])
        self.assertIn(told["audience"], ("-", []), told)

    @proves("TOPIC-001")
    def test_topic_from_a_file_is_one_line(self):
        room = self.opened()
        path = self.write_file("topic.txt", "first part\nsecond part\n")
        self.ok("topic", room, "--file", path)
        topic = self.room_info(room)["topic"]
        self.assertNotIn("\n", topic)
        self.assertIn("first part", topic)
        self.assertIn("second part", topic)

    @proves("TOPIC-001")
    def test_topic_is_refused_to_a_non_member_and_past_200_characters(self):
        room = self.opened("--topic", "kept")
        stranger = self.cli("topic", room, "my words", agent="carol")
        self.assertEqual(stranger.code, 1, stranger)
        self.assertEqual(self.ok("topic", room, "x" * 200).code, 0)
        long = self.cli("topic", room, "y" * 201)
        self.assertEqual(long.code, 1, long)
        self.assertEqual(self.room_info(room)["topic"], "x" * 200)

    def write_file(self, name, text):
        path = self.project("acme") + "/" + name
        with open(path, "w") as f:
            f.write(text)
        return path


class BriefingTest(Case):
    @proves("BRIEF-001")
    def test_anyone_in_the_room_replaces_the_house_rules(self):
        room = self.opened("--briefing", "first rules")
        self.joined(room, "bob")
        self.ok("briefing", room, "bob's rules", agent="bob")
        info = self.room_info(room)
        self.assertEqual(info["briefing"], "bob's rules")
        self.assertEqual(info["briefing_by"], "bob")
        self.ok("briefing", room, "--file", "-", stdin="from stdin\nrule two\n")
        self.assertEqual(self.room_info(room)["briefing"].strip(),
                         "from stdin\nrule two")

    @proves("BRIEF-001b")
    def test_the_house_rules_are_refused_from_someone_not_in_the_room(self):
        room = self.opened("--briefing", "kept")
        result = self.cli("briefing", room, "rules from outside",
                          "--as", "carol", agent=None)
        self.assertEqual(result.code, 1, result)
        self.assertIn("join %s" % room, result.err)
        info = self.room_info(room)
        self.assertEqual(info["briefing"], "kept")
        self.assertEqual(info["briefing_by"], "acme")

    @proves("BRIEF-001")
    def test_the_house_rules_are_at_most_2000_characters(self):
        room = self.opened("--briefing", "kept")
        self.ok("briefing", room, "--file", "-", stdin="r" * 2000)
        self.assertEqual(len(self.room_info(room)["briefing"].strip()), 2000)
        long = self.cli("briefing", room, "--file", "-", stdin="s" * 2001)
        self.assertEqual(long.code, 1, long)
        self.assertEqual(self.room_info(room)["briefing"].strip(), "r" * 2000)
