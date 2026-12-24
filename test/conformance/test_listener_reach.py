"""A listener answering the room's doorbell counts, whatever the host lists."""
from .harness import proves
from .host import HostCase
from .test_live_sessions import room_lines


class ListenerIsHereTest(HostCase):
    rows_judged = ("CHAN-003", "SAY-011")

    @proves("CHAN-003", "SAY-011")
    def test_a_member_whose_listener_answers_is_here_and_woken(self):
        room = self.opened()
        bob = self.host("bob", room)
        bob.armed()
        # The host lists nobody: only the doorbell says bob is there.
        self.live_sessions([])
        live = self.cli("channels", "--live", agent=None)
        self.assertEqual(live.code, 0, live)
        self.assertIn("here: bob", room_lines(live.out, room))
        self.assertEqual(bob.inbox.posts, [], "checking rang the doorbell")
        said = self.say(room, "the build is green", "--to", "bob")
        self.assert_rang(said, "bob")
        self.assertNotIn("LEFT FOR bob", said.out)
        self.assertIn("the build is green", self.wake_of(bob))
