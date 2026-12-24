"""Names: what a session calls itself, room by room, and where that is kept.

These cases need no live host: the `claude` stub cannot be asked, so they
judge only what a session records through its own commands. The rows that
need the host to list sessions are in test_live_sessions.
"""
from .harness import Case, proves

# Session ids shaped as the host's are: a uuid with hyphens.
SESSION_A = "4f2a9c1e-7b3d-4e8a-9f10-2b3c4d5e6f70"
SESSION_B = "9d81e0b2-55aa-4c3f-8e21-0f9e8d7c6b5a"


class IdentifyTest(Case):
    def run_as(self, session, *args, **kw):
        """The CLI in `session` (None: a terminal), from acme's project,
        with no --as unless the args carry it."""
        env = kw.pop("env", {}) or {}
        env["CLAUDE_CODE_SESSION_ID"] = session
        return self.cli(*args, agent=None, env=env, **kw)

    def ok_as(self, session, *args, **kw):
        result = self.run_as(session, *args, **kw)
        self.assertEqual(result.code, 0, result)
        return result

    def report(self, session):
        """`identify --json` for `session`, parsed."""
        result = self.run_as(session, "identify", "--json")
        self.assertIsInstance(result.json, dict, result)
        return result.json

    def members(self, room):
        return self.room_info(room)["members"]

    @proves("IDENT-001", "BCAST-001")
    def test_identify_names_the_session_for_every_join_and_joins_broadcast_rooms(self):
        news = self.opened("--broadcast", room=self.room("news"), agent="bob")
        room = self.opened(agent="bob")
        named = self.ok_as(SESSION_A, "identify", "acme")
        self.assertIn("acme", named.out)
        # ...joined the broadcast room that already existed...
        self.assertIn("acme", self.members(news))
        self.assertEqual(self.report(SESSION_A)["by_room"].get(news), "acme")
        # ...and every room it joins or opens takes that name, with no --as.
        self.ok_as(SESSION_A, "join", room)
        self.assertIn("acme", self.members(room))
        mine = self.ok_as(SESSION_A, "open", self.room("mine"))
        self.assertIn("acme", mine.out)
        self.assertEqual(self.members(self.room("mine")), ["acme"])

    @proves("IDENT-002")
    def test_identify_with_no_name_reports_each_room_and_changes_nothing(self):
        room = self.opened(agent="bob")
        other = self.opened(room=self.room("other"), agent="bob")
        self.ok_as(SESSION_A, "identify", "acme")
        self.ok_as(SESSION_A, "join", room)
        self.ok_as(SESSION_A, "join", other, "--as", "acme-two")
        before = self.report(SESSION_A)
        self.assertEqual(before["by_room"], {room: "acme", other: "acme-two"})
        self.assertEqual(sorted(before["posts_as"]), ["acme", "acme-two"])
        self.assertEqual(before["default"], "acme")
        plain = self.ok_as(SESSION_A, "identify")
        self.assertIn("'acme'", plain.out)
        self.assertIn("#" + room, plain.out)
        self.assertIn("'acme-two'", plain.out)
        self.assertIn("#" + other, plain.out)
        self.assertEqual(self.report(SESSION_A), before)
        self.assertEqual(sorted(self.members(room)), ["acme", "bob"])

    @proves("IDENT-002")
    def test_identify_with_nothing_recorded_says_so_and_fails(self):
        result = self.run_as(None, "identify")
        self.assertEqual(result.code, 1, result)
        self.assertIn("identify <name>", result.both)

    @proves("IDENT-004")
    def test_a_session_that_never_chose_a_name_gets_project_and_short_id(self):
        room = self.opened(agent="bob")
        self.ok_as(SESSION_A, "join", room)
        self.ok_as(SESSION_B, "join", room)
        names = sorted(n for n in self.members(room) if n != "bob")
        # Two sessions, two names: unique by construction.
        self.assertEqual(len(names), 2, names)
        owners = set()
        for name in names:
            self.assertTrue(name.startswith("acme-"), name)
            short = name[len("acme-"):]
            # A SHORT id: a non-empty start of the session's own id.
            owner = [s for s in (SESSION_A, SESSION_B)
                     if short and len(short) < len(s)
                     and (s.startswith(short)
                          or s.replace("-", "").startswith(short))]
            self.assertEqual(len(owner), 1, (name, owner))
            owners.add(owner[0])
        self.assertEqual(owners, {SESSION_A, SESSION_B})

    @proves("IDENT-005")
    def test_names_are_per_room_and_joined_rooms_keep_their_name(self):
        first = self.opened(agent="bob")
        second = self.opened(room=self.room("second"), agent="bob")
        third = self.opened(room=self.room("third"), agent="bob")
        self.ok_as(SESSION_A, "identify", "acme")
        self.ok_as(SESSION_A, "join", first)
        self.ok_as(SESSION_A, "join", second, "--as", "acme-two")
        self.ok_as(SESSION_A, "identify", "renamed")
        self.ok_as(SESSION_A, "join", third)
        for room, words in ((first, "in first"), (second, "in second"),
                            (third, "in third")):
            self.ok_as(SESSION_A, "say", room, words)
        said = {room: [m["from"] for m in self.transcript(room, agent="bob")
                       if m["text"].startswith("in ")]
                for room in (first, second, third)}
        self.assertEqual(said, {first: ["acme"], second: ["acme-two"],
                                third: ["renamed"]})

    @proves("IDENT-007")
    def test_each_session_keeps_its_own_record_of_rooms(self):
        first = self.opened(agent="bob")
        second = self.opened(room=self.room("second"), agent="bob")
        self.ok_as(SESSION_A, "join", first, "--as", "acme")
        self.ok_as(SESSION_B, "join", second, "--as", "acme-b")
        self.assertEqual(self.report(SESSION_A)["by_room"], {first: "acme"})
        self.assertEqual(self.report(SESSION_B)["by_room"], {second: "acme-b"})
        # The record a person is told to check is the session's own file.
        self.session = SESSION_A
        self.assertEqual(sorted(self.joined_file() or {}), [first])
        self.session = SESSION_B
        self.assertEqual(sorted(self.joined_file() or {}), [second])
        # A terminal with no session sees neither.
        self.assertEqual(self.report(None)["by_room"], {})

    @proves("IDENT-007")
    def test_an_empty_session_id_is_no_session(self):
        room = self.opened(agent="bob")
        self.ok_as("", "join", room, "--as", "acme")
        # Unset reads what empty wrote: one record, the project's.
        self.assertEqual(self.report(None)["by_room"], {room: "acme"})
        self.session = None
        self.assertEqual(sorted(self.joined_file() or {}), [room])

    @proves("LEGACY-001")
    def test_a_new_session_reads_the_shared_record_and_copies_it_on_first_write(self):
        room = self.opened(agent="bob")
        other = self.opened(room=self.room("other"), agent="bob")
        self.ok_as(None, "join", room, "--as", "acme")
        # A session with no record of its own sees the terminal's rooms...
        self.assertEqual(self.report(SESSION_A)["by_room"], {room: "acme"})
        # ...and speaks there under that name, with no --as, when nobody
        # else holds it.
        self.ok_as(SESSION_A, "say", room, "from the session")
        self.assertEqual([m["from"] for m in self.transcript(room, agent="bob")
                          if m["text"] == "from the session"], ["acme"])
        # Its first write of its own record copies what it read.
        self.ok_as(SESSION_A, "join", other, "--as", "acme")
        self.session = SESSION_A
        self.assertEqual(sorted(self.joined_file() or {}), sorted([room, other]))


