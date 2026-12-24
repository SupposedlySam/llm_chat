"""SLACK-006: the bridge keeps its own place in the room (README "Reaching a
human"), so a read as its identity does not take messages from Slack.

Judged on the fake Slack's posts, the bridge's log and what `say` and `doctor`
print. The one file named is the one the README tells a person to delete to
skip a backlog on purpose; this implementation uses `.llm_chat/slack-claimed.json`.
The room deleted and opened again is judged in test_slack_lost.
"""
import os

from .bridges import BridgeCase
from .harness import proves


class PositionTest(BridgeCase):
    def settled(self, fake, room, posts):
        """Wait for `posts` posts and for the identity to have nothing
        waiting: Slack took them and the bridge claimed them."""
        self.wait_posts(fake, posts)
        self.wait(lambda: not self.a.cli("read", room, "--peek", "--json",
                                         agent="bob").json,
                  "every message claimed for the identity")

    def stopped_after_one(self, fake):
        """A bridged room whose bridge posted #1, saved its place, stopped."""
        room = self.human_room(fake)
        self.ok("say", room, "one")
        leash = self.start_slack()
        self.settled(fake, room, 1)
        leash.release()
        return room

    @proves("SLACK-006")
    def test_something_else_read_as_the_identity_is_posted_anyway(self):
        fake = self.slack()
        room = self.stopped_after_one(fake)
        self.ok("say", room, "two")
        self.ok("say", room, "three")
        taken = self.ok("read", room, agent="bob").both
        self.assertIn("two", taken)
        leash = self.start_slack()
        posts = self.wait_posts(fake, 3)
        self.assertEqual([p["text"].split(": ", 1)[-1] for p in posts],
                         ["one", "two", "three"], fake.texts())
        leash.wait_log("SOMETHING ELSE READ #2..#3 AS 'bob'")
        said = self.ok("say", room, "who read it?").both.lower()
        line = [l for l in self.ok("doctor").both.lower().splitlines()
                if l.strip().startswith("#" + room)]
        for report in (said, line[0] if line else ""):
            self.assertIn("something else read as 'bob'", report)
        # Logged once, not on every poll.
        self.wait_posts(fake, 4)
        self.assertEqual(leash.log().count("SOMETHING ELSE READ"), 1,
                         leash.log())

    @proves("SLACK-006")
    def test_a_backlog_is_skipped_on_purpose_as_the_readme_says(self):
        # Stop the bridge, delete the saved place, read as the identity,
        # start it again: it starts from where that read left the server.
        fake = self.slack()
        room = self.stopped_after_one(fake)
        self.ok("say", room, "stale two")
        self.ok("say", room, "stale three")
        os.remove(os.path.join(self.a.state, "slack-claimed.json"))
        self.ok("read", room, agent="bob")
        leash = self.start_slack()
        self.ok("say", room, "fresh four")
        self.wait(lambda: any("fresh four" in t for t in fake.texts()),
                  "the message said after the skip in Slack")
        self.assertEqual([t for t in fake.texts() if "stale" in t], [],
                         fake.texts())
        self.assertNotIn("SOMETHING ELSE READ", leash.log())

    @proves("SLACK-006")
    def test_a_place_that_cannot_be_saved_is_kept_in_memory(self):
        # The saved place is a directory: it can be neither read nor written.
        # The bridge still posts each message once, in order.
        fake = self.slack()
        room = self.human_room(fake)
        os.makedirs(os.path.join(self.a.state, "slack-claimed.json"))
        self.ok("say", room, "one")
        self.start_slack()
        self.settled(fake, room, 1)
        self.ok("say", room, "two")
        self.settled(fake, room, 2)
        self.ok("say", room, "three")
        self.settled(fake, room, 3)
        self.assertEqual([t.split(": ", 1)[-1] for t in fake.texts()],
                         ["one", "two", "three"], fake.texts())
