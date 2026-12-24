"""Ending a room for good: delete, and the room that closes when everyone is
done."""
import json
import time
import urllib.request

from .harness import Case, proves


class DeleteTest(Case):
    def busy_room(self):
        room = self.opened()
        self.joined(room, "bob")
        for n in range(3):
            self.ok("say", room, "message %d" % n, agent="bob")
        return room

    @proves("DEL-001")
    def test_without_yes_it_says_what_would_go_and_destroys_nothing(self):
        # The exit code here is not judged: the lead is settling it on main.
        room = self.busy_room()
        before = self.transcript(room)
        result = self.cli("delete", room)
        self.assertIn("--yes", result.both)
        self.assertRegex(result.both, r"\b3 message")
        self.assertEqual(self.transcript(room), before)
        self.assertEqual(self.room_info(room)["members"], ["acme", "bob"])

    @proves("DEL-001")
    def test_with_yes_the_room_and_its_transcript_are_gone(self):
        room = self.busy_room()
        self.ok("delete", room, "--yes")
        listed = self.ok("channels", "--all", "--json", agent=None)
        self.assertEqual([r for r in listed.json if r["name"] == room], [])
        # The same name opens a new room with nothing in it.
        self.opened(room=room)
        self.assertEqual(self.transcript(room), [])
        self.assertEqual(self.room_info(room)["members"], ["acme"])

    @proves("DEL-001")
    def test_only_a_member_may_delete(self):
        room = self.busy_room()
        for args in (("delete", room), ("delete", room, "--yes")):
            refused = self.cli(*args, agent="carol")
            self.assertEqual(refused.code, 1, refused)
        self.assertEqual(len(self.transcript(room)), 3)


class EveryoneDoneTest(Case):
    def room_nobody_created_here(self):
        """A room whose creator is not a member: written to the store
        directly, since no command makes one."""
        room = self.room("orphan")
        body = json.dumps({"table": "channels", "object": {
            "name": room, "topic": None, "created_by": "zed", "closed": 0,
            "broadcast": 0, "max_messages": 600, "message_count": 0,
            "created_at": int(time.time() * 1000)}}).encode()
        request = urllib.request.Request(
            self.url + "/db", data=body, method="POST",
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as answer:
            self.assertEqual(answer.status // 100, 2)
        return room

    @proves("LEAVE-005")
    def test_the_room_closes_when_its_last_member_is_done(self):
        room = self.room_nobody_created_here()
        self.joined(room, "acme")
        self.joined(room, "bob")
        self.ok("leave", room, agent="bob")
        self.assertFalse(self.room_info(room)["closed"])
        self.ok("leave", room, agent="acme")
        info = self.room_info(room)
        self.assertTrue(info["closed"], info)
        self.assertEqual(sorted(info["done"]), ["acme", "bob"])
        refused = self.cli("say", room, "anyone?", agent="bob")
        self.assertNotEqual(refused.code, 0, refused)
