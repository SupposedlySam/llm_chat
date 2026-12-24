"""SLACK-007: one Slack bridge per checkout (README "Reaching a human").

Judged on exit codes, the bridges' logs and the fake Slack's posts, never on
the lock file itself (this implementation uses `.llm_chat/slack.lock`). The
lock that cannot be taken is a directory where the lock goes.
"""
import os

from .bridges import BridgeCase
from .harness import proves


class LockTest(BridgeCase):
    def running(self, fake):
        room = self.human_room(fake)
        self.ok("say", room, "one")
        leash = self.start_slack()
        self.wait_posts(fake, 1)
        return room, leash

    @proves("SLACK-007")
    def test_a_second_bridge_refuses_naming_the_first(self):
        fake = self.slack()
        room, first = self.running(fake)
        second = self.start_slack()
        self.assertEqual(second.wait_exit(), 1, second.log())
        log = second.log()
        self.assertIn("ANOTHER BRIDGE IS ALREADY RUNNING for #%s" % room, log)
        self.assertIn("pid %d" % first.pgid, log)
        self.assertIsNone(first.exit_code(), first.log())
        # The first still relays, and nothing was posted twice.
        self.ok("say", room, "two")
        posts = self.wait_posts(fake, 2)
        self.assertEqual(len([p for p in posts if "one" in p["text"]]), 1,
                         fake.texts())

    @proves("SLACK-007")
    def test_check_works_beside_a_running_bridge(self):
        fake = self.slack()
        self.running(fake)
        result = self.a.run("llm-chat-slack", "--check", agent="bob")
        self.assertEqual(result.code, 0, result)
        self.assertNotIn("ANOTHER BRIDGE", result.both)

    @proves("SLACK-007")
    def test_a_bridge_after_a_crashed_one_takes_over(self):
        fake = self.slack()
        room, first = self.running(fake)
        first.kill()
        self.ok("say", room, "two")
        second = self.start_slack()
        second.wait_log("the last bridge (pid %d) is gone" % first.pgid)
        self.wait(lambda: any("two" in t for t in fake.texts()),
                  "the next message relayed by the new bridge")
        self.assertIsNone(second.exit_code(), second.log())

    @proves("SLACK-007")
    def test_a_lock_that_cannot_be_taken_does_not_stop_the_bridge(self):
        # A directory where the lock goes: it cannot be opened, and the rest
        # of `.llm_chat/` stays writable. (The README's own case, a directory
        # that cannot be written, ends the bridge at its first post:
        # SLACK-007b, in test_questionable.)
        fake = self.slack()
        room = self.human_room(fake)
        os.makedirs(os.path.join(self.a.state, "slack.lock"))
        self.ok("say", room, "one")
        leash = self.start_slack()
        self.wait_posts(fake, 1)
        self.ok("say", room, "two")
        self.wait_posts(fake, 2)
        self.assertIsNone(leash.exit_code(), leash.log())
        self.assertIn("would not be noticed", leash.log())
        self.assertNotIn("ANOTHER BRIDGE", leash.log())
