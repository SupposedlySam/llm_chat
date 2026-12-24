"""Broadcast rooms: they wake nobody by default, and everyone is in them."""
import os

from .harness import Case, proves

SESSION = "c0ffee00-1111-4222-8333-444455556666"
STUB = "5ab0de00-7777-4888-9999-aaaabbbbcccc"
KEPT = "6bc1ef11-dddd-4eee-8fff-000011112222"


class BroadcastTest(Case):
    def in_session(self, session, *args, **kw):
        result = self.cli(*args, agent=None,
                          env={"CLAUDE_CODE_SESSION_ID": session}, **kw)
        self.assertEqual(result.code, 0, result)
        return result

    @proves("OPEN-006", "BCAST-001")
    def test_a_broadcast_room_wakes_nobody_by_default(self):
        room = self.opened("--broadcast")
        self.assertTrue(self.room_info(room)["broadcast"])
        self.assertFalse(self.room_info(self.opened(room=self.room("plain")))
                         ["broadcast"])
        self.joined(room, "bob")
        self.joined(room, "carol")
        said = self.ok("say", room, "for the record")
        self.assertIn("wakes nobody", said.out)
        self.assertNotIn("wakes bob", said.out)
        addressed = self.ok("say", room, "bob, a question", "--to", "bob")
        self.assertIn("wakes bob", addressed.out)

    @proves("BCAST-001", "BCAST-003")
    def test_sync_joins_broadcast_rooms_opened_since_identify(self):
        self.ok("identify", "carol", agent="carol")
        late = self.opened("--broadcast", room=self.room("late"), agent="bob")
        self.assertNotIn("carol", self.room_info(late)["members"])
        first = self.ok("sync", agent="carol")
        self.assertIn(late, first.out)
        self.assertIn("carol", self.room_info(late)["members"])
        # Nothing left to join: quiet.
        again = self.ok("sync", agent="carol")
        self.assertEqual(again.out.strip(), "")

    @proves("BCAST-001")
    def test_sync_without_a_name_joins_nothing(self):
        late = self.opened("--broadcast", room=self.room("late"), agent="bob")
        self.ok("sync", agent="carol")
        self.assertEqual(self.room_info(late)["members"], ["bob"])

    @proves("BCAST-002")
    def test_mode_needs_yes_and_tells_the_room_without_waking_it(self):
        room = self.opened()
        self.joined(room, "bob")
        self.joined(room, "carol")
        refused = self.cli("mode", room, "broadcast")
        self.assertEqual(refused.code, 1, refused)
        self.assertIn("--yes", refused.err)
        self.assertFalse(self.room_info(room)["broadcast"])
        self.assertEqual(self.transcript(room), [])
        self.ok("mode", room, "broadcast", "--yes")
        self.assertTrue(self.room_info(room)["broadcast"])
        (told,) = self.transcript(room)
        self.assertIn(told["audience"], ("-", []), told)
        self.assertIn("broadcast", told["text"].lower())
        # ...and back, the same way.
        self.assertEqual(self.cli("mode", room, "ordinary").code, 1)
        self.assertTrue(self.room_info(room)["broadcast"])
        self.ok("mode", room, "ordinary", "--yes")
        self.assertFalse(self.room_info(room)["broadcast"])
        last = self.transcript(room)[-1]
        self.assertIn(last["audience"], ("-", []), last)

    @proves("BCAST-003")
    def test_repair_drops_a_shared_entry_this_session_overrides(self):
        room = self.opened(agent="bob")
        # A terminal's join is the checkout's shared record...
        terminal = self.cli("join", room, "--as", "oldname", agent=None)
        self.assertEqual(terminal.code, 0, terminal)
        # ...which this session overrides under a name of its own.
        self.in_session(SESSION, "join", room, "--as", "newname")
        fresh = "0123abcd-0000-4000-8000-000000000001"
        before = self.in_session(fresh, "identify", "--json").json
        self.assertEqual(before["by_room"], {room: "oldname"})
        repaired = self.in_session(SESSION, "sync", "--repair")
        self.assertIn(room, repaired.out)
        self.assertIn("oldname", repaired.out)
        after = self.cli("identify", "--json", agent=None,
                         env={"CLAUDE_CODE_SESSION_ID": fresh})
        self.assertEqual(after.json["by_room"], {}, after)
        # The session's own record is untouched.
        self.assertEqual(self.in_session(SESSION, "identify", "--json")
                         .json["by_room"], {room: "newname"})

    @proves("BCAST-003")
    def test_repair_removes_stub_sessions_and_lists_the_ones_it_kept(self):
        room = self.opened(agent="bob")
        self.in_session(SESSION, "join", room, "--as", "acme")
        # Two ids that read once and never joined: stubs.
        self.in_session(STUB, "read", room, "--peek", "--as", "acme")
        self.in_session(KEPT, "read", room, "--peek", "--as", "acme")
        # One of them holds an undelivered wake (its documented place), which
        # is not nothing.
        held = os.path.join(self.project("acme"), ".llm_chat", "sessions",
                            KEPT, "wake.undelivered")
        os.makedirs(os.path.dirname(held), exist_ok=True)
        with open(held, "w") as f:
            f.write("a message nobody saw\n")
        repaired = self.in_session(SESSION, "sync", "--repair")
        self.assertIn("removed 1 stub", repaired.out)
        self.assertIn("kept", repaired.out)
        self.assertIn(KEPT, repaired.out)
        self.assertNotIn(STUB, repaired.out)
        self.assertNotIn(SESSION, repaired.out)
        with open(held) as f:
            self.assertEqual(f.read(), "a message nobody saw\n")
        again = self.in_session(SESSION, "sync", "--repair")
        self.assertIn("no empty stub session to remove", again.out)
        self.assertIn(KEPT, again.out)
