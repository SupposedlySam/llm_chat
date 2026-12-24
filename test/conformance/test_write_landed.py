"""A failed command must not lie about whether its write landed.

Every case here is judged from outside: the exit code, stderr (never a
traceback), and what the server holds afterwards. Requests time out after
TIMEOUT seconds (LLM_CHAT_HTTP_TIMEOUT), and a SLOW fault answers well after
that, so a case takes a second or two rather than the default ten.
"""
import glob
import json
import os
import re
import time
import urllib.parse

from .harness import Case, proves

TIMEOUT = "0.4"                 # seconds; the settle window is 3x this
SLOW = 1.5                      # a fault that answers after the timeout
FAST = {"LLM_CHAT_HTTP_TIMEOUT": TIMEOUT}


class LandedCase(Case):
    needs_faults = True

    def run_(self, *args, agent="acme", env=None):
        """The command under the short timeout, never with a traceback."""
        result = self.cli(*args, agent=agent, env=dict(FAST, **(env or {})))
        self.assertNotIn("Traceback", result.err, result)
        return result

    def texts(self, room):
        return [(m["seq"], m["text"])
                for m in sorted(self.server.rows("messages", channel=room),
                                key=lambda m: m["seq"])]

    def until(self, check, what):
        """Wait for a SLOW write to land in the fake."""
        deadline = time.time() + SLOW + 2
        while not check():
            self.assertLess(time.time(), deadline, what + " never landed")
            time.sleep(0.05)

    def until_stored(self, room, count):
        self.until(lambda: len(self.server.rows("messages", channel=room))
                   >= count, "the message")


# ── the answer is lost ──────────────────────────────────────────────────────

class LostAnswerTest(LandedCase):
    @proves("WRITE-001")
    def test_a_say_whose_answer_never_came_is_4_and_says_how_to_check(self):
        room = self.opened()
        self.server.delay("messages", "create", SLOW, times=1)
        result = self.run_("say", room, "hello")
        self.assertEqual(result.code, 4, result)
        self.assertEqual(result.out, "", result)
        self.assertIn("may or may not have\n  been applied", result.err)
        self.assertIn("llm_chat read %s --since 0 --peek" % room, result.err)
        # It did land, after the client stopped waiting: the 4 was honest.
        self.until_stored(room, 1)
        self.assertEqual(self.texts(room), [(1, "hello")])

    @proves("WRITE-001")
    def test_a_reset_after_the_write_landed_is_found_and_is_0(self):
        room = self.opened()
        self.server.reset("messages", "create", apply=True)
        result = self.run_("say", room, "hello")
        self.assertEqual(result.code, 0, result)
        self.assertIn("it landed", result.err)
        self.assertIn("sent #1", result.out)
        self.assertEqual(self.texts(room), [(1, "hello")])

    @proves("WRITE-001")
    def test_a_reset_before_the_write_landed_is_4_and_stored_nothing(self):
        room = self.opened()
        self.server.reset("messages", "create", apply=False)
        result = self.run_("say", room, "hello")
        self.assertEqual(result.code, 4, result)
        self.assertEqual(self.texts(room), [])

    @proves("WRITE-001")
    def test_an_answer_cut_short_is_found_and_is_0(self):
        room = self.opened()
        self.server.cut("messages", "create")
        result = self.run_("say", room, "hello")
        self.assertEqual(result.code, 0, result)
        self.assertIn("it landed", result.err)
        self.assertEqual(self.texts(room), [(1, "hello")])

    @proves("WRITE-001")
    def test_a_gateway_timeout_on_a_write_is_4_not_3(self):
        room = self.opened()
        self.server.fail("messages", "create", status=504)
        result = self.run_("say", room, "hello")
        self.assertEqual(result.code, 4, result)

    @proves("WRITE-001")
    def test_an_error_whose_body_was_cut_short_is_judged_by_its_status(self):
        for status, code in ((504, 4), (400, 1)):
            room = self.opened()
            self.server.fail_cut("messages", "create", status)
            result = self.run_("say", room, "hello")
            self.assertEqual(result.code, code, result)
            self.assertIn("HTTP %d" % status, result.err)
            self.assertEqual(self.texts(room), [])

    @proves("WRITE-001")
    def test_an_open_whose_create_answer_was_lost_says_join_not_open(self):
        room = self.room()
        self.server.delay("channels", "create", SLOW, times=1)
        result = self.run_("open", room, "--topic", "t")
        self.assertEqual(result.code, 4, result)
        self.assertIn("Do NOT open it again", result.err)
        self.assertIn("llm_chat join %s" % room, result.err)
        self.until(lambda: self.server.channel(room), "the room")
        self.assertEqual(self.run_("join", room).code, 0)
        self.assertEqual(self.server.channel(room)["topic"], "t")

    @proves("WRITE-001")
    def test_an_update_whose_answer_was_lost_is_4_and_safe_to_repeat(self):
        room = self.opened()
        self.server.delay("channels", "update", SLOW, times=1)
        result = self.run_("topic", room, "new")
        self.assertEqual(result.code, 4, result)
        self.assertIn("safe to repeat", result.err)
        self.assertEqual(self.run_("topic", room, "new").code, 0)


class ReadTimeoutTest(LandedCase):
    @proves("READ-010")
    def test_a_read_that_got_no_answer_is_3_and_wrote_nothing(self):
        room = self.opened()
        self.joined(room, "bob")
        self.run_("say", room, "hi")
        self.server.delay("messages", "list", SLOW, times=1)
        before = len(self.server.wrote("memberships", "update"))
        result = self.run_("read", room, agent="bob")
        self.assertEqual(result.code, 3, result)
        self.assertIn("no answer", result.err)
        self.assertEqual(len(self.server.wrote("memberships", "update")),
                         before)


# ── a failure after something landed ────────────────────────────────────────

class PartialTest(LandedCase):
    @proves("WRITE-002")
    def test_a_throttle_after_the_room_was_created_is_4_not_3(self):
        room = self.room()
        self.server.throttle("memberships", "create")
        result = self.run_("open", room)
        self.assertEqual(result.code, 4, result)
        self.assertIn("WAS CREATED", result.err)
        self.assertIn("PARTIAL", result.err)

    @proves("WRITE-002")
    def test_a_room_that_already_existed_is_not_a_partial_success(self):
        room = self.opened()
        self.server.throttle("memberships", "create")
        result = self.run_("join", room, agent="bob")
        self.assertEqual(result.code, 3, result)
        self.assertNotIn("PARTIAL", result.err)


# ── what the command is not for ─────────────────────────────────────────────

class IncidentalTest(LandedCase):
    @proves("WRITE-003")
    def test_a_refused_count_update_after_the_message_is_0_and_a_note(self):
        room = self.opened()
        self.server.throttle("channels", "update", times=99)
        result = self.run_("say", room, "hello")
        self.assertEqual(result.code, 0, result)
        self.assertIn("sent #1", result.out)
        self.assertIn("NOTE", result.err)
        self.assertIn("count", result.err)
        self.assertEqual(self.server.channel(room)["message_count"], 0)
        self.server.faults.clear()
        # The next send numbers past what is stored, and catches the count up.
        self.assertIn("sent #2", self.run_("say", room, "again").out)
        self.assertEqual(self.server.channel(room)["message_count"], 2)

    @proves("WRITE-003")
    def test_a_refused_rejoin_after_the_message_is_0(self):
        room = self.opened()
        self.joined(room, "bob")
        self.ok("leave", room, agent="bob")
        self.server.throttle("memberships", "update", times=99)
        result = self.run_("say", room, "back", agent="bob")
        self.assertEqual(result.code, 0, result)
        self.assertEqual([t for _, t in self.texts(room)].count("back"), 1)
        self.assertIn("NOTE", result.err)

    @proves("WRITE-004")
    def test_a_closed_stdout_after_the_message_is_stored_is_0(self):
        room = self.opened()
        process = self.started("say", room, "hello", env=FAST, piped=True)
        process.stdout.close()
        err = process.stderr.read()
        process.stderr.close()
        process.wait(timeout=10)
        self.assertEqual(process.returncode, 0, err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.texts(room), [(1, "hello")])


# ── the read cursor the server did not take ─────────────────────────────────

class LocalCursorTest(LandedCase):
    def cursor_files(self, agent):
        return glob.glob(os.path.join(self.sandbox, "store", "room-state",
                                      "**", agent + ".cursor.json"),
                         recursive=True)

    @proves("READ-011", "WRITE-003")
    def test_a_refused_cursor_is_kept_here_and_sent_with_the_next_read(self):
        room = self.opened()
        self.joined(room, "bob")
        self.run_("say", room, "one")
        self.server.throttle("memberships", "update", times=99)
        first = self.run_("read", room, agent="bob")
        self.assertEqual(first.code, 0, first)
        self.assertIn("one", first.out)
        self.assertIn("NOTE", first.err)
        self.assertEqual(len(self.cursor_files("bob")), 1)
        # Read is read: neither pending nor a second read offers it again.
        pending = self.run_("pending", room, agent="bob")
        self.assertEqual(pending.json["pending"], 0, pending)
        self.assertNotIn("one", self.run_("read", room, agent="bob").out)
        # Once the server takes it, the local copy is gone.
        self.server.faults.clear()
        self.run_("say", room, "two")
        self.assertIn("two", self.run_("read", room, agent="bob").out)
        self.assertEqual(self.cursor_files("bob"), [])
        (bob,) = self.server.rows("memberships", channel=room, identity="bob")
        self.assertEqual(bob["seen_seq"], 2)

    @proves("READ-011b")
    def test_the_kept_cursor_is_where_another_program_looks(self):
        room = self.opened()
        self.joined(room, "bob")
        self.run_("say", room, "one")
        (bob,) = self.server.rows("memberships", channel=room, identity="bob")
        path = os.path.join(
            self.sandbox, "store", "room-state",
            "port-%d" % urllib.parse.urlsplit(self.url).port, room, bob["id"],
            "bob.cursor.json")
        # Written by another program: this one must not show #1 again.
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            json.dump({"seen_seq": 1}, f)
        self.assertNotIn("one", self.run_("read", room, agent="bob").out)
        # And written by this one, for the other.
        self.run_("say", room, "two")
        self.server.throttle("memberships", "update", times=99)
        self.assertIn("two", self.run_("read", room, agent="bob").out)
        with open(path) as f:
            self.assertEqual(json.load(f), {"seen_seq": 2})

    @proves("READ-011")
    def test_a_kept_cursor_does_not_outlive_its_room(self):
        room = self.opened()
        self.joined(room, "bob")
        self.run_("say", room, "one")
        self.run_("say", room, "two")
        self.server.throttle("memberships", "update", times=99)
        self.run_("read", room, agent="bob")
        self.server.faults.clear()
        self.ok("delete", room, "--yes")
        self.opened(room=room)
        self.joined(room, "bob")
        self.run_("say", room, "fresh")
        self.assertIn("fresh", self.run_("read", room, agent="bob").out)


# ── say --once KEY ──────────────────────────────────────────────────────────

class OnceTest(LandedCase):
    @proves("SAY-015")
    def test_a_lost_answer_then_the_same_key_never_stores_it_twice(self):
        room = self.opened()
        self.server.delay("messages", "create", SLOW, times=1)
        first = self.run_("say", room, "hello", "--once", "k1")
        self.assertEqual(first.code, 4, first)
        self.assertIn("same --once key", first.err)
        settling = self.run_("say", room, "hello", "--once", "k1")
        self.assertEqual(settling.code, 4, settling)
        self.assertIn("settling", settling.err)
        self.until_stored(room, 1)
        again = self.run_("say", room, "hello", "--once", "k1")
        self.assertEqual(again.code, 0, again)
        self.assertIn("already stored as #1", again.out)
        self.assertEqual(self.texts(room), [(1, "hello")])

    @proves("SAY-015")
    def test_a_say_killed_after_the_store_is_not_sent_twice(self):
        room = self.opened()
        self.server.delay("messages", "create", SLOW, times=1)
        # The default timeout: the say is still waiting when it is killed.
        process = self.started("say", room, "hello", "--once", "k1")
        self.until(lambda: self.server.wrote("messages", "create"),
                   "the request")
        process.kill()
        process.wait(timeout=5)
        self.until_stored(room, 1)
        again = self.run_("say", room, "hello", "--once", "k1")
        self.assertEqual(again.code, 0, again)
        self.assertIn("already stored as #1", again.out)
        self.assertEqual(self.texts(room), [(1, "hello")])

    @proves("SAY-015")
    def test_a_definite_failure_then_the_same_key_sends(self):
        room = self.opened()
        self.server.throttle("messages", "create", times=99)
        self.assertEqual(self.run_("say", room, "hi", "--once", "k1").code, 3)
        self.server.faults.clear()
        # A LONG SETTLE WINDOW for the resend: the throttle's own retries
        # outlast the short one, and a key left in doubt would then send
        # anyway. Sent at once means the failure freed the key.
        again = self.run_("say", room, "hi", "--once", "k1",
                          env={"LLM_CHAT_HTTP_TIMEOUT": "60"})
        self.assertIn("sent #1", again.out, again)
        self.assertEqual(self.texts(room), [(1, "hi")])

    @proves("SAY-015")
    def test_a_key_is_one_message_and_two_keys_are_two(self):
        room = self.opened()
        self.assertIn("sent #1", self.run_("say", room, "ok", "--once", "a").out)
        self.assertIn("already stored as #1",
                      self.run_("say", room, "ok", "--once", "a").out)
        self.assertIn("sent #2", self.run_("say", room, "ok", "--once", "b").out)
        self.assertEqual(self.texts(room), [(1, "ok"), (2, "ok")])

    @proves("SAY-015")
    def test_a_key_used_for_another_text_is_refused(self):
        room = self.opened()
        self.run_("say", room, "first", "--once", "a")
        result = self.run_("say", room, "second", "--once", "a")
        self.assertEqual(result.code, 1, result)
        self.assertIn("different text", result.err)
        self.assertEqual(self.texts(room), [(1, "first")])

    @proves("SAY-015")
    def test_a_key_that_cannot_be_recorded_is_3_and_sends_nothing(self):
        room = self.opened()
        state = os.path.join(self.sandbox, "store", "room-state")
        os.makedirs(state, exist_ok=True)
        os.chmod(state, 0o500)
        self.addCleanup(os.chmod, state, 0o700)
        result = self.run_("say", room, "hi", "--once", "a")
        self.assertEqual(result.code, 3, result)
        self.assertIn("could not be recorded", result.err)
        self.assertEqual(self.texts(room), [])

    def stored_unanswered(self, room, *args):
        """Send with a key; the message lands and its answer is lost."""
        self.server.delay("messages", "create", SLOW, times=1)
        held = len(self.server.rows("messages", channel=room))
        result = self.run_("say", room, *args)
        self.assertEqual(result.code, 4, result)
        self.until_stored(room, held + 1)

    @proves("SAY-015")
    def test_a_stored_message_is_the_answer_even_in_a_room_closed_since(self):
        room = self.opened()
        self.stored_unanswered(room, "hello", "--once", "k1")
        self.ok("close", room, "--reason", "done")
        again = self.run_("say", room, "hello", "--once", "k1")
        self.assertEqual(again.code, 0, again)
        self.assertIn("already stored as #1", again.out)
        # A key that sent nothing is still refused by the closed room.
        self.assertEqual(self.run_("say", room, "x", "--once", "k2").code, 1)
        texts = [text for _, text in self.texts(room)]
        self.assertEqual(texts.count("hello"), 1, texts)
        self.assertNotIn("x", texts)

    @proves("SAY-015")
    def test_a_stored_message_that_filled_the_room_is_still_the_answer(self):
        room = self.room()
        self.ok("open", room, "--max-messages", "1")
        self.ok("say", room, "hello", "--once", "k1")
        again = self.run_("say", room, "hello", "--once", "k1")
        self.assertEqual(again.code, 0, again)
        self.assertIn("already stored as #1", again.out)
        # Asking again did not close the room, which a send past the cap does.
        self.assertFalse(self.server.channel(room)["closed"])

    @proves("SAY-015")
    def test_a_stored_message_is_not_held_for_confirmation_again(self):
        self.session = "conf-session-once"     # only a session is held
        room = self.opened()
        self.joined(room, "bob")
        held = self.run_("say", room, "thanks!", "--once", "k1")
        self.assertEqual(held.code, 6, held)
        code = re.search(r"--confirm (\S+)", held.err).group(1)
        self.stored_unanswered(room, "thanks!", "--once", "k1",
                               "--confirm", code)
        again = self.run_("say", room, "thanks!", "--once", "k1")
        self.assertEqual(again.code, 0, again)
        self.assertIn("already stored as #1", again.out)

    @proves("SAY-016")
    def test_the_look_never_claims_a_message_another_key_sent(self):
        room = self.opened()
        # A is in doubt and never landed; B, the same text, is stored.
        self.server.reset("messages", "create", apply=False)
        self.assertEqual(self.run_("say", room, "ok", "--once", "A").code, 4)
        self.assertIn("sent #1", self.run_("say", room, "ok", "--once", "B").out)
        time.sleep(3 * float(TIMEOUT) + 0.1)
        again = self.run_("say", room, "ok", "--once", "A")
        self.assertIn("sent #2", again.out, again)
        self.assertEqual(self.texts(room), [(1, "ok"), (2, "ok")])

    # THE RECORD ON DISK, aged by hand. The 7-day prune reads the wall clock
    # and the record has no clock seam, so instead of moving the clock these
    # move the entry: rewrite its `at` to eight days ago and let the next
    # --once send's save do the pruning.
    def once_files(self, agent="acme"):
        return glob.glob(os.path.join(self.sandbox, "store", "room-state",
                                      "**", agent + ".once.json"),
                         recursive=True)

    def age_entry(self, key, **changes):
        (path,) = self.once_files()
        with open(path) as f:
            record = json.load(f)
        record["entries"][key].update(
            at=int(time.time() * 1000) - 8 * 24 * 3600 * 1000, **changes)
        with open(path, "w") as f:
            json.dump(record, f)

    @proves("SAY-015")
    def test_an_entry_IN_DOUBT_outlives_the_prune_however_old(self):
        """In doubt means the message may be stored. Dropping that entry
        frees the key, and the next send with it stores the text a second
        time: the one thing --once exists to prevent."""
        room = self.opened()
        self.ok("say", room, "hello", "--once", "k1")
        # As though the answer was lost a week ago: stored, never confirmed.
        self.age_entry("k1", seq=None, after=0)
        self.ok("say", room, "x", "--once", "k2")         # saves, so prunes
        again = self.run_("say", room, "hello", "--once", "k1")
        self.assertEqual(again.code, 0, again)
        self.assertIn("already stored as #1", again.out)
        self.assertEqual(self.texts(room), [(1, "hello"), (2, "x")])

    @proves("SAY-015")
    def test_a_CONFIRMED_entry_past_seven_days_is_dropped(self):
        """The prune's other half: a confirmed key is kept a week, then
        forgotten, so the record does not grow forever. Forgotten, the key
        is free and takes a new text instead of being refused for it."""
        room = self.opened()
        self.ok("say", room, "first", "--once", "a")
        self.age_entry("a")
        self.ok("say", room, "x", "--once", "b")          # saves, so prunes
        again = self.run_("say", room, "second", "--once", "a")
        self.assertEqual(again.code, 0, again)
        self.assertIn("sent #3", again.out)

    @proves("SAY-015")
    def test_a_record_unwritable_after_the_send_is_a_NOTE_not_a_failure(self):
        """The claim was written, the message is stored, and only the
        confirm cannot be: the send succeeded and must say so, exit 0, with
        a note — not exit non-zero, which a retrying caller reads as 'send
        it again'."""
        room = self.opened()
        self.server.delay("messages", "create", SLOW, times=1)
        process = self.started("say", room, "hello", "--once", "k1",
                               piped=True)
        self.until(lambda: self.server.wrote("messages", "create"),
                   "the request")
        (path,) = self.once_files()          # the claim, already on disk
        os.chmod(os.path.dirname(path), 0o500)
        self.addCleanup(os.chmod, os.path.dirname(path), 0o700)
        out, err = process.communicate(timeout=30)
        self.assertNotIn("Traceback", err)
        self.assertEqual(process.returncode, 0, (out, err))
        self.assertIn("sent #1", out)
        self.assertIn("NOTE", err)
        self.assertIn("could not record", err)
        self.assertEqual(self.texts(room), [(1, "hello")])

    @proves("SAY-015")
    def test_a_deleted_rooms_record_is_removed_by_the_new_rooms_first(self):
        """The row id in the path is what keeps the new room correct; this is
        the housekeeping beside it. Without it every delete-and-reopen leaves
        a record behind that nothing will ever read again."""
        room = self.opened()
        self.ok("say", room, "hello", "--once", "k1")
        (old,) = self.once_files()
        self.ok("delete", room, "--yes")
        self.opened(room=room)
        self.ok("say", room, "hello", "--once", "k1")
        self.assertFalse(os.path.exists(old), "the old room's record is kept")
        (new,) = self.once_files()
        self.assertNotEqual(new, old)


# ── the setting ─────────────────────────────────────────────────────────────

class TimeoutSettingTest(LandedCase):
    @proves("ENV-002")
    def test_an_unusable_timeout_means_the_default(self):
        room = self.opened()
        for value in ("abc", "0", "-1", "inf"):
            self.server.delay("messages", "create", 0.6, times=1)
            result = self.run_("say", room, value,
                               env={"LLM_CHAT_HTTP_TIMEOUT": value})
            self.assertEqual(result.code, 0, result)
        self.assertEqual(len(self.texts(room)), 4)
