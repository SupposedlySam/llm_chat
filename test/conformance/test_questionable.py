"""Where the docs and the executable disagree.

Each case here asserts what the DOCUMENTATION promises, and is marked
`expectedFailure` because the executable does otherwise today. They are
findings, not fixes: the product is unchanged. When one starts passing, the run
goes red (an unexpected success), which is the cue to settle the row in
docs/behaviors.md one way or the other: fix the doc or keep the fix.
"""
import signal
import sys
import unittest

from .harness import Case, proves
from .host import HostCase, cursor_update, wait_until


class DocumentedWordingTest(Case):
    @unittest.expectedFailure
    @proves("EXIT-004b")
    def test_a_second_open_discards_the_briefing_as_the_exit_4_advice_says(self):
        # --help (exit 4) and the Indeterminate message: "a second `open`
        # succeeds while silently discarding the topic and briefing you passed".
        room = self.opened()
        result = self.ok("open", room, "--topic", "t2", "--briefing", "b2")
        self.assertNotIn("NOT applied", result.out)          # "silently"
        self.assertIsNone(self.room_info(room)["briefing"])  # "discarding"

    @unittest.expectedFailure
    @proves("CAP-003")
    def test_a_room_closes_itself_after_its_last_allowed_message(self):
        # README and llms.txt: "every room closes itself after 600 messages".
        room = self.opened("--max-messages", "2")
        self.ok("say", room, "one")
        self.ok("say", room, "two")
        self.assertTrue(self.room_info(room)["closed"])

    @unittest.expectedFailure
    @proves("REOPEN-002")
    def test_a_capped_room_reopens_without_a_new_cap_and_closes_on_the_next(self):
        # llms.txt section 3: a capped room "needs `reopen <room>
        # --max-messages <n>`, or it closes again on the next message".
        room = self.opened("--max-messages", "1")
        self.ok("say", room, "one")
        self.cli("say", room, "two")
        self.ok("reopen", room, agent=None)

    @proves("EXIT-003b")
    def test_a_throttled_read_gives_two_remedies(self):
        # Not an expectedFailure: what the executable does is pinned as it is,
        # and the row is questionable because the docs give a read refusal two
        # remedies (wait and retry, per the exit-3 table; or restart the
        # server, per Rate limits). This case fails if either half changes.
        if not self.server:
            self.skipTest("injects a fault")
        room = self.opened()
        self.server.throttle("messages", "list", times=3)
        result = self.cli("read", room)
        self.assertEqual(result.code, 3, result)
        self.assertIn("restart-server", result.err)
        self.assertIn("asking you to wait", result.err)


# ── delivery gaps ───────────────────────────────────────────────────────────
#
# Each of these PINS what the executable does today where it breaks README's
# "exactly once whichever path reaches it first" or "If a wake cannot be
# delivered, nothing is lost". They are not expectedFailure: each also asserts
# the precondition that makes the gap reachable (the overlap, the kill, the
# dropped bytes), so a pass cannot come from the race simply not happening.
# A fix turns the case red, which is the cue to settle the row.
# docs/delivery-model.md walks each through the state model.

class DeliveryGapTest(HostCase):
    rows_judged = ("DELIV-003b", "DELIV-003c", "DELIV-003d", "WAKE-004c")

    @proves("DELIV-003c")
    def test_a_listener_killed_between_its_read_and_its_post_loses_the_message(self):
        # LOSS. The listener's `read` commits the cursor; the listener dies
        # before posting. Nothing later delivers the message.
        room = self.opened()
        bob = self.host("bob", room)
        pid = bob.armed()
        hold = self.server.hold("memberships", "update", match=cursor_update,
                                after_apply=True)
        self.say(room, "lost one", "--to", "bob")
        self.assertTrue(hold.wait(), "the listener never read the message")
        # Condition: the pid is one this sandbox started, checked before the
        # signal is sent.
        self.assertTrue(bob.ours(pid), "wake.pid names a process not ours")
        self.assertTrue(bob.signal_if_ours(pid, signal.SIGKILL))
        self.assertTrue(bob.gone(pid))
        hold.release()
        self.assertEqual(bob.inbox.wait_posts(1, deadline=0.5), [])
        # Every later path: a tool call, pending, read, the next wake.
        self.assertNotIn("lost one", bob.tool_call())
        self.assertEqual(bob.ok("pending", room).json.get("pending"), 0)
        self.assertEqual(bob.ok("read", room, "--json").json, [])
        bob.armed()
        self.say(room, "marker", "--to", "bob")
        text = self.wake_of(bob)
        self.assertIn("marker", text)
        self.assertNotIn("lost one", text)               # the loss, pinned

    @proves("DELIV-003d")
    def test_a_tool_call_shows_fifteen_and_consumes_the_rest(self):
        # LOSS. Sixteen messages to bob: one delivery renders fifteen and the
        # cursor moves past all sixteen.
        room = self.opened()
        bob = self.host("bob", room)
        for n in range(1, 17):
            self.say(room, "m%02d" % n, "--to", "bob")
        context = bob.tool_call()
        shown = [n for n in range(1, 17) if ("m%02d" % n) in context]
        self.assertEqual(shown, list(range(1, 16)), context)  # the loss
        self.assertEqual(bob.tool_call(), "")
        self.assertEqual(bob.ok("read", room, "--json").json, [])

    @proves("WAKE-004c")
    def test_an_inbox_that_accepts_and_closes_unread(self):
        # The inbox takes the connection and the bytes are in its buffer, then
        # it closes without reading. On macOS the client sees a clean EOF and
        # records the wake as posted: LOSS, with nothing in wake.undelivered.
        # On Linux the close resets the connection, so the post fails and the
        # wake is saved; that half is reasoned, not measured.
        room = self.opened()
        bob = self.host("bob", room, inbox_mode="peek")
        bob.armed()
        self.say(room, "into the void", "--to", "bob")
        dropped = bob.inbox.wait_dropped()
        self.assertEqual(len(dropped), 1, "the inbox never saw the post")
        self.assertIn(b"into the void", dropped[0])
        finished = wait_until(lambda: "posted" in (bob.record("wake.exit") or "")
                              or "COULD NOT POST" in (bob.record("wake.exit") or ""))
        self.assertTrue(finished, bob.record("wake.exit"))
        self.assertEqual(bob.ok("pending", room).json.get("pending"), 0)
        if sys.platform == "darwin":
            self.assertIn("posted the wake", bob.record("wake.exit"))
            self.assertIsNone(bob.record("wake.undelivered"))   # the loss
        else:
            self.assertIn("into the void", bob.record("wake.undelivered") or "")

    @proves("DELIV-003b")
    def test_two_paths_that_overlap_both_deliver(self):
        # DUPLICATE. The listener's read holds the read lock while its cursor
        # update is slow; a tool call waits 5 s for the lock, then reads
        # anyway (the lock fails open) with the old cursor.
        room = self.opened()
        # The commit must outlast the lock's 5 s and stay under the hook's own
        # 8 s timeout on `read`: 7 s, for this case only.
        bob = self.host("bob", room, env={"LLM_CHAT_HTTP_TIMEOUT": "7"})
        bob.armed()
        hold = self.server.hold(
            "memberships", "update", match=cursor_update,
            until=lambda method, table, op, request:
                table == "messages" and op == "list")
        self.say(room, "dup check", "--to", "bob")
        self.assertTrue(hold.wait(), "the listener never read the message")
        context = bob.tool_call()
        # The overlap really happened: the tool call's own read reached the
        # server while the listener's commit was still held.
        self.assertEqual(hold.released_by, "until")
        self.assertIn("dup check", context)                  # path one
        self.assertIn("dup check", self.wake_of(bob))        # path two

    @proves("DELIV-003e")
    def test_a_read_the_hook_kills_after_its_cursor_landed_loses_the_message(self):
        # LOSS. The delivery hook gives `read` 8 s. The cursor is committed
        # last, but the commit itself can land at the server and answer late
        # (the default request timeout is 10 s): the hook kills `read`, shows
        # nothing, and the cursor has already moved. The listener path runs
        # `read` the same way. Not fixed here: the leaf `timeouts` owns it.
        room = self.opened()
        bob = self.host("bob", room)
        hold = self.server.hold("memberships", "update", match=cursor_update,
                                after_apply=True, limit=12.0)
        self.say(room, "too slow", "--to", "bob")
        context = bob.tool_call()
        self.assertTrue(hold.reached.is_set(), "the read never committed")
        self.assertIsNone(hold.released_by, "the hold ended before the kill")
        hold.release()
        self.assertNotIn("too slow", context)                 # not shown...
        self.assertEqual(bob.ok("pending", room).json.get("pending"), 0)
        self.assertEqual(bob.ok("read", room, "--json").json, [])  # ...gone
