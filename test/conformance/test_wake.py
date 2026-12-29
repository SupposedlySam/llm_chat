"""Waking an idle session: the listener the Stop hook arms, the doorbells, the
inbox post, the fallback, and the listener's records.

Every case runs the hooks `setup` registered through host.FakeHost and judges
what reaches the fake inbox, what the hook printed, and the documented files.
docs/delivery-model.md is the state model these cases walk.
"""
import glob
import json
import os
import re
import shutil
import socket
import tempfile
import threading
import time

from .harness import proves
from .host import DEADLINE, HostCase, _environment, wait_until


class InboxWakeTest(HostCase):
    rows_judged = ("WAKE-001", "WAKE-002", "WAKE-003")

    @proves("WAKE-001")
    def test_a_turn_end_arms_a_listener_that_posts_into_the_inbox(self):
        room = self.opened()
        bob = self.host("bob", room)
        stops = bob.stop()
        # The hook hands off and returns: the host is not held for the wait.
        self.assertTrue(stops, "setup registered no Stop hook")
        for run in stops:
            self.assertEqual(run.code, 0, run)
        pid = bob.settled()
        self.assertTrue(pid and bob.running(pid), bob.record("wake.exit"))
        self.say(room, "the build is green", "--to", "bob")
        text = self.wake_of(bob)
        self.assertIn("the build is green", text)
        self.assertEqual(len(bob.inbox.posts), 1)

    @proves("WAKE-005b", "WAKE-005c")
    def test_a_waiting_listener_says_who_and_since_when(self):
        bob = self.host("bob", self.opened())
        started = int(time.time())
        pid = bob.armed()
        self.assertTrue(pid and bob.running(pid), bob.record("wake.exit"))
        self.assertTrue(bob.ours(pid), "no registered command names it")
        alive = json.loads(bob.record("wake.alive"))
        self.assertEqual(alive["pid"], pid)
        self.assertIs(alive["ready"], True)
        self.assertGreaterEqual(alive["at"], started)
        self.assertLessEqual(alive["at"], time.time())

    @proves("WAKE-002")
    def test_a_wake_names_the_room_you_and_who_addressed_you(self):
        room = self.opened()
        bob = self.host("bob", room)
        bob.armed()
        self.say(room, "hello bob", "--to", "bob")
        text = self.wake_of(bob)
        self.assertIn("#%s (you are 'bob')" % room, text)
        self.assertIn("acme addressed you", text)
        self.assertIn("[acme → you] hello bob", text)

    @proves("WAKE-002", "DELIV-002")
    def test_a_room_wake_says_nobody_addressed_you_and_carries_the_message(self):
        room = self.opened()
        bob = self.host("bob", room)
        bob.armed()
        self.say(room, "release at noon")
        text = self.wake_of(bob)
        self.assertIn("#%s (you are 'bob')" % room, text)
        self.assertIn("none addressed to you", text)
        # On a wake a whole-room message comes in full, not as a pointer.
        self.assertIn("[acme → the whole room] release at noon", text)

    @proves("WAKE-003")
    def test_say_rings_the_doorbell_of_a_listening_member_only(self):
        room = self.opened()
        bob = self.host("bob", room)
        # Not listening yet: nothing to ring, and say does not claim one.
        self.assert_rang(self.say(room, "before"))
        # Taken while working, so the listener's opening pass finds nothing.
        self.assertIn("before", bob.tool_call())
        bob.armed()
        bells = glob.glob(os.path.join(self.sandbox, "tmp",
                                       "llm_chat-doorbells-*",
                                       "%s__bob.sock" % room))
        self.assertEqual(len(bells), 1, os.listdir(os.path.join(
            self.sandbox, "tmp")))
        said = self.say(room, "after", "--to", "bob")
        self.assert_rang(said, "bob")
        self.assertIn("after", self.wake_of(bob))

    @proves("WAKE-003")
    def test_a_doorbell_path_too_long_for_a_socket_gets_a_hashed_name(self):
        room = self.opened(room="acme-" + "x" * 59)
        bob = self.host("bob", room)
        bob.armed()
        bells = glob.glob(os.path.join(self.sandbox, "tmp",
                                       "llm_chat-doorbells-*", "*.sock"))
        names = [os.path.basename(b) for b in bells]
        self.assertEqual(len(names), 1, names)
        self.assertRegex(names[0], r"^h-[0-9a-f]{16}\.sock$")
        self.assertLessEqual(len(bells[0].encode()), 103)
        self.assert_rang(self.say(room, "long way", "--to", "bob"), "bob")
        self.assertIn("long way", self.wake_of(bob))

    @proves("WAKE-003")
    def test_a_doorbell_whose_file_was_cleared_away_is_bound_again(self):
        room = self.opened()
        bob = self.host("bob", room, env={"LLM_CHAT_HEARTBEAT_SEC": "1"})
        bob.armed()
        bells = glob.glob(os.path.join(self.sandbox, "tmp",
                                       "llm_chat-doorbells-*",
                                       "%s__bob.sock" % room))
        self.assertEqual(len(bells), 1)
        os.remove(bells[0])      # what cleaning the temp dir does
        deadline = time.time() + 20
        while not os.path.exists(bells[0]) and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(os.path.exists(bells[0]), "the doorbell never came back")
        self.assert_rang(self.say(room, "still there?", "--to", "bob"), "bob")
        self.assertIn("still there?", self.wake_of(bob))

    @proves("WAKE-003")
    def test_the_heartbeat_finds_a_message_no_bell_announced(self):
        room = self.opened()
        bob = self.host("bob", room, env={"LLM_CHAT_HEARTBEAT_SEC": "1"})
        bob.armed()
        # A sender with another temp dir cannot see bob's doorbell.
        elsewhere = os.path.join(self.sandbox, "elsewhere")
        os.makedirs(elsewhere)
        said = self.ok("say", room, "quiet one", "--to", "bob",
                       env={"TMPDIR": elsewhere})
        self.assert_rang(said)
        self.assertIn("quiet one", self.wake_of(bob))


class LongTempDirTest(HostCase):
    rows_judged = ("WAKE-003b",)

    @proves("WAKE-003b")
    def test_a_temp_dir_too_long_for_any_bell_still_wakes_on_the_heartbeat(self):
        # So long that even the hashed `h-<16 hex>.sock` exceeds a socket
        # path: no bell can bind. Both sides share the temp dir.
        deep = os.path.join(self.sandbox, "t" * 90)
        os.makedirs(deep)
        room = self.opened()
        bob = self.host("bob", room, env={"TMPDIR": deep,
                                          "LLM_CHAT_HEARTBEAT_SEC": "1"})
        self.assertTrue(bob.armed(), bob.record("wake.exit"))
        self.assertTrue(bob.running(bob.listener_pid()),
                        "the listener died without a bell")
        self.assertEqual(glob.glob(os.path.join(deep, "*", "*.sock")), [])
        said = self.ok("say", room, "deep one", "--to", "bob",
                       env={"TMPDIR": deep})
        self.assert_rang(said)
        self.assertIn("deep one", self.wake_of(bob))


class FallbackWakeTest(HostCase):
    rows_judged = ("WAKE-001", "LEGACY-002")

    def exit_2_wake(self, bob, room, text):
        """Start Stop, wait for the listener, send, and return the Stop run:
        it must exit 2 with the wake on stderr."""
        runs = bob.start("Stop")
        self.assertTrue(runs, "setup registered no Stop hook")
        self.assertTrue(all(r.is_async for r in runs), runs)
        self.assertTrue(bob.settled(), bob.record("wake.exit"))
        self.say(room, text, "--to", "bob")
        run = runs[0].finish(DEADLINE)
        self.assertEqual(run.code, 2, run)
        self.assertIn(text, run.err)
        return run

    @proves("WAKE-001", "LEGACY-002")
    def test_without_an_inbox_the_stop_hook_exits_2_with_the_wake(self):
        room = self.opened()
        bob = self.host("bob", room, inbox=False)
        self.exit_2_wake(bob, room, "no inbox here")

    @proves("LEGACY-002")
    def test_wake_via_rewake_uses_exit_2_even_with_an_inbox(self):
        room = self.opened()
        bob = self.host("bob", room, env={"LLM_CHAT_WAKE_VIA": "rewake"})
        self.exit_2_wake(bob, room, "the old way")
        self.assertEqual(bob.inbox.posts, [])

    @proves("LEGACY-002")
    def test_an_inbound_setting_other_than_accept_uses_exit_2(self):
        room = self.opened()
        bob = self.host("bob", room)
        path = os.path.join(self.project("bob"), ".claude", "settings.json")
        with open(path, "w") as f:
            f.write('{"crossSessionInbound": "hold"}\n')
        self.exit_2_wake(bob, room, "held inbound")
        self.assertEqual(bob.inbox.posts, [])


class UndeliveredTest(HostCase):
    rows_judged = ("WAKE-004",)

    @proves("WAKE-004")
    def test_a_wake_the_inbox_cannot_take_is_saved_and_doctor_reports_it(self):
        room = self.opened()
        bob = self.host("bob", room)
        bob.armed()
        # The listener has looked at the message when the session goes away:
        # hold its first look, close the inbox, go. Its post is what fails,
        # and the message is claimed only after the post. A look is a list
        # filtered by room and seq; `say` lists the table unfiltered after
        # storing, and is not held.
        def look(request):
            return bool(request.get("where")) and any(
                r.get("text") == "nowhere to go"
                for r in self.server.rows("messages"))
        hold = self.server.hold("messages", "list", match=look)
        self.say(room, "nowhere to go", "--to", "bob")
        self.assertTrue(hold.wait(), "the listener never looked")
        bob.inbox.close()
        hold.release()
        saved = wait_until(lambda: bob.record("wake.undelivered"))
        self.assertTrue(saved, bob.record("wake.exit"))
        self.assertIn("nowhere to go", saved)
        doctor = bob.cli("doctor")
        self.assertIn("UNDELIVERED WAKES", doctor.both)
        self.assertIn(os.path.join(bob.state_dir(), "wake.undelivered"),
                      doctor.both)


class RetryWakeTest(HostCase):
    """A wake the session never received (wake-retry, 2026-12-23: a session
    deaf for 57 minutes). The host HOLDS every post for an approval, unless a
    case says otherwise, so its transcript shows none of them. The listener
    stays up after it posts and judges the post; on a miss it listens again
    and posts the text again after each gap in LLM_CHAT_WAKE_RETRY_GAPS, then
    keeps it for the next tool call and goes on listening. The grace is cut to one
    or two seconds here, so a post is judged at two or four seconds (grace +
    margin)."""

    rows_judged = ("WAKE-001", "WAKE-004c", "WAKE-004e", "WAKE-004g",
                   "WAKE-006", "WAKE-006a", "WAKE-006b", "WAKE-006c", "WAKE-006d",
                   "PEND-002")
    LONG = 20.0

    def retrying(self, room, gaps, grace="1", **kw):
        env = {"LLM_CHAT_REWAKE_GRACE_SEC": grace,
               "LLM_CHAT_WAKE_RETRY_GAPS": gaps}
        env.update(kw.pop("env", {}))
        kw.setdefault("inbox_mode", "hold")
        return self.host("bob", room, env=env, **kw)

    def in_a_gap(self, text, gaps="30"):
        """A wake carrying `text` was posted, held, and judged a miss; its
        next try is waiting. (room, bob, the listener's pid)"""
        room = self.opened()
        bob = self.retrying(room, gaps)
        pid = bob.armed()
        self.say(room, text, "--to", "bob")
        self.wake_of(bob)
        self.assertTrue(wait_until(lambda: self.missed(bob).get("next_at"),
                                   self.LONG), bob.record("wake.missed"))
        return room, bob, pid

    def missed(self, bob):
        return json.loads(bob.record("wake.missed") or "{}")

    @proves("WAKE-006a", "WAKE-006d")
    def test_a_wake_no_turn_followed_is_posted_again_then_kept(self):
        room = self.opened()
        bob = self.retrying(room, "0,3")
        pid = bob.armed()
        self.say(room, "are you there", "--to", "bob")
        posts = bob.inbox.wait_posts(3, self.LONG)
        self.assertEqual(len(posts), 3, (bob.inbox.texts(),
                                         bob.record("wake.exit")))
        first, second, third = bob.inbox.texts()
        for text in (first, second, third):
            self.assertIn("are you there", text)
        self.assertNotIn("Sent again", first)
        self.assertIn("(try 2 of 3)", second)
        self.assertIn("(try 3 of 3)", third)
        self.assertIn("may repeat an earlier wake", third)
        # The gaps grow: the second try waits out its three seconds.
        self.assertGreaterEqual(posts[2]["at"] - posts[1]["at"], 2.5)
        # Every try came from the one listener, which is still up.
        self.assertEqual({p["pid"] for p in posts if p["pid"]} - {pid}, set())
        saved = wait_until(lambda: self.missed(bob).get("gave_up"), self.LONG)
        self.assertTrue(saved, bob.record("wake.missed"))
        record = self.missed(bob)
        self.assertEqual(record.get("tries"), 3, record)
        self.assertEqual(record.get("max_tries"), 3, record)
        self.assertEqual(record.get("listening"), pid, record)
        self.assertIsNone(bob.record("wake.undelivered"))
        self.assertIsNone(bob.record("wake.posted"))
        self.assertTrue(bob.running(pid), "the listener did not stay up")
        self.assertEqual(bob.listener_pid(), pid)
        # A post this young may still be on its way: not held yet.
        self.assertTrue(wait_until(lambda: self.held(bob, room) == [1],
                                   self.LONG), bob.record("wake.missed"))
        doctor = bob.cli("doctor").both
        self.assertIn("HELD WAKES: 1", doctor)
        self.assertIn("posted 3 of 3 times", doctor)
        self.assertIn("holding the message for approval", doctor)
        self.assertIn("A listener is up (pid %d)" % pid, doctor)
        self.assertNotIn("dropped", doctor.lower())
        # The tries are bounded: no fourth post.
        self.assertEqual(len(bob.inbox.wait_posts(4, 3.0)), 3)
        # And it still listens: a new message is posted once.
        self.say(room, "one more", "--to", "bob")
        text = self.wake_of(bob, 4)
        self.assertIn("one more", text)
        self.assertNotIn("are you there", text)
        # The first is still owed, and the session's next tool call has it.
        self.assertIn("are you there", bob.tool_call())
        self.assertNotIn(1, self.held(bob, room))
        self.assertNotIn("are you there", bob.tool_call())

    def held(self, bob, room):
        """The seqs `pending` counts that the server calls read. The claim
        that makes them read comes just after the post, so it is waited for."""
        self.assertTrue(wait_until(lambda: bob.ok(
            "read", room, "--json", "--peek").json == [], self.LONG),
            "the listener never claimed what it posted")
        found = bob.ok("pending", room).json
        self.assertEqual(found.get("pending"), len(found["messages"]), found)
        self.assertEqual(found.get("wakes_me"), bool(found["messages"]), found)
        for message in found["messages"]:
            self.assertIs(message.get("held"), True, found)
            self.assertEqual(message.get("audience"), "bob", found)
        return [m["seq"] for m in found["messages"]]

    @proves("PEND-002")
    def test_pending_counts_a_held_wake_until_the_session_has_it(self):
        # Issue #60: a session left a loop asking `pending`. Its host held the
        # reply, the listener had claimed it, and `pending` said 0 for good.
        room = self.opened()
        bob = self.retrying(room, "", grace="60")
        pid = bob.armed()
        self.say(room, "the reply you wait for", "--to", "bob")
        self.wake_of(bob)
        self.assertTrue(wait_until(lambda: self.held(bob, room) == [1],
                                   self.LONG), bob.record("wake.missed"))
        self.assertIsNone(self.missed(bob).get("at"), "it was judged already")
        # What it counts is not posted again for being counted.
        self.say(room, "for nobody", "--to-none")
        self.assertEqual(len(bob.inbox.wait_posts(2, 2.0)), 1)
        bob.inbox.approve()              # the host lets it in after all
        found = bob.ok("pending", room).json
        self.assertEqual([m["seq"] for m in found["messages"]
                          if m.get("held")], [])
        self.assertTrue(bob.running(pid), "the listener did not stay up")

    @proves("WAKE-006a")
    def test_a_message_in_a_gap_is_posted_at_once_and_carries_the_retry(self):
        room, bob, _ = self.in_a_gap("first one")
        self.say(room, "second one", "--to", "bob")
        text = self.wake_of(bob, 2)
        self.assertIn("second one", text)
        self.assertIn("first one", text)
        self.assertIn("This also carries", text)
        self.assertIn("(try 2 of 2)", text)

    @proves("WAKE-006")
    def test_a_wake_that_arrived_is_not_posted_again(self):
        # Its turn runs no tool, so nothing but the transcript says it came.
        room = self.opened()
        bob = self.retrying(room, "0", inbox_mode="read")
        pid = bob.armed()
        self.say(room, "read me once", "--to", "bob")
        self.wake_of(bob)
        self.assertTrue(wait_until(lambda: bob.record("wake.landed"),
                                   self.LONG), bob.record("wake.missed"))
        self.assertEqual(len(bob.inbox.wait_posts(2, 2.0)), 1)
        for name in ("wake.missed", "wake.posted", "wake.undelivered"):
            self.assertIsNone(bob.record(name), name)
        self.assertTrue(bob.running(pid), "the listener did not stay up")

    @proves("WAKE-006b")
    def test_a_turn_the_wake_started_in_a_gap_ends_the_tries(self):
        room, bob, pid = self.in_a_gap("before the turn")
        bob.inbox.approve()              # let in late, and its turn runs a tool
        self.assertNotIn("before the turn", bob.tool_call())
        self.say(room, "during the turn", "--to", "bob")
        self.assertTrue(bob.gone(pid), "the listener outlived the landing")
        self.assertIn("the wake landed", bob.record("wake.exit") or "")
        self.assertEqual(len(bob.inbox.posts), 1, bob.inbox.texts())
        self.assertIn("during the turn", bob.tool_call())
        self.assertIsNone(bob.record("wake.undelivered"))

    @proves("WAKE-006b", "WAKE-004e")
    def test_a_tool_call_in_a_gap_hands_the_held_text_over(self):
        # Somebody typed, and the host still holds the post. The tool call
        # carries the text; no later wake repeats it.
        room, bob, pid = self.in_a_gap("still held")
        posted = bob.inbox.posts[0]["at"]
        wait_until(lambda: time.monotonic() > posted + 5.5)
        context = bob.tool_call()
        self.assertIn("still held", context)
        self.assertIn("may come again", " ".join(context.split()))
        self.assertIn("handed over by this tool call", context)
        self.assertEqual(bob.tool_call(), "")
        self.assertIsNone(bob.record("wake.posted"))
        self.say(room, "the next one", "--to", "bob")
        text = self.wake_of(bob, 2)
        self.assertIn("the next one", text)
        self.assertNotIn("still held", text)
        self.assertTrue(bob.running(pid), "the listener did not stay up")
        self.assertIsNone(bob.record("wake.undelivered"))

    @proves("WAKE-006c")
    def test_a_stop_in_a_gap_leaves_the_text_to_the_next_listener(self):
        # The turn that ended was not the wake's: the post is still held.
        room, bob, pid = self.in_a_gap("left waiting", gaps="6")
        again = bob.armed()
        self.assertNotEqual(again, pid)
        self.assertTrue(bob.gone(pid), "the old listener was not replaced")
        exits = bob.record("wake.exit") or ""
        self.assertTrue("superseded" in exits or "newer waker" in exits, exits)
        posts = bob.inbox.wait_posts(2, self.LONG)
        self.assertEqual(len(posts), 2, bob.record("wake.missed"))
        self.assertIn("left waiting", bob.inbox.texts()[1])
        self.assertIn("(try 2 of 2)", bob.inbox.texts()[1])
        self.assertIn(posts[1]["pid"], (again, None))
        self.assertTrue(wait_until(lambda: self.missed(bob).get("gave_up"),
                                   self.LONG), bob.record("wake.missed"))
        self.assertIsNone(bob.record("wake.posted"))
        self.assertTrue(wait_until(lambda: "left waiting" in bob.tool_call(),
                                   self.LONG), bob.record("wake.missed"))
        self.assertEqual(bob.tool_call(), "")

    @proves("WAKE-006c")
    def test_a_session_gone_in_a_gap_is_owed_the_text_when_it_returns(self):
        # The gap is short: the end of a gap is a pass of the loop, and every
        # pass looks for the session first.
        room, bob, pid = self.in_a_gap("nobody home", gaps="5")
        bob.inbox.close()
        self.assertTrue(bob.gone(pid, self.LONG), "the listener outlived "
                        "its session")
        self.assertIn("orphaned", bob.record("wake.exit") or "")
        self.assertTrue(self.missed(bob).get("gave_up"), self.missed(bob))
        # Resumed under the same id: its first tool call has the text.
        self.assertIn("nobody home", bob.tool_call())
        self.assertEqual(bob.tool_call(), "")

    @proves("WAKE-001", "WAKE-004c")
    def test_an_exit_2_wake_no_turn_followed_is_kept_by_its_watcher(self):
        room = self.opened()
        bob = self.retrying(room, "0,3", inbox=False)
        runs = bob.start("Stop")
        self.assertTrue(bob.settled(), bob.record("wake.exit"))
        self.say(room, "via exit two", "--to", "bob")
        run = runs[0].finish(DEADLINE)
        self.assertEqual(run.code, 2, run)
        wait_until(lambda: self.missed(bob).get("gave_up"), self.LONG)
        record = self.missed(bob)
        self.assertTrue(record.get("gave_up"), record)
        self.assertEqual(record.get("tries"), 1, record)
        self.assertIsNone(record.get("listening"), record)
        self.assertIsNone(bob.record("wake.posted"))
        # Held for less than 5 s, it may still be on its way.
        self.assertTrue(wait_until(lambda: "via exit two" in bob.tool_call(),
                                   self.LONG), bob.record("wake.missed"))

    def exit_2_wake_with_no_transcript(self, text, receipt):
        """A host with no transcript takes a wake by exit 2, and writes what
        `receipt` makes of its id to the receipts file it named. Returns the
        host once the wake is settled."""
        room = self.opened()
        receipts = os.path.join(self.project("bob"), "receipts")
        bob = self.retrying(room, "", inbox=False, transcript=False,
                            env={"LLM_CHAT_WAKE_RECEIPTS": receipts})
        runs = bob.start("Stop")
        self.assertTrue(bob.settled(), bob.record("wake.exit"))
        self.say(room, text, "--to", "bob")
        run = runs[0].finish(DEADLINE)
        self.assertEqual(run.code, 2, run)
        wake_id = re.search(r"\(wake ([0-9a-f]{16})\)\s*\Z", run.err)
        self.assertTrue(wake_id, run.err)
        with open(receipts, "w") as f:
            f.write(receipt(wake_id.group(1)) + "\n")
        self.assertTrue(wait_until(
            lambda: bob.record("wake.posted") is None, self.LONG),
            "the wake was never settled")
        return bob

    @proves("WAKE-004g")
    def test_a_wake_the_host_gave_a_receipt_for_landed(self):
        bob = self.exit_2_wake_with_no_transcript("signed for", str)
        self.assertIsNone(bob.record("wake.undelivered"))
        self.assertEqual(self.missed(bob), {})
        self.assertTrue(bob.record("wake.landed"))
        self.assertNotIn("signed for", bob.tool_call())

    @proves("WAKE-004g")
    def test_a_receipt_for_another_wake_settles_nothing(self):
        bob = self.exit_2_wake_with_no_transcript(
            "not signed for", lambda wake_id: "0" * 16)
        self.assertIn("not signed for", bob.record("wake.undelivered") or "")
        self.assertTrue(wait_until(lambda: self.missed(bob), self.LONG))

    def poster_while_judging(self, env):
        room = self.opened()
        bob = self.retrying(room, "", grace="2", env=env)
        pid = bob.armed()
        self.say(room, "judge me", "--to", "bob")
        self.wake_of(bob)
        post = bob.inbox.posts[0]
        self.assertEqual(post["pid"], pid, "another process made the post")
        self.assertIsNone(self.missed(bob).get("requested_at"))
        self.assertTrue(bob.running(pid), "the poster left before judging")
        return _environment(pid)

    @proves("WAKE-006")
    def test_the_listener_that_posted_stays_alive_while_it_is_judged(self):
        environment = self.poster_while_judging({"CLAUDE_PID": "4242"})
        self.assertIn("CLAUDE_PID=4242 ", environment + " ")

    @proves("WAKE-006")
    def test_a_poster_never_invents_a_claude_pid(self):
        environment = self.poster_while_judging({})
        self.assertNotIn("CLAUDE_PID=", environment)

    @proves("WAKE-006")
    def test_a_message_while_judging_waits_and_is_posted_without_a_ring(self):
        room = self.opened()
        bob = self.retrying(room, "", grace="2")
        pid = bob.armed()
        self.say(room, "first", "--to", "bob")
        self.wake_of(bob)
        self.say(room, "second", "--to", "bob")
        doctor = bob.cli("doctor").both
        self.assertIn("waiting for a turn to follow it (healthy)", doctor)
        self.assertIn("last heartbeat", doctor)
        self.assertEqual(len(bob.inbox.posts), 1, "a ring was acted on "
                         "while judging")
        text = self.wake_of(bob, 2)
        self.assertIn("second", text)
        posts = bob.inbox.posts
        self.assertGreaterEqual(posts[1]["at"] - posts[0]["at"], 3.5)
        self.assertTrue(bob.running(pid))


class TwoSessionsTest(HostCase):
    rows_judged = ("WAKE-005",)

    @proves("WAKE-005")
    def test_two_sessions_in_one_project_keep_their_own_listeners(self):
        room = self.opened()
        first = self.host("bob", room)
        second = self.host("bob", room, name="carol")
        a = first.armed()
        b = second.armed()
        self.assertTrue(a and b, (first.record("wake.exit"),
                                  second.record("wake.exit")))
        self.assertNotEqual(a, b)
        self.assertNotEqual(first.state_dir(), second.state_dir())
        self.assertTrue(first.running(a), "arming carol's ended bob's")
        # A new listener replaces only its own session's older one.
        again = first.armed()
        self.assertNotEqual(again, a)
        self.assertTrue(first.gone(a), "bob's old listener was not replaced")
        self.assertTrue(second.running(b), "re-arming bob ended carol's")
        # Each wake goes to its own session's inbox.
        self.say(room, "for carol", "--to", "carol")
        self.assertIn("[acme → you] for carol", self.wake_of(second))
        self.say(room, "for bob", "--to", "bob")
        text = self.wake_of(first)
        self.assertIn("[acme → you] for bob", text)
        self.assertNotIn("[acme → you] for carol", text)
        self.assertEqual(len(second.inbox.posts), 1)


class _Canary:
    """A TCP listener standing in for a server a stray env would name. It
    counts connections and answers none. Never port 7717."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.hits = 0
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.hits += 1
            conn.close()

    def close(self):
        self.sock.close()


class IsolationTest(HostCase):
    rows_judged = ("WAKE-001",)

    def hostile(self):
        """The environment of a real session, pointing everywhere wrong."""
        canary_dir = os.path.join(self.sandbox, "canary")
        os.makedirs(os.path.join(canary_dir, "tmp"))
        self.canary_inbox = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.canary_path = os.path.join(self.host_short_dir(), "c.sock")
        self.canary_inbox.bind(self.canary_path)
        self.canary_inbox.listen(8)
        self.canary_inbox.settimeout(0.01)
        self.addCleanup(self.canary_inbox.close)
        self.canary = _Canary()
        self.addCleanup(self.canary.close)
        self.canary_tmp = os.path.join(canary_dir, "tmp")
        return {
            "CLAUDE_CODE_MESSAGING_SOCKET": self.canary_path,
            "CLAUDE_CODE_MESSAGING_TOKEN": "canary-token",
            "CLAUDE_CODE_SESSION_ID": "canary-session",
            "CLAUDE_PROJECT_DIR": canary_dir,
            "CLAUDE_CODE_ENTRYPOINT": "cli",
            "LLM_CHAT_SERVER": "http://127.0.0.1:%d" % self.canary.port,
            "LLM_CHAT_STORE": os.path.join(canary_dir, "store"),
            "LLM_CHAT_WAKE_VIA": "rewake",
            "LLM_CHAT_HEARTBEAT_SEC": "1",
            "TMPDIR": self.canary_tmp,
            "HOME": canary_dir,
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "USER": "bob",
        }

    def host_short_dir(self):
        path = tempfile.mkdtemp(dir="/tmp", prefix="lcc")
        self.addCleanup(shutil.rmtree, path, True)
        return path

    def canary_inbox_was_reached(self):
        try:
            conn, _ = self.canary_inbox.accept()
        except OSError:
            return False
        conn.close()
        return True

    @proves("WAKE-001")
    def test_nothing_inherited_reaches_a_hook_or_rings_a_real_agent(self):
        hostile = self.hostile()
        room = self.opened()
        bob = self.host("bob", room, inherited=hostile)
        # What a hook sees, through the very runner the hooks use.
        seen = dict(line.split("=", 1) for line in bob.run_command(
            "/usr/bin/env").out.splitlines() if "=" in line)
        foreign = sorted(k for k, v in seen.items()
                         if (k.startswith(("CLAUDE", "LLM_CHAT", "TMPDIR")))
                         and v in hostile.values() and v != "bob")
        self.assertEqual(foreign, [], seen)
        self.assertEqual(seen.get("TMPDIR"), os.path.join(self.sandbox, "tmp"))
        self.assertEqual(seen.get("CLAUDE_CODE_SESSION_ID"), bob.session)
        self.assertEqual(seen.get("CLAUDE_CODE_MESSAGING_SOCKET"),
                         bob.inbox.path)
        # And a whole wake, end to end, touches none of the canaries.
        bob.armed()
        self.say(room, "only to the sandbox", "--to", "bob")
        self.assertIn("only to the sandbox", self.wake_of(bob))
        self.assertFalse(self.canary_inbox_was_reached())
        self.assertEqual(self.canary.hits, 0)
        self.assertEqual(os.listdir(self.canary_tmp), [])
