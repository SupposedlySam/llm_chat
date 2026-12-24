"""A failed post whose text cannot be saved claims nothing (WAKE-006e).

As in test_wake_backoff, the listener's post fails because the inbox went
away between its look and its post. Here the documented save place,
wake.undelivered, is a directory, so the text cannot be saved there either.
Nothing holds the text, so the message must stay unclaimed at the server:
once the listener has gone (a ring finds the session gone), the session's
next tool call delivers it.
"""
import os

from .harness import proves
from .host import HostCase
from .test_wake_backoff import fail_the_next_post


class UnsavedStaysUnclaimedTest(HostCase):
    rows_judged = ("WAKE-006e",)

    @proves("WAKE-006e")
    def test_a_text_that_could_not_be_saved_is_not_claimed(self):
        room = self.opened()
        bob = self.host("bob", room)
        pid = bob.armed()
        os.makedirs(os.path.join(bob.state_dir(), "wake.undelivered"))
        fail_the_next_post(self, bob, room, "first, nowhere to keep")
        self.say(room, "a ring after it", "--to", "bob")
        self.assertTrue(bob.gone(pid), "the listener outlived its session")
        self.assertEqual(bob.inbox.posts, [])
        self.assertEqual(bob.ok("pending", room).json.get("pending"), 2,
                         "a text nobody holds was claimed")
        context = bob.tool_call()
        self.assertIn("first, nowhere to keep", context)
        self.assertIn("a ring after it", context)
