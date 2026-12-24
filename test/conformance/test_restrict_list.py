"""The restriction list: kept, replaced, lifted, and held machine-wide."""
import os

from .harness import Case, FakeZonai, proves

REFUSED = "is restricted to"


class RestrictionListTest(Case):
    def restrict(self, *args, project="acme"):
        return self.ok("restrict", "--project", self.project(project), *args,
                       agent="bob")

    def may_say(self, room):
        return self.cli("say", room, "hello").code == 0

    @proves("RESTR-002")
    def test_without_rooms_the_rooms_it_is_in_now_are_kept(self):
        first = self.opened(room=self.room("first"))
        second = self.opened(room=self.room("second"))
        later = self.opened(room=self.room("later"), agent="bob")
        self.restrict()
        self.assertTrue(self.may_say(first))
        self.assertTrue(self.may_say(second))
        self.assertFalse(self.may_say(later))

    @proves("RESTR-002")
    def test_running_it_again_replaces_the_list_and_lift_removes_it(self):
        first = self.opened(room=self.room("first"))
        second = self.opened(room=self.room("second"))
        self.restrict("--rooms", first)
        self.restrict("--rooms", second)
        self.assertFalse(self.may_say(first))
        self.assertTrue(self.may_say(second))
        self.restrict("--lift")
        self.assertTrue(self.may_say(first))

    @proves("RESTR-002")
    def test_lift_succeeds_for_a_path_that_does_not_exist(self):
        gone = os.path.join(self.sandbox, "projects", "gone")
        result = self.cli("restrict", "--project", gone, "--lift",
                          agent="bob")
        self.assertEqual(result.code, 0, result)

    @proves("RESTR-002")
    def test_a_restricted_project_cannot_run_restrict(self):
        room = self.opened()
        self.restrict("--rooms", room)
        for args in (("--project", self.project("acme"), "--lift"),
                     ("--project", self.project("acme"), "--rooms", "x"),
                     ("--project", self.project("bob"), "--rooms", room)):
            result = self.cli("restrict", *args, agent="acme")
            self.assertEqual(result.code, 1, result)
        self.assertFalse(self.cli("say", self.room("x"), "hi").code == 0)

    @proves("RESTR-002")
    def test_the_restriction_is_machine_wide_beside_the_stores(self):
        room = self.opened()
        self.restrict("--rooms", room)
        store = os.path.join(self.sandbox, "store")
        self.assertIn("restrictions.json", os.listdir(store))
        # Another server on this machine: the same limit holds.
        elsewhere = FakeZonai().start()
        self.addCleanup(elsewhere.stop)
        self.assertEqual(self.cli("open", room, server=elsewhere.url).code, 0)
        refused = self.cli("open", self.room("other"), server=elsewhere.url)
        self.assertEqual(refused.code, 1, refused)
        self.assertIn(REFUSED, refused.both)
