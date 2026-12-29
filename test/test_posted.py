"""A claimed wake's text, from the post until the session has it.

2026-12-24: the listener posted into a session that was already working. The
host held the post, the work's next tool call was read as the wake's own turn,
and the only copy of the messages was deleted. Nobody ever read them. The
session's transcript is now the receipt, and a tool call hands over a text the
transcript does not show.

test_wake_retry drives the listener through these rules; here are the rules
themselves, and the delivery hook that acts on them.
"""
import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import load  # noqa: E402
from test_hooks import HookTestCase  # noqa: E402


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""        # absent: a string, so an assertion fails, not raises


def mode(path):
    try:
        return os.stat(path).st_mode & 0o777
    except OSError:
        return None


class Kept(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.kept = load("llm-chat-wake").kept
        self.dir = os.path.join(tmp.name, "state")
        self.path = os.path.join(self.dir, "wake.posted")
        self.undelivered = os.path.join(self.dir, "wake.undelivered")
        self.transcript = os.path.join(tmp.name, "t.jsonl")
        self.box = self.kept.PostedWake(self.path, self.undelivered)

    def write(self, text, how="a"):
        with open(self.transcript, how) as f:
            f.write(text + "\n")

    def keep(self, at=100.0, text="hello", **more):
        text = self.kept.stamp(text)
        self.box.keep(at, text, self.transcript, ["#r\n  hello"], **more)
        return text


class StampTest(Kept):
    def test_every_wake_ends_with_an_id_of_its_OWN(self):
        a, b = self.kept.stamp("same"), self.kept.stamp("same")
        self.assertNotEqual(a, b)
        self.assertRegex(a, r"\Asame\n\(wake [0-9a-f]{16}\)\Z")

    def test_an_id_QUOTED_in_a_message_is_not_the_wakes_own(self):
        text = self.keep(text="they said (wake 0123456789abcdef) to me")
        self.assertEqual(self.box.read()["id"], text[-17:-1])


class ReceiptTest(Kept):
    def test_the_id_in_the_transcript_is_the_receipt(self):
        self.write("before")
        text = self.keep()
        self.assertIs(self.box.receipt(), False)
        self.write("somebody typed something else")
        self.assertIs(self.box.receipt(), False)
        self.write(json.dumps({"content": text}))
        self.assertIs(self.box.receipt(), True)

    def test_only_what_came_AFTER_the_post_counts(self):
        """The same text can be there already: a session reading its own
        state files writes their content to its transcript."""
        text = self.kept.stamp("hello")
        self.write(text)
        self.box.keep(100.0, text, self.transcript)
        self.assertIs(self.box.receipt(), False)

    def test_a_transcript_that_was_REWRITTEN_is_searched_whole(self):
        self.write("a long history " * 50)
        text = self.keep()
        self.write(text, "w")
        self.assertIs(self.box.receipt(), True)

    def test_with_nothing_to_look_in_the_answer_is_neither(self):
        self.assertIsNone(self.box.receipt(), "no wake is kept")
        self.keep()
        self.assertIsNone(self.box.receipt(), "the transcript does not exist")
        self.box.keep(100.0, self.kept.stamp("x"), None)
        self.assertIsNone(self.box.receipt(), "no transcript is known")
        self.write("here")
        self.box.keep(100.0, "a text with no id", self.transcript)
        self.assertIsNone(self.box.receipt(), "kept by an older version")

    def test_a_HOST_can_give_the_receipt_where_there_is_no_transcript(self):
        """A host of another kind of session has no Claude transcript to show
        the wake in. It names a file, and writes the id there once it has the
        wake safe."""
        receipts = os.path.join(os.path.dirname(self.transcript), "receipts")
        text = self.keep(receipts=receipts)
        self.assertIsNone(self.box.receipt(), "the file is not there yet")
        with open(receipts, "w") as f:
            f.write("0123456789abcdef\n")
        self.assertIsNone(self.box.receipt(), "another wake's id is no answer")
        with open(receipts, "a") as f:
            f.write(text[-17:-1] + "\n")
        self.assertIs(self.box.receipt(), True)
        self.assertIsNone(self.box.settle(100.0))
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(read(self.undelivered), "")

    def test_a_hosts_file_only_ever_ADDS_a_yes(self):
        """Without the id there, the transcript answers as if no file had been
        named: a no stays a no, and a yes a yes."""
        receipts = os.path.join(os.path.dirname(self.transcript), "receipts")
        self.write("before")
        text = self.keep(receipts=receipts)
        self.assertIs(self.box.receipt(), False, "a missing file")
        os.mkdir(receipts)
        self.assertIs(self.box.receipt(), False, "one that cannot be read")
        self.write(text)
        self.assertIs(self.box.receipt(), True)

    def test_it_answers_for_the_request_it_is_ASKED_about(self):
        self.write("before")
        self.write(self.keep(at=100.0))
        self.assertIs(self.box.receipt(100.2), True)
        self.assertIsNone(self.box.receipt(500.0))


class KeepTest(Kept):
    def test_the_record_carries_what_a_new_listener_needs(self):
        self.keep(at=100.0)
        got = self.box.read()
        self.assertEqual((got["blocks"], got["tries"], got["first_at"]),
                         (["#r\n  hello"], 1, 100.0))
        self.keep(at=200.0, tries=2, first_at=100.0, replaces=100.0)
        got = self.box.read()
        self.assertEqual((got["tries"], got["first_at"]), (2, 100.0))

    def test_a_record_that_CANNOT_be_written_leaves_the_one_it_replaces(self):
        self.keep(at=100.0, text="first")
        os.mkdir(self.kept.own_tmp(self.path))      # the write must fail
        self.keep(at=200.0, text="first again", replaces=100.0)
        self.assertEqual(self.box.read()["at"], 100.0)

    def test_CLAIMED_is_said_of_the_request_it_is_given(self):
        self.keep(at=100.0)
        self.assertFalse(self.box.read()["claimed"])
        self.box.claimed(500.0)
        self.assertFalse(self.box.read()["claimed"])
        self.box.claimed(100.0)
        self.assertTrue(self.box.read()["claimed"])
        self.assertIn("hello", self.box.read()["text"])

    def test_a_second_wake_SETS_ASIDE_the_first_when_it_was_claimed(self):
        self.write("before")
        for at in (100.0, 200.0, 300.0):
            self.keep(at=at, text="wake %d" % at)
            self.box.claimed(at)
        self.assertEqual(self.box.read()["at"], 300.0)
        self.assertEqual([r["at"] for _, r in self.box.owed(400.0)],
                         [100.0, 200.0, 300.0], "oldest first")
        self.assertEqual(read(self.undelivered), "")

    def test_a_second_wake_PARKS_the_first_and_parked_ones_accumulate(self):
        self.write("before")
        self.keep(at=100.0, text="first")
        self.keep(at=200.0, text="second")
        self.assertIn("first", read(self.undelivered))
        self.assertIn("second", read(self.path))
        self.assertTrue(self.box.park(200.0))
        self.assertIn("first", read(self.undelivered))
        self.assertIn("second", read(self.undelivered))

    def test_a_first_wake_that_ARRIVED_is_not_parked_by_the_second(self):
        self.write("before")
        self.write(self.keep(at=100.0, text="first"))
        self.keep(at=200.0, text="second")
        self.assertEqual(read(self.undelivered), "")

    def test_a_wake_this_one_REPLACES_is_dropped_not_parked(self):
        self.keep(at=100.0, text="first")
        self.keep(at=200.0, text="first again", replaces=100.0)
        self.assertEqual(read(self.undelivered), "")
        self.assertIn("first again", read(self.path))

    def test_the_files_holding_message_text_are_PRIVATE(self):
        self.keep()
        self.assertEqual(mode(self.path), 0o600)
        self.box.park()
        self.assertEqual(mode(self.undelivered), 0o600)


class SetAsideTest(Kept):
    """#60: no more tries are coming, and the session still has nothing."""

    def aside(self, at=100.0, text="hello", messages=({"seq": 7,
                                                       "from": "bob",
                                                       "audience": "me"},)):
        if not os.path.exists(self.transcript):
            self.write("before")
        text = self.kept.stamp(text)
        self.box.keep(at, text, self.transcript, [self.kept.block(
            "#r\n  hello", "r", "me", messages)])
        self.box.claimed(at)
        self.assertEqual(self.box.settle(at), self.kept.HELD)
        return text

    def test_the_text_STAYS_OWED_in_a_private_file_of_its_own(self):
        self.aside()
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(read(self.undelivered), "")
        (box, record), = self.box.owed(200.0)
        self.assertEqual(self.kept.block_text(record["blocks"][0]),
                         "#r\n  hello")
        self.assertEqual(mode(box.path), 0o600)
        box.drop(100.0)
        self.assertEqual(self.box.owed(200.0), [])
        self.assertEqual(os.listdir(self.dir), [])

    def test_one_that_ARRIVES_LATE_is_owed_no_longer_and_deleted(self):
        text = self.aside()
        self.write(json.dumps({"content": text}))
        self.assertEqual(self.box.owed(200.0), [])
        self.assertEqual(os.listdir(self.dir), [])

    def test_one_NOBODY_CAN_TELL_about_is_kept_and_not_owed(self):
        self.aside()
        os.remove(self.transcript)
        self.assertEqual(self.box.owed(200.0), [])
        self.assertEqual(len(self.box.set_aside()), 1)

    def test_its_messages_are_counted_for_THEIR_room_and_name(self):
        self.aside()
        owed = self.box.owed_messages
        self.assertEqual(owed(200.0, "r", "me"),
                         [{"seq": 7, "from": "bob", "audience": "me"}])
        self.assertEqual(owed(200.0, "other", "me"), [])
        self.assertEqual(owed(200.0, "r", "you"), [])

    def test_a_block_from_an_OLDER_version_is_handed_over_not_counted(self):
        self.write("before")
        self.keep(at=100.0)
        self.box.claimed(100.0)
        self.assertEqual(len(self.box.owed(200.0)), 1)
        self.assertEqual(self.box.owed_messages(200.0, "r", "me"), [])

    def test_two_that_settle_the_same_wake_move_it_ONCE(self):
        self.write("before")
        self.keep(at=100.0)
        self.box.claimed(100.0)
        record = self.box.read()
        self.box.settle(100.0)
        self.assertFalse(self.box._set_aside(record["id"]))
        self.assertEqual(len(self.box.set_aside()), 1)


class SettleTest(Kept):
    def test_a_text_that_ARRIVED_is_deleted_and_nothing_is_parked(self):
        self.write("before")
        self.write(self.keep())
        self.assertFalse(self.box.settle(100.0))
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(read(self.undelivered), "")

    def test_one_that_did_not_or_that_nobody_can_tell_is_PARKED(self):
        for name in ("absent", "no transcript"):
            with self.subTest(name):
                if name == "absent":
                    self.write("before", "w")
                else:
                    os.remove(self.transcript)
                self.keep(text=name)
                self.assertTrue(self.box.settle(100.0))
                self.assertFalse(os.path.exists(self.path))
                self.assertIn(name, read(self.undelivered))

    def test_ANOTHER_requests_wake_is_left_alone(self):
        self.keep(at=100.0)
        self.assertFalse(self.box.settle(500.0))
        self.box.drop(500.0)
        self.assertIn("hello", read(self.path))

    def test_a_text_that_CANNOT_BE_SAVED_is_put_back(self):
        self.keep()
        self.box.save = lambda text: False
        self.assertFalse(self.box.park(100.0))
        self.assertIn("hello", read(self.path))

    def test_an_UNREADABLE_record_is_removed_and_parks_nothing(self):
        os.makedirs(self.dir)
        for content in ("{not json", "[]", "{}"):
            with self.subTest(content):
                with open(self.path, "w") as f:
                    f.write(content)
                self.assertFalse(self.box.settle())
                self.assertFalse(os.path.exists(self.path))
                self.assertEqual(read(self.undelivered), "")

    def test_nothing_kept_is_nothing_to_settle(self):
        self.assertFalse(self.box.settle())
        self.assertFalse(os.path.exists(self.undelivered))


class NoteTest(Kept):
    def setUp(self):
        super().setUp()
        self.note = self.kept.RewakeNote(os.path.join(self.dir, "wake.rewake"))

    def test_HAND_marks_only_the_request_it_is_given(self):
        self.note.write(100.0, pid=7)
        self.note.hand(500.0)
        self.assertNotIn("handed", self.note.read())
        self.note.hand(100.1)
        self.assertEqual(self.note.read(),
                         {"at": 100.0, "pid": 7, "handed": True})

    def test_CLEAR_removes_only_the_request_it_is_given(self):
        self.note.write(100.0)
        self.note.clear(500.0)
        self.assertTrue(self.note.is_for(100.0))
        self.note.clear(100.1)
        self.assertIsNone(self.note.read())

    def test_an_unreadable_note_is_none_and_can_be_cleared(self):
        os.makedirs(self.dir)
        for content in ("{not json", "[]", '{"at": "soon"}'):
            with self.subTest(content):
                with open(self.note.path, "w") as f:
                    f.write(content)
                self.assertIsNone(self.note.read())
                self.assertFalse(self.note.is_for(0))
        self.note.clear()
        self.assertFalse(os.path.exists(self.note.path))


class HeldWakeTest(HookTestCase):
    """The delivery hook hands over a wake the transcript never showed."""

    script = "llm-chat-deliver"
    SESSION = "sess-a"

    def setUp(self):
        super().setUp()
        self.state = os.path.join(self.project, ".llm_chat", "sessions",
                                  self.SESSION)
        os.makedirs(self.state)
        self.transcript = os.path.join(self.project, "t.jsonl")
        with open(self.transcript, "w") as f:
            f.write("{}\n")
        self.owed, self.note = self.mod.owed_wake(self.SESSION)

    def held(self, age=60, blocks=("#room\n  [bob] held one",),
             claimed=True):
        at = time.time() - age
        self.note.write(at)
        text = self.mod.kept.stamp("\n".join(
            self.mod.kept.block_text(b) for b in blocks) or "old")
        self.owed.keep(at, text, self.transcript, blocks)
        if claimed:
            self.owed.claimed(at)
        return text

    def hook(self, event="PostToolUse"):
        out, stdin = io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(json.dumps(
            {"session_id": self.SESSION, "hook_event_name": event}))
        try:
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                self.mod.main()
        finally:
            sys.stdin = stdin
        return out.getvalue()

    def test_a_tool_call_hands_it_over_ONCE(self):
        self.held()
        out = self.hook()
        self.assertIn("[bob] held one", out)
        self.assertIn("had not arrived", out)
        self.assertIn("they may come again", out.replace("\\n", " "))
        self.assertIsNone(self.owed.read())
        self.assertTrue(self.note.read().get("handed"),
                        "the listener must not post it again")
        self.assertEqual(read(self.owed.undelivered), "")
        self.assertNotIn("held one", self.hook())

    def test_one_that_ARRIVED_is_not_repeated(self):
        text = self.held()
        with open(self.transcript, "a") as f:
            f.write(json.dumps({"content": text}) + "\n")
        self.assertNotIn("held one", self.hook())
        self.assertIsNotNone(self.owed.read(), "the listener settles it")

    def test_one_JUST_POSTED_is_given_its_time(self):
        self.held(age=1)
        self.assertNotIn("held one", self.hook())
        self.assertIsNotNone(self.owed.read())

    def test_with_NO_TRANSCRIPT_nothing_is_claimed_to_be_missing(self):
        self.held()
        os.remove(self.transcript)
        self.assertNotIn("held one", self.hook())
        self.assertIsNotNone(self.owed.read())

    def test_a_RELOAD_is_no_turn_and_hands_over_nothing(self):
        self.held()
        self.assertNotIn("held one", self.hook("SessionStart"))
        self.assertIsNotNone(self.owed.read())

    def test_one_never_CLAIMED_is_still_the_servers_to_deliver(self):
        """The listener died inside its post. A peek finds the messages, and
        this copy would show them a second time."""
        self.held(claimed=False)
        self.assertNotIn("held one", self.hook())
        self.assertIsNotNone(self.owed.read())

    def test_a_record_with_no_blocks_is_left_for_the_listener(self):
        self.held(blocks=())
        self.assertEqual(self.hook(), "")
        self.assertIsNotNone(self.owed.read())

    def test_the_ones_SET_ASIDE_come_too_oldest_first(self):
        for n, age in enumerate((300, 200, 100)):
            self.held(age=age, blocks=("#room\n  [bob] number %d" % n,))
        self.assertEqual(len(self.owed.set_aside()), 2)
        out = self.hook()
        places = [out.find("number %d" % n) for n in range(3)]
        self.assertEqual(places, sorted(places))
        self.assertNotIn(-1, places)
        self.assertIn("up to 300 s ago", out)
        self.assertEqual(self.owed.owed(time.time()), [])
        self.assertEqual(self.hook(), "")

    def test_a_long_backlog_comes_FIFTEEN_messages_at_a_time(self):
        """A wake is never split, and one always goes."""
        many = [{"seq": n} for n in range(10)]
        for n, age in enumerate((400, 300, 200)):
            self.held(age=age, blocks=(self.mod.kept.block(
                "number %d" % n, "room", "me", many * (3 if n == 1 else 1)),))
        for n, left in ((0, "2 more held wake(s)"), (1, "1 more held wake(s)"),
                        (2, None)):
            out = self.hook()
            self.assertEqual([m for m in range(3) if "number %d" % m in out],
                             [n])
            if left:
                self.assertIn(left, out)
            else:
                self.assertNotIn("more held", out)

    def test_a_busy_call_says_the_text_is_KEPT(self):
        self.held()
        with open(os.path.join(self.state, "wake.missed"), "w") as f:
            json.dump({"at": int(time.time()), "requested_at": 1, "tries": 3,
                       "max_tries": 3, "gave_up": True, "held": True}, f)
        with self.mod.claim.handover(self.state, 0):
            out = self.hook()
        self.assertIn("your next tool call hands them over", out)

    def test_while_the_listener_is_AT_WORK_it_leaves_it(self):
        self.held()
        with self.mod.claim.handover(self.state, 0):
            self.assertNotIn("held one", self.hook())
        self.assertIsNotNone(self.owed.read())
        self.assertIn("held one", self.hook())

    def test_one_the_listener_settled_meanwhile_is_not_handed_over(self):
        self.held()
        real = self.mod.claim.handover

        def settled_first(*a):
            self.owed.park()
            return real(*a)
        self.mod.claim.handover = settled_first
        try:
            self.assertEqual(self.hook(), "")
        finally:
            self.mod.claim.handover = real
        self.assertIn("held one", read(self.owed.undelivered))

    def test_the_missed_wake_notice_says_the_text_is_HERE(self):
        self.held()
        with open(os.path.join(self.state, "wake.missed"), "w") as f:
            json.dump({"at": int(time.time()), "requested_at": 1, "tries": 1,
                       "max_tries": 3, "gave_up": False}, f)
        out = self.hook()
        self.assertIn("NEVER LANDED", out)
        self.assertIn("Its messages are above", out)
        self.assertNotIn("1 of 3", out)


if __name__ == "__main__":
    unittest.main()
