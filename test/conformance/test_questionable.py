"""Where the docs and the executable disagreed, and how each was settled.

`DocumentedWordingTest` holds rows that were settled by correcting the docs:
the executable was right and the words were wrong. Each case asserts what
llm_chat does, which the docs now say (docs/behaviors.md, "Settled by
correcting the docs").

The delivery section at the end holds gaps that were fixed in the product; its
cases assert the promise, all but one that still pins a gap.
"""
import json
import signal
import sys
import unittest

from .harness import Case, proves
from .host import HostCase, cursor_update, wait_until


class DocumentedWordingTest(Case):
    @proves("EXIT-004b")
    def test_a_second_open_keeps_what_the_room_has_and_says_so(self):
        # The docs once said a second `open` "silently discards" the topic and
        # briefing. It keeps the room's own and prints NOT applied.
        room = self.opened("--topic", "t1", "--briefing", "b1")
        result = self.ok("open", room, "--topic", "t2", "--briefing", "b2")
        self.assertIn("NOT applied", result.out)
        info = self.room_info(room)
        self.assertEqual(info["topic"], "t1")
        self.assertEqual(info["briefing"], "b1")

    @proves("EXIT-004b")
    def test_a_second_open_fills_a_briefing_the_room_lacks(self):
        room = self.opened()
        self.ok("open", room, "--briefing", "b2")
        self.assertEqual(self.room_info(room)["briefing"], "b2")

    @proves("CAP-003")
    def test_the_message_at_the_cap_is_sent_and_the_next_closes_the_room(self):
        # The docs once said a room "closes itself after 600 messages".
        room = self.opened("--max-messages", "2")
        self.ok("say", room, "one")
        self.ok("say", room, "two")
        self.assertFalse(self.room_info(room)["closed"])
        result = self.cli("say", room, "three")
        self.assertEqual(result.code, 1, result)
        self.assertTrue(self.room_info(room)["closed"])

    @proves("REOPEN-002")
    def test_a_plain_reopen_of_a_capped_room_is_refused_and_names_the_fix(self):
        room = self.opened("--max-messages", "1")
        self.ok("say", room, "one")
        self.cli("say", room, "two")
        result = self.cli("reopen", room, agent=None)
        self.assertEqual(result.code, 1, result)
        self.assertIn(f"reopen {room} --max-messages", result.err)
        self.assertTrue(self.room_info(room)["closed"])

    @proves("REOPEN-002")
    def test_reopen_raises_the_cap_of_an_open_room(self):
        room = self.opened("--max-messages", "3")
        self.ok("say", room, "one")
        refused = self.cli("reopen", room, "--max-messages", "1", agent=None)
        self.assertEqual(refused.code, 1, refused)
        self.ok("reopen", room, "--max-messages", "5", agent=None)
        info = self.room_info(room)
        self.assertEqual(info["max_messages"], 5)
        self.assertFalse(info["closed"])

    @proves("EXIT-003b")
    def test_a_throttled_read_names_restart_server(self):
        # One remedy per case: a read refused with 429 means an older server.
        if not self.server:
            self.skipTest("injects a fault")
        room = self.opened()
        self.server.throttle("messages", "list", times=3)
        result = self.cli("read", room)
        self.assertEqual(result.code, 3, result)
        self.assertIn("restart-server", result.err)
        self.assertIn("older than this copy", result.err)
        # Its one remedy only: waiting will not help a read.
        self.assertNotIn("Throttled", result.err)
        self.assertNotIn("wait", result.err)

    @proves("EXIT-003b")
    def test_a_throttled_write_asks_only_for_a_wait(self):
        if not self.server:
            self.skipTest("injects a fault")
        room = self.opened()
        self.server.throttle("messages", "create", times=3)
        result = self.cli("say", room, "hello")
        self.assertEqual(result.code, 3, result)
        self.assertIn("Throttled", result.err)
        self.assertIn("wait", result.err)
        self.assertNotIn("restart-server", result.err)

# ── delivery gaps, closed ───────────────────────────────────────────────────
#
# These used to PIN where the executable broke README's "exactly once
# whichever path reaches it first" and "If a wake cannot be delivered, nothing
# is lost". Both hooks now peek, hand the text over, and only then claim it,
# under one hand-over lock per session, so each case asserts the promise. Each
# still asserts the precondition that makes the old gap reachable (the kill
# inside the post, the overlap, the cursor that landed while its answer was
# held), so a pass cannot come from the race simply not happening.
#
# One gap remains and is pinned, not fixed: WAKE-004d, a turn that starts for
# another reason inside the grace window after a post the inbox dropped.
# docs/delivery-model.md walks each through the state model.

class DeliveryGapTest(HostCase):
    rows_judged = ("DELIV-001", "DELIV-003b", "DELIV-003c", "DELIV-003d",
                   "DELIV-003e", "WAKE-004c", "WAKE-004d")

    @proves("DELIV-003c")
    def test_a_listener_killed_inside_its_post_leaves_the_message_waiting(self):
        # The inbox holds the post open unread, so the listener is stuck inside
        # it: it has peeked and begun handing the message over, and nothing has
        # confirmed the hand-over. It dies there. Nothing was claimed, so the
        # next tool call delivers the message.
        room = self.opened()
        bob = self.host("bob", room, inbox_mode="stall")
        pid = bob.armed()
        self.say(room, "kept one", "--to", "bob")
        dropped = bob.inbox.wait_dropped()
        self.assertEqual(len(dropped), 1, "the listener never posted")
        self.assertIn(b"kept one", dropped[0])
        # Condition: the pid is one this sandbox started, checked before the
        # signal is sent, and the post had not returned when it was.
        self.assertTrue(bob.ours(pid), "wake.pid names a process not ours")
        self.assertTrue(bob.signal_if_ours(pid, signal.SIGKILL))
        self.assertTrue(bob.gone(pid))
        self.assertNotIn("posted the wake", bob.record("wake.exit") or "")
        bob.inbox.unstall()
        self.assertIn("kept one", bob.tool_call())
        self.assertEqual(bob.tool_call(), "")
        self.assertEqual(bob.ok("read", room, "--json").json, [])

    @proves("DELIV-003d")
    def test_a_tool_call_shows_fifteen_and_leaves_the_rest_for_the_next(self):
        # Sixteen messages to bob. One delivery renders fifteen, says one more
        # is waiting, and claims only the fifteen; the next delivers the
        # sixteenth.
        room = self.opened()
        bob = self.host("bob", room)
        for n in range(1, 17):
            self.say(room, "m%02d" % n, "--to", "bob")
        first = bob.tool_call()
        shown = [n for n in range(1, 17) if ("m%02d" % n) in first]
        self.assertEqual(shown, list(range(1, 16)), first)
        self.assertIn("1 more waiting", first)
        second = bob.tool_call()
        shown = [n for n in range(1, 17) if ("m%02d" % n) in second]
        self.assertEqual(shown, [16], second)
        self.assertEqual(bob.tool_call(), "")
        self.assertEqual(bob.ok("read", room, "--json").json, [])

    @proves("WAKE-004c")
    def test_an_inbox_that_accepts_and_closes_unread_leaves_the_wake_saved(self):
        # The inbox takes the connection and the bytes are in its buffer, then
        # it closes without reading. On Linux the close resets the connection,
        # the post fails, and the wake is saved at once (measured in CI,
        # 2026-12-23). On macOS the client sees a clean EOF and counts the wake
        # as posted; the text it kept in wake.posted before posting is moved to
        # wake.undelivered when no turn follows within the grace window, cut
        # here to one second, with no retries. The listener stays up.
        room = self.opened()
        bob = self.host("bob", room, inbox_mode="peek",
                        env={"LLM_CHAT_REWAKE_GRACE_SEC": "1",
                             "LLM_CHAT_WAKE_RETRY_GAPS": ""})
        pid = bob.armed()
        self.say(room, "into the void", "--to", "bob")
        dropped = bob.inbox.wait_dropped()
        self.assertEqual(len(dropped), 1, "the inbox never saw the post")
        self.assertIn(b"into the void", dropped[0])
        saved = wait_until(
            lambda: "into the void" in (bob.record("wake.undelivered") or ""))
        self.assertTrue(saved, (bob.record("wake.exit"),
                                bob.record("wake.missed")))
        self.assertIsNone(bob.record("wake.posted"))
        self.assertEqual(bob.ok("pending", room).json.get("pending"), 0)
        self.assertTrue(bob.running(pid), "the listener did not stay up")
        if sys.platform == "darwin":
            missed = json.loads(bob.record("wake.missed") or "{}")
            self.assertTrue(missed.get("gave_up"), missed)
            self.assertEqual(missed.get("listening"), pid)
            self.assertIn("wake.undelivered", bob.tool_call())

    @proves("WAKE-004d")
    def test_a_turn_inside_the_grace_window_settles_a_dropped_wake(self):
        # GAP, pinned. As above, but a turn starts for some other reason (a
        # person typing) inside the grace window. Its Stop hook cannot tell
        # that turn from the wake landing, so on macOS it deletes the kept text
        # and the message is lost. On Linux the post failed and the wake was
        # saved before any turn, so nothing is lost there.
        room = self.opened()
        bob = self.host("bob", room, inbox_mode="peek",
                        env={"LLM_CHAT_REWAKE_GRACE_SEC": "4",
                             "LLM_CHAT_WAKE_RETRY_GAPS": ""})
        pid = bob.armed()
        self.say(room, "typed over", "--to", "bob")
        dropped = bob.inbox.wait_dropped()
        self.assertEqual(len(dropped), 1, "the inbox never saw the post")
        # The post has returned and the message is claimed: counted as posted
        # (macOS) or saved (Linux), by the listener that is still up judging.
        finished = wait_until(
            lambda: bob.ok("pending", room).json.get("pending") == 0)
        self.assertTrue(finished, bob.record("wake.exit"))
        self.assertTrue(bob.running(pid), "the listener did not stay up")
        bob.stop()                       # the other turn ends, inside the grace
        self.assertIsNone(bob.record("wake.missed"),
                          "the turn did not end inside the grace window")
        self.assertTrue(bob.gone(pid), "the turn's listener did not replace it")
        self.assertIsNone(bob.record("wake.posted"))
        self.assertEqual(bob.ok("pending", room).json.get("pending"), 0)
        if sys.platform == "darwin":
            self.assertIsNone(bob.record("wake.undelivered"))   # the loss
        else:
            self.assertIn("typed over", bob.record("wake.undelivered") or "")

    @proves("DELIV-003b")
    def test_a_tool_call_during_a_hand_over_leaves_it_to_the_listener(self):
        # The listener has posted and its claim is held at the server, so it
        # is still handing the message over. A tool call now finds the
        # session's hand-over lock taken and delivers nothing; once the claim
        # lands, no later path delivers the message again.
        room = self.opened()
        bob = self.host("bob", room)
        bob.armed()
        hold = self.server.hold("memberships", "update", match=cursor_update,
                                limit=6.0)
        self.say(room, "dup check", "--to", "bob")
        self.assertTrue(hold.wait(), "the listener never claimed the message")
        self.assertIn("dup check", self.wake_of(bob))        # path one
        context = bob.tool_call()
        # The overlap really happened: the claim was held throughout.
        self.assertTrue(hold.holding(), "the claim landed before the tool call")
        hold.release()
        self.assertNotIn("dup check", context)               # not path two
        self.assertTrue(wait_until(
            lambda: bob.ok("pending", room).json.get("pending") == 0),
            "the listener's claim never landed")
        self.assertNotIn("dup check", bob.tool_call())

    @proves("DELIV-001")
    def test_the_tool_call_after_a_wake_delivers_while_its_listener_judges(self):
        # The listener stays up after it posts, judging whether a turn
        # followed. It must not keep the hand-over lock, nor post what arrives
        # meanwhile: the next tool call takes the lock and delivers what came
        # after the wake, and not the wake's own message.
        room = self.opened()
        bob = self.host("bob", room)
        pid = bob.armed()
        self.say(room, "first", "--to", "bob")
        self.assertIn("first", self.wake_of(bob))
        self.assertTrue(wait_until(
            lambda: bob.ok("pending", room).json.get("pending") == 0),
            "the listener never claimed what it posted")
        self.say(room, "second", "--to", "bob")
        self.assertTrue(bob.running(pid),
                        "the listener ended before the tool call")
        context = bob.tool_call()
        self.assertIn("second", context)
        self.assertNotIn("first", context)
        self.assertEqual(len(bob.inbox.posts), 1,
                         "a message rung while judging was posted")

    @proves("DELIV-003e")
    def test_a_claim_the_hook_kills_after_its_cursor_landed_shows_it_once(self):
        # The delivery hook gives its claim at most 8 s. The claim can land at
        # the server and answer late (the default request timeout is 10 s):
        # the hook kills it. The message was already shown, because the claim
        # comes after the hand-over, and the next tool call does not show it
        # again. The budgets themselves belong to the leaf `timeouts`.
        room = self.opened()
        bob = self.host("bob", room)
        hold = self.server.hold("memberships", "update", match=cursor_update,
                                after_apply=True, limit=12.0)
        self.say(room, "too slow", "--to", "bob")
        context = bob.tool_call()
        self.assertTrue(hold.reached.is_set(), "the claim never reached the server")
        self.assertIsNone(hold.released_by, "the hold ended before the kill")
        hold.release()
        self.assertIn("too slow", context)                    # shown once...
        self.assertNotIn("too slow", bob.tool_call())         # ...and only once
        self.assertEqual(bob.ok("pending", room).json.get("pending"), 0)
        self.assertEqual(bob.ok("read", room, "--json").json, [])
