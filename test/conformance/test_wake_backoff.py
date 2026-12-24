"""After a post the inbox did not take, the next post waits (WAKE-006e).

The listener looks at the message, the session's inbox goes away, and the
listener's post fails. The text is saved to wake.undelivered, so the message
is claimed. A new inbox then answers at the same path, so the session is
still there, and the next message is posted only after the documented 5 s
backoff, counted from when the save was seen, which is after the failure.
"""
import os
import time

from .harness import proves
from .host import DEADLINE, FakeInbox, HostCase, wait_until

BACKOFF = 5.0
SLACK = 1.0       # the save is seen after the failure, never before it


def looked_at(server, text):
    """A hold on the listener's look at `text`: a list filtered by room and
    seq. `say` lists the table unfiltered after storing, and is not held."""
    def look(request):
        return bool(request.get("where")) and any(
            r.get("text") == text for r in server.rows("messages"))
    return server.hold("messages", "list", match=look)


def fail_the_next_post(case, bob, room, text):
    """Say `text` to bob and make the listener's post of it fail: its inbox
    closes between the listener's look and its post."""
    hold = looked_at(case.server, text)
    case.say(room, text, "--to", "bob")
    case.assertTrue(hold.wait(), "the listener never looked")
    bob.inbox.close()
    hold.release()


def reopen(case, bob):
    """The session's inbox answers again, at the path the listener knows."""
    old = bob.inbox.path
    fresh = FakeInbox(bob.token, "read", bob.transcript)
    os.rename(fresh.path, old)
    fresh.path = old
    case.addCleanup(fresh.remove)
    bob.inbox = fresh


class PostBackoffTest(HostCase):
    rows_judged = ("WAKE-006e",)

    @proves("WAKE-006e")
    def test_after_a_failed_post_the_next_post_waits(self):
        room = self.opened()
        bob = self.host("bob", room)
        pid = bob.armed()
        fail_the_next_post(self, bob, room, "first, not taken")
        saved = wait_until(lambda: bob.record("wake.undelivered"))
        failed_by = time.monotonic()
        reopen(self, bob)
        self.assertIn("first, not taken", saved or "", bob.record("wake.exit"))
        # Saved, so claimed (a moment after the save): the server no longer
        # holds it for bob.
        self.assertTrue(wait_until(
            lambda: bob.ok("pending", room).json.get("pending") == 0),
            "a saved text was left unclaimed")
        self.assertTrue(bob.running(pid), "the listener stopped listening")

        self.say(room, "second, after the wait", "--to", "bob")
        posts = bob.inbox.wait_posts(1, DEADLINE + BACKOFF)
        self.assertEqual(len(posts), 1, bob.record("wake.exit"))
        text = bob.inbox.texts()[0]
        self.assertIn("second, after the wait", text)
        self.assertNotIn("first, not taken", text, "a saved text was posted")
        self.assertGreaterEqual(posts[0]["at"] - failed_by, BACKOFF - SLACK,
                                "the next post did not wait out the backoff")
