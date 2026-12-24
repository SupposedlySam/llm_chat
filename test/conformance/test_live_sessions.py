"""What the program makes of the sessions the host says are running.

Only liveness is faked: the host's `claude agents --json` answers from a list
the case writes (harness `live_sessions`). Rooms, names and messages are the
program's own, through the fake server.
"""
from .harness import Case, proves

ONE = "a1b2c3d4-0000-4000-8000-00000000000a"
TWO = "a1b2c3d4-0000-4000-8000-00000000000b"
THREE = "a1b2c3d4-0000-4000-8000-00000000000c"


def room_lines(text, room):
    """The block `channels` prints for `room`."""
    out, inside = [], False
    for line in text.splitlines():
        if line and not line[0].isspace():
            inside = line.split()[0] == room
        elif inside:
            out.append(line.strip())
    return "\n".join(out)


class LiveSessionsTest(Case):
    def as_session(self, session, *args):
        """Run in project acme with no --as: what a session's own call sends."""
        env = {"CLAUDE_CODE_SESSION_ID": session or ""}
        return self.cli(*args, agent=None, env=env)

    def ok_as(self, session, *args):
        result = self.as_session(session, *args)
        self.assertEqual(result.code, 0, result)
        return result

    @proves("IDENT-003")
    def test_the_project_name_is_refused_while_another_session_runs_here(self):
        room = self.opened(agent="bob")
        self.ok_as(None, "identify", "--project", "acme")
        self.live_sessions([self.live_row(ONE), self.live_row(TWO)])
        for args in (("join", room), ("open", self.room("fresh")),
                     ("setup", room)):
            refused = self.as_session(TWO, *args)
            self.assertEqual(refused.code, 1, refused)
            self.assertIn("PROJECT name", refused.both)
        self.assertNotIn("acme", self.room_info(room)["members"])
        # Alone in the checkout, the same session may fall back to it.
        self.live_sessions([self.live_row(TWO)])
        self.ok_as(TWO, "join", room)
        self.assertIn("acme", self.room_info(room)["members"])

    @proves("IDENT-006")
    def test_a_room_another_session_holds_under_the_name_needs_as(self):
        room = self.opened(agent="bob")
        # The checkout's shared record says acme is in the room...
        self.ok_as(None, "join", room, "--as", "acme")
        # ...and session ONE holds it under that name now.
        self.ok_as(ONE, "join", room, "--as", "acme")
        self.live_sessions([self.live_row(ONE), self.live_row(TWO)])
        before = len(self.transcript(room))
        for args in (("say", room, "hello"), ("join", room), ("leave", room)):
            refused = self.as_session(TWO, *args)
            self.assertEqual(refused.code, 1, refused)
            self.assertIn("never chose that name", refused.both)
            self.assertIn(ONE[:8], refused.both)  # the short id names it
        self.assertEqual(len(self.transcript(room)), before)
        self.assertNotIn("acme", self.room_info(room)["done"])
        # Naming it is the way through.
        self.ok_as(TWO, "say", room, "hello", "--as", "acme")
        self.assertEqual(len(self.transcript(room)), before + 1)
        # With no other session holding it, the inherited room just works.
        self.live_sessions([self.live_row(THREE)])
        self.ok_as(THREE, "say", room, "alone now")

    @proves("WHO-001")
    def test_who_fails_when_the_host_cannot_be_asked(self):
        self.assert_host_is_the_stub()
        result = self.cli("who", agent=None)
        self.assertEqual(result.code, 1, result)
        self.assertIn("CANNOT TELL", result.both)

    @proves("WHO-001")
    def test_who_lists_each_identity_and_how_it_was_attributed(self):
        room = self.opened(agent="bob")
        self.ok_as(ONE, "identify", "acme")
        self.ok_as(TWO, "join", room, "--as", "joiner")
        # bob's checkout has a shared record and no session record.
        self.joined(room, "carol")
        self.live_sessions([self.live_row(ONE), self.live_row(TWO),
                            self.live_row(THREE, agent="bob",
                                          no_process=True)])
        self.assert_host_is_the_stub()
        listed = self.cli("who", agent=None)
        self.assertEqual(listed.code, 0, listed)
        blocks = self.blocks(listed.out)
        self.assertIn("declared", blocks["acme"])
        self.assertIn(ONE, blocks["acme"])
        self.assertIn("joined #%s" % room, blocks["joiner"])
        self.assertIn(TWO, blocks["joiner"])
        self.assertIn("(inferred)", blocks["bob"])
        self.assertIn("NO PID", blocks["bob"])
        self.assertNotIn("carol", blocks)
        found = self.cli("who", "--json", agent=None)
        self.assertEqual(found.code, 0, found)
        records = {r["identity"]: r for r in found.json["identities"]}
        self.assertEqual(sorted(records), ["acme", "bob", "joiner"])
        self.assertEqual([s["sessionId"] for s in records["joiner"]["sessions"]],
                         [TWO])
        # Only this case's sessions: nothing from the machine running it.
        ids = {s["sessionId"] for r in records.values() for s in r["sessions"]}
        self.assertEqual(ids, {ONE, TWO, THREE})

    @proves("WHO-001")
    def test_who_with_nobody_live_says_so_and_succeeds(self):
        self.live_sessions([])
        result = self.cli("who", agent=None)
        self.assertEqual(result.code, 0, result)
        self.assertIn("no identity", result.out)
        self.assertEqual(self.cli("who", "--json", agent=None)
                         .json["identities"], [])

    @staticmethod
    def blocks(text):
        """`who` output by identity: each unindented line opens a block."""
        found, name = {}, None
        for line in text.splitlines():
            if line and not line[0].isspace():
                name = line.strip()
                found[name] = ""
            elif name:
                found[name] += line + "\n"
        return found

    @proves("CHAN-003")
    def test_live_channels_split_members_and_say_when_it_cannot_tell(self):
        room = self.opened()
        self.ok("identify", "acme", agent=None,
                env={"CLAUDE_CODE_SESSION_ID": ONE})
        self.joined(room, "bob")
        self.joined(room, "carol")
        self.live_sessions([self.live_row(ONE),
                            self.live_row(TWO, agent="bob", no_process=True)])
        live = self.cli("channels", "--live", agent=None)
        self.assertEqual(live.code, 0, live)
        lines = room_lines(live.out, room)
        self.assertIn("here: acme", lines)
        self.assertRegex(lines, r"CANNOT TELL[^\n]*: bob")
        self.assertRegex(lines, r"away[^\n]*carol")
        self.live_sessions(None)
        unasked = self.cli("channels", "--live", agent=None)
        self.assertIn("CANNOT TELL", room_lines(unasked.both, room))

    @proves("SAY-011")
    def test_say_reports_who_it_woke_and_who_was_left_a_message(self):
        room = self.opened()
        self.joined(room, "bob")
        self.joined(room, "carol")
        self.joined(room, "ghost")
        self.ok("identify", "bob", agent="bob",
                env={"CLAUDE_CODE_SESSION_ID": TWO})
        self.ok("identify", "carol", agent="carol",
                env={"CLAUDE_CODE_SESSION_ID": THREE})
        self.live_sessions([self.live_row(TWO, agent="bob"),
                            self.live_row(THREE, agent="carol")])
        said = self.ok("say", room, "bob, a question", "--to", "bob")
        self.assertIn("wakes bob", said.out)
        self.assertIn("passive for", said.out)
        self.assertIn("carol", said.out.partition("passive for")[2])
        self.assertNotIn("LEFT FOR bob", said.out)
        left = self.ok("say", room, "ghost, when you are back", "--to", "ghost")
        self.assertIn("LEFT FOR ghost — no live session, so nobody was woken",
                      left.out)
        self.assertNotIn("wakes ghost", left.out)
