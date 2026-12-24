"""Where the docs and the executable disagreed, and how each was settled.

`DocumentedWordingTest` holds rows that were settled by correcting the docs:
the executable was right and the words were wrong. Each case asserts what
llm_chat does, which the docs now say (docs/behaviors.md, "Settled by
correcting the docs").

The delivery section at the end holds gaps that were fixed in the product; its
cases assert the promise, all but one that still pins a gap.
"""
import json
import os
import signal
import stat
import sys
import time
import unittest

from .harness import Case, proves
from .bridges import HUB_ROOM, BridgeCase, HubCase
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
# WAKE-004d and WAKE-004e were the last to close: a turn that was not the
# wake's own used to settle it. The session's transcript settles it now.
# docs/delivery-model.md walks each through the state model.

class DeliveryGapTest(HostCase):
    rows_judged = ("DELIV-001", "DELIV-003b", "DELIV-003c", "DELIV-003d",
                   "DELIV-003e", "WAKE-004c", "WAKE-004d", "WAKE-004e")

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
        # Nor from the copy it kept, once that is old enough to be taken for a
        # post that never arrived: it was never claimed.
        kept = json.loads(bob.record("wake.posted"))
        self.assertIn("kept one", kept["text"])
        wait_until(lambda: time.time() > kept["at"] + 5.5)
        self.assertEqual(bob.tool_call(), "")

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
        self.claimed(bob, room)      # on Linux, a moment after the save
        self.assertTrue(bob.running(pid), "the listener did not stay up")
        if sys.platform == "darwin":
            missed = json.loads(bob.record("wake.missed") or "{}")
            self.assertTrue(missed.get("gave_up"), missed)
            self.assertEqual(missed.get("listening"), pid)
            self.assertIn("wake.undelivered", bob.tool_call())

    def claimed(self, bob, room):
        """The post has returned and its message is claimed at the server."""
        self.assertTrue(wait_until(
            lambda: bob.ok("pending", room).json.get("pending") == 0),
            bob.record("wake.exit"))

    @proves("WAKE-004c")
    def test_with_no_transcript_a_tool_call_does_not_delete_the_text(self):
        # Nothing can say whether the wake arrived. The tool call is taken for
        # its turn, and the text is saved all the same.
        room = self.opened()
        bob = self.host("bob", room, inbox_mode="hold", transcript=False)
        pid = bob.armed()
        self.say(room, "who can say", "--to", "bob")
        self.wake_of(bob)
        self.claimed(bob, room)
        bob.tool_call()
        self.say(room, "a ring", "--to", "bob")     # the listener looks again
        self.assertTrue(bob.gone(pid), "the listener outlived the landing")
        self.assertIn("who can say", bob.record("wake.undelivered") or "")

    @proves("WAKE-004d")
    def test_a_turn_that_was_not_the_wakes_own_does_not_settle_it(self):
        # The inbox drops the post unread, and a turn that started for some
        # other reason (a person typing) ends inside the grace window. The
        # transcript shows no wake, so its Stop hook leaves the text owed and
        # the next tool call hands it over. On Linux the close resets the
        # connection, the post fails, and the text is saved before any turn.
        room = self.opened()
        bob = self.host("bob", room, inbox_mode="peek",
                        env={"LLM_CHAT_REWAKE_GRACE_SEC": "30",
                             "LLM_CHAT_WAKE_RETRY_GAPS": ""})
        pid = bob.armed()
        self.say(room, "typed over", "--to", "bob")
        dropped = bob.inbox.wait_dropped()
        self.assertEqual(len(dropped), 1, "the inbox never saw the post")
        self.claimed(bob, room)
        self.assertTrue(bob.running(pid), "the listener did not stay up")
        bob.stop()                       # the other turn ends, inside the grace
        self.assertIsNone(bob.record("wake.missed"),
                          "the turn did not end inside the grace window")
        self.assertTrue(bob.gone(pid), "the turn's listener did not replace it")
        if sys.platform != "darwin":
            self.assertIn("typed over", bob.record("wake.undelivered") or "")
            return
        self.assertIsNone(bob.record("wake.landed"))
        context = wait_until(bob.tool_call, 20.0)
        self.assertIn("typed over", context or "")
        self.assertEqual(bob.tool_call(), "")
        self.assertIsNone(bob.record("wake.posted"))

    @proves("WAKE-004e")
    def test_a_held_post_in_a_BUSY_session_reaches_the_next_tool_call(self):
        # The session is working when the message comes. Its host holds the
        # post for an approval nobody gives, and the work goes on: tool calls
        # that have nothing to do with the wake. They used to be read as the
        # wake's own turn, and the only copy of the message was deleted.
        room = self.opened()
        bob = self.host("bob", room, inbox_mode="hold")
        pid = bob.armed()
        self.say(room, "while you work", "--to", "bob")
        self.wake_of(bob)
        self.claimed(bob, room)
        # Just posted: the transcript may not have caught up. Not an answer.
        self.assertNotIn("while you work", bob.tool_call())
        self.assertIsNone(bob.record("wake.landed"))
        context = wait_until(bob.tool_call, 20.0)
        self.assertIn("while you work", context or "")
        self.assertEqual(bob.tool_call(), "", "delivered twice")
        self.assertTrue(bob.running(pid), "the listener did not stay up")
        self.assertEqual(len(bob.inbox.posts), 1, bob.inbox.texts())
        self.assertIsNone(bob.record("wake.undelivered"))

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


# ── the bridges ─────────────────────────────────────────────────────────────

class BridgeGapTest(BridgeCase):
    """Gaps between the bridges' docs and what they do. Each case pins what
    happens, by the order of recorded events, so it fails the day it is fixed
    and the row is then settled (docs/behaviors.md, "Bridge gaps")."""

    @proves("SLACK-005b")
    def test_a_reopened_rooms_first_message_is_taken_for_the_old_rooms_post(self):
        # README "Reaching a human": a Slack outage does not lose what an agent
        # said, and a room deleted and opened again is read anew. The look a
        # restarted bridge makes before posting takes the new room's #1 for
        # the old room's post stamped with the same room and seq, so it is
        # never posted. #2 has no such post and goes through.
        fake = self.slack()
        room = self.human_room(fake)
        self.ok("say", room, "old one")
        leash = self.start_slack()
        self.wait_posts(fake, 1)
        leash.release()
        self.ok("delete", room, "--yes")
        self.human_room(fake)
        self.ok("say", room, "new one")
        self.ok("say", room, "new two")
        second = self.start_slack()
        self.wait(lambda: any("new two" in t for t in fake.texts()),
                  "the new room's #2 in Slack")
        self.assertEqual([t for t in fake.texts() if "new one" in t], [],
                         "fixed: the new room's #1 reached Slack; settle "
                         "SLACK-005b")
        self.assertIn("ALREADY IN SLACK", second.log())

    @proves("SAY-013b")
    def test_a_checkout_with_no_bridge_config_reports_cannot_tell(self):
        # llms.txt §5 lists what `say` and `doctor` report for a room named
        # for a person, and its first line is NO BRIDGE CONFIGURED. With no
        # slack.json in the checkout they say neither that nor any other
        # listed verdict: they say CANNOT TELL, since a bridge may run from
        # another checkout. The docs name no such verdict for a bridge.
        room = self.opened(room="acme_human")
        said = self.ok("say", room, "hello").both.lower()
        doctor = self.ok("doctor").both.lower()
        line = [l for l in doctor.splitlines()
                if l.strip().startswith("#" + room)]
        self.assertTrue(line, doctor)
        for text in (said, line[0]):
            self.assertNotIn("no bridge configured", text,
                             "fixed: the docs' verdict is printed; settle "
                             "SAY-013b")
            self.assertIn("cannot tell", text)

    @proves("SLACK-007b")
    def test_a_checkout_that_cannot_be_written_ends_the_bridge_at_its_first_post(self):
        # README "Reaching a human": if the lock cannot be taken because the
        # directory cannot be written, "the bridge starts anyway". It starts,
        # posts #1, then exits on a PermissionError saving the thread it
        # posted (slack-threads.json), before claiming #1; #2 is never posted.
        if os.geteuid() == 0:
            raise unittest.SkipTest("root writes a read-only directory")
        fake = self.slack()
        room = self.human_room(fake)
        self.ok("say", room, "one")
        mode = stat.S_IMODE(os.stat(self.a.state).st_mode)
        os.chmod(self.a.state, 0o555)
        self.addCleanup(os.chmod, self.a.state, mode)
        leash = self.start_slack()
        self.wait_posts(fake, 1)
        self.ok("say", room, "two")
        self.wait(lambda: leash.exit_code() is not None
                  or len(fake.bot_posts()) >= 2,
                  "the bridge to exit or to post #2")
        self.assertIsNotNone(leash.exit_code(), "fixed: the bridge kept "
                             "running and posted #2; settle SLACK-007b")
        self.assertNotEqual(leash.exit_code(), 0, leash.log())
        self.assertIn("starting anyway", leash.log())


class HubBridgeGapTest(HubCase):
    """The hub bridge's gaps (docs/behaviors.md, "Bridge gaps")."""

    @proves("HUB-001d")
    def test_a_room_deleted_and_opened_again_does_not_reach_the_hub(self):
        # README "Sharing a room with another machine": the rooms in the
        # config are copied to the hub. A room deleted and opened again under
        # the same name, while the bridge runs, never is: the bridge keeps its
        # marks by room name, so it never joins the new room as its reader,
        # and logs "cannot read #<room>: hub-bridge has not joined" on every
        # cycle. A restarted bridge does the same.
        hub = self.hub()
        leash = self.bridged(hub)
        for text in ("old one", "old two"):
            self.a.ok("say", HUB_ROOM, text)
        def said():
            return [m["text"] for m in hub.messages(HUB_ROOM)
                    if m["kind"] == "say"]
        self.wait(lambda: len(said()) >= 2, "two on the hub")
        self.a.ok("delete", HUB_ROOM, "--yes")
        self.a.ok("open", HUB_ROOM)
        for text in ("new one", "new two"):
            self.a.ok("say", HUB_ROOM, text)
        stuck = "cannot read #%s" % HUB_ROOM
        seen = leash.log().count(stuck)
        leash.wait_log(stuck, count=seen + 2)
        leash.release()
        again = self.start_hub(self.a)
        again.wait_log(stuck, count=2)
        self.assertEqual(said(), ["old one", "old two"],
                         "fixed: the new room reached the hub; settle HUB-001d")
