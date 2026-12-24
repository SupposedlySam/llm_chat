"""Exit codes 0-6: what a caller deciding whether to retry is promised."""
import time

from .harness import Case, closed_port, proves


class DocumentedTest(Case):
    @proves("EXIT-000")
    def test_help_lists_every_exit_code(self):
        result = self.ok("--help", agent=None)
        text = result.out
        self.assertIn("exit codes", text)
        for code, word in ((0, "it worked"), (1, "REFUSED"), (2, "usage"),
                           (3, "THROTTLED"), (4, "INDETERMINATE"),
                           (5, "UNREACHABLE"), (6, "NEEDS CONFIRMATION")):
            self.assertRegex(text, r"\n\s*%d\s+%s" % (code, word))

    @proves("LEGACY-005")
    def test_help_says_3_4_and_5_were_once_1(self):
        # loosely: the three codes, then a sentence saying they used to be 1
        text = " ".join(self.ok("--help", agent=None).out.split())
        self.assertRegex(
            text, r"3, 4 and 5\b[^.]*\b(used to be|were once|were|was)\b[^.]*\b1\b")

    @proves("EXIT-000")
    def test_version_works_without_a_server(self):
        result = self.cli("version", "--json", agent=None,
                          server="http://localhost:%d" % closed_port())
        self.assertEqual(result.code, 0, result)
        self.assertIsInstance(result.json, dict, result)


class RefusedTest(Case):
    @proves("EXIT-001")
    def test_a_refusal_is_1_with_nothing_on_stdout(self):
        room = self.opened()
        for args, agent in ((("say", room, "hi"), "bob"),
                            (("read", room), "bob"),
                            (("say", self.room("nope"), "hi"), "acme"),
                            (("leave", room), "acme")):
            result = self.cli(*args, agent=agent)
            self.assertEqual(result.code, 1, result)
            self.assertEqual(result.out, "", result)
            self.assertNotEqual(result.err.strip(), "", result)


class UsageTest(Case):
    @proves("EXIT-002")
    def test_a_usage_error_is_2_with_nothing_on_stdout(self):
        for args in (("say",), ("no-such-command",), ("read",),
                     ("open", self.room(), "--max-messages", "many")):
            result = self.cli(*args, agent=None)
            self.assertEqual(result.code, 2, result)
            self.assertEqual(result.out, "", result)
        self.assert_no_write("channels")


class OwedTest(Case):
    needs_faults = True

    @proves("EXIT-002", "OWED-001")
    def test_owed_could_not_look_is_2_with_a_payload(self):
        self.opened()
        clean = self.ok("owed", "--json")
        self.assertEqual(clean.json, {"owed": [], "unreachable": []})
        self.server.fail("messages", "list", times=1)
        result = self.cli("owed", "--json")
        self.assertEqual(result.code, 2, result)
        self.assertIsInstance(result.json, dict, result)
        (missed,) = result.json["unreachable"]
        self.assertEqual(missed["room"], self.room())


class ThrottledTest(Case):
    needs_faults = True

    @proves("EXIT-003")
    def test_a_throttled_write_is_3_and_not_applied(self):
        room = self.opened()
        self.server.throttle("messages", "create", times=3)
        result = self.cli("say", room, "hello")
        self.assertEqual(result.code, 3, result)
        self.assertIn("not applied", result.err)
        self.assertEqual(result.out, "")
        self.assertEqual(self.server.rows("messages"), [])
        # Retrying the same command after the pause works.
        self.ok("say", room, "hello")
        self.assertEqual([m["text"] for m in self.transcript(room)], ["hello"])

    @proves("EXIT-003")
    def test_a_throttled_read_is_3(self):
        room = self.opened()
        self.server.throttle("messages", "list", times=3)
        result = self.cli("read", room, "--json")
        self.assertEqual(result.code, 3, result)
        self.assertEqual(result.out, "")

    @proves("EXIT-003")
    def test_a_throttled_open_creates_nothing(self):
        self.server.throttle("channels", "create", times=3)
        result = self.cli("open", self.room())
        self.assertEqual(result.code, 3, result)
        self.assertEqual(self.server.rows("channels"), [])


class IndeterminateTest(Case):
    needs_faults = True

    @proves("EXIT-004")
    def test_open_that_created_the_room_but_not_the_membership_is_4(self):
        room = self.room()
        self.server.fail("memberships", "create", times=1)
        result = self.cli("open", room, "--topic", "t")
        self.assertEqual(result.code, 4, result)
        self.assertIn("WAS CREATED", result.err)
        self.assertIn("join", result.err)
        # The room exists, with nobody in it: the partial success it names.
        self.assertIsNotNone(self.server.channel(room))
        self.assertEqual(self.server.rows("memberships", channel=room), [])
        # The advised recovery works.
        self.joined(room, "acme")
        self.assertEqual(self.room_info(room)["topic"], "t")


class UnreachableTest(Case):
    @proves("EXIT-005")
    def test_nothing_listening_is_5_for_every_room_command(self):
        url = "http://localhost:%d" % closed_port()
        for args in (("open", "acme"), ("join", "acme"), ("say", "acme", "hi"),
                     ("read", "acme"), ("leave", "acme"), ("channels",)):
            result = self.cli(*args, server=url)
            self.assertEqual(result.code, 5, result)
            self.assertEqual(result.out, "", result)
            self.assertIn("no llm_chat server at %s" % url, result.err)


class WireTest(Case):
    needs_faults = True

    @proves("WIRE-001")
    def test_every_column_the_executable_names_is_in_the_schema(self):
        room = self.opened("--topic", "t", "--briefing", "b")
        self.joined(room, "bob")
        self.ok("say", room, "hi", "--to", "bob", "--thread", "1.2")
        self.ok("read", room, agent="bob")
        self.ok("leave", room, "--ask", agent="bob")
        self.ok("leave", room, agent="bob")
        self.ok("close", room, "--reason", "done")
        self.ok("reopen", room, agent=None)
        self.ok("channels", "--json", agent=None)
        self.assertEqual(self.server.unknown, [])
        self.assertTrue(self.server.wrote("messages", "create"))

    @proves("WIRE-001b")
    def test_times_on_the_wire_are_whole_milliseconds(self):
        before = int(time.time() * 1000) - 1000
        room = self.opened()
        self.ok("say", room, "hi")
        for table in ("channels", "memberships", "messages"):
            for _, _, _, request in self.server.wrote(table, "create"):
                sent = (request.get("object") or {}).get("created_at")
                self.assertIs(type(sent), int, (table, request))
                self.assertGreaterEqual(sent, before, (table, request))
                self.assertLess(sent, before + 60 * 1000, (table, request))
