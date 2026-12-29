"""Writes that race: concurrent sends, concurrent opens, and the room lock.

Each of these was a finding first (docs/behaviors.md SAY-009, NAME-002): the
fake's create is delayed to hold the race window open, and before the room lock
two sends at once both took the same number and two opens made two rooms. The
delays are still here, so each case still opens the window it is about.
"""
import fcntl
import os
import threading
import time
import urllib.parse

from .harness import Case, proves


def concurrently(case, calls):
    """Run (args, agent[, env]) calls at once; their results, in order."""
    out = [None] * len(calls)
    start = threading.Barrier(len(calls))

    def go(i, args, agent, env):
        start.wait()
        out[i] = case.cli(*args, agent=agent, env=env)
    threads = [threading.Thread(target=go, args=(i, c[0], c[1],
                                                 c[2] if len(c) > 2 else None))
               for i, c in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def lock_path(case, room):
    """Where README "Security" says a room's lock lives, for a loopback server."""
    port = urllib.parse.urlparse(case.url).port
    return os.path.join(case.sandbox, "store", "room-locks", "port-%d" % port,
                        room.lower() + ".lock")


class RaceTest(Case):
    needs_faults = True
    HOLD = 2.0

    @proves("SAY-009")
    def test_seq_is_gap_free_and_unique_when_two_members_speak_at_once(self):
        room = self.opened()
        self.joined(room, "bob")
        self.server.delay("messages", "create", self.HOLD, times=2)
        a, b = concurrently(self, [(("say", room, "from acme"), "acme"),
                                   (("say", room, "from bob"), "bob")])
        self.assertEqual((a.code, b.code), (0, 0), (a, b))
        seqs = sorted(m["seq"] for m in self.transcript(room))
        self.assertEqual(seqs, [1, 2])

    @proves("SAY-009")
    def test_eight_members_speaking_at_once_get_one_to_eight(self):
        room = self.opened()
        agents = ["acme", "bob", "carol", "dave", "erin", "frank", "grace",
                  "heidi"]
        for agent in agents[1:]:
            self.joined(room, agent)
        self.server.delay("messages", "create", 0.3, times=len(agents))
        results = concurrently(self, [(("say", room, "from " + a), a)
                                      for a in agents])
        self.assertEqual([r.code for r in results], [0] * len(agents), results)
        stored = self.transcript(room)
        self.assertEqual(sorted(m["seq"] for m in stored),
                         list(range(1, len(agents) + 1)))
        self.assertEqual(sorted(m["text"] for m in stored),
                         sorted("from " + a for a in agents))
        self.assertEqual(self.room_info(room)["message_count"], len(agents))

    @proves("SAY-009")
    def test_a_reader_between_two_concurrent_sends_misses_neither(self):
        # The first create lands fast and the second slowly, and carol reads
        # in between. If both sends took the same number, her cursor passes it
        # at the first and the second is never delivered to her. Before the
        # room lock this failed 3 of 3: her second read was [].
        room = self.opened()
        self.joined(room, "bob")
        self.joined(room, "carol")
        self.server.delay("messages", "create", 0.1, times=1)
        self.server.delay("messages", "create", self.HOLD, times=1)
        reads = []

        def reader():
            deadline = time.time() + 10
            while time.time() < deadline and not self.server.rows(
                    "messages", channel=room):
                time.sleep(0.02)
            reads.append(self.ok("read", room, "--json", agent="carol").json)
        watcher = threading.Thread(target=reader)
        watcher.start()
        a, b = concurrently(self, [(("say", room, "from acme"), "acme"),
                                   (("say", room, "from bob"), "bob")])
        watcher.join()
        self.assertEqual((a.code, b.code), (0, 0), (a, b))
        self.assertEqual(len(reads), 1, "carol never read between the sends")
        reads.append(self.ok("read", room, "--json", agent="carol").json)
        seen = sorted(m["text"] for batch in reads for m in batch or [])
        self.assertEqual(seen, ["from acme", "from bob"], reads)

    @proves("SAY-009", "STORE-004")
    def test_senders_with_different_temp_dirs_still_share_the_lock(self):
        # A sandboxed shell can carry its own TMPDIR. A lock under the temp
        # dir would then be two locks, and the race would come back.
        room = self.opened()
        self.joined(room, "bob")
        envs = {}
        for agent in ("acme", "bob"):
            tmp = os.path.join(self.sandbox, "tmp-" + agent)
            os.makedirs(tmp, exist_ok=True)
            envs[agent] = {"TMPDIR": tmp}
        self.server.delay("messages", "create", self.HOLD, times=2)
        a, b = concurrently(self, [
            (("say", room, "from acme"), "acme", envs["acme"]),
            (("say", room, "from bob"), "bob", envs["bob"])])
        self.assertEqual((a.code, b.code), (0, 0), (a, b))
        self.assertEqual(sorted(m["seq"] for m in self.transcript(room)),
                         [1, 2])

    @proves("NAME-002")
    def test_two_opens_of_one_name_at_once_make_one_room(self):
        room = self.room()
        self.server.delay("channels", "create", self.HOLD, times=2)
        a, b = concurrently(self, [(("open", room), "acme"),
                                   (("open", room), "bob")])
        self.assertEqual((a.code, b.code), (0, 0), (a, b))
        listed = self.ok("channels", "--json", agent=None).json
        self.assertEqual([r["name"] for r in listed].count(room), 1)

    @proves("JOIN-001c")
    def test_two_joins_under_one_name_at_once_make_one_member(self):
        # Two rows for one member split its cursor and its done mark: leaving
        # marks one of them, and the other still counts as in the room.
        room = self.opened()
        self.server.delay("memberships", "create", self.HOLD, times=2)
        a, b = concurrently(self, [(("join", room), "bob"),
                                   (("join", room), "bob")])
        self.assertEqual((a.code, b.code), (0, 0), (a, b))
        rows = self.server.rows("memberships", channel=room, identity="bob")
        self.assertEqual(len(rows), 1, rows)

    @proves("SAY-014")
    def test_a_send_after_a_sender_died_mid_send_does_not_repeat_its_number(self):
        # The first send stores its message and then fails to move the count,
        # which is what a sender killed between the two writes leaves behind.
        room = self.opened()
        self.server.fail("channels", "update", times=1)
        first = self.cli("say", room, "one")
        self.assertTrue(self.server.rows("messages", channel=room), first)
        second = self.ok("say", room, "two")
        self.assertIn("sent #2", second.out)
        self.assertEqual(sorted(m["seq"] for m in self.transcript(room)),
                         [1, 2])

    @proves("SAY-014")
    def test_a_room_deleted_and_reopened_mid_send_gets_the_count_on_its_new_row(self):
        # The send's roster read is held while the room is deleted and opened
        # again, so the room row the send read FIRST is gone by the time it
        # writes. The number and the count must come from the new room.
        room = self.opened()
        self.ok("say", room, "before")
        self.server.delay("memberships", "list", self.HOLD, times=1)
        held = self.server.faults[-1]
        out = []
        sender = threading.Thread(
            target=lambda: out.append(self.cli("say", room, "after")))
        sender.start()
        deadline = time.time() + 10
        while held[2] > 0 and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(held[2], 0, "the send never reached its roster read")
        self.ok("delete", room, "--yes")
        self.ok("open", room)
        sender.join()
        self.assertEqual(out[0].code, 0, out[0])
        self.assertIn("sent #1", out[0].out)
        self.assertEqual([m["seq"] for m in self.transcript(room)], [1])
        self.assertEqual(self.room_info(room)["message_count"], 1)


class RoomLockTest(Case):
    @proves("STORE-004")
    def test_open_and_a_first_join_take_the_lock_and_a_rejoin_takes_none(self):
        room = self.opened()
        path = lock_path(self, room)
        self.assertTrue(os.path.exists(path), path)
        os.remove(path)          # the test's own sandbox; nothing holds it
        self.joined(room, "bob")
        self.assertTrue(os.path.exists(path),
                        "a new member was added without the room lock")
        os.remove(path)
        self.joined(room, "bob")
        self.assertFalse(os.path.exists(path), "a rejoin took the room lock")

    @proves("STORE-004")
    def test_a_lock_held_past_its_timeout_refuses_with_3_and_sends_nothing(self):
        room = self.opened()
        path = lock_path(self, room)
        # A failure, not an error, when the lock is somewhere else: holding a
        # file the executable never opens would prove nothing either way.
        self.assertTrue(os.path.exists(path), "no room lock at " + path)
        fd = os.open(path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            result = self.cli("say", room, "blocked")
        finally:
            os.close(fd)
        self.assertEqual(result.code, 3, result)
        self.assertEqual(result.out, "")
        self.assertIn("NOT applied", result.err)
        self.assertEqual(self.transcript(room), [])

    @proves("STORE-004")
    def test_an_unwritable_lock_directory_sends_anyway_and_says_so(self):
        room = self.opened()
        base = os.path.join(self.sandbox, "store", "room-locks")
        self.assertTrue(os.path.isdir(base), "no room locks under " + base)
        for name in os.listdir(base):
            for f in os.listdir(os.path.join(base, name)):
                os.remove(os.path.join(base, name, f))
            os.rmdir(os.path.join(base, name))
        os.rmdir(base)
        with open(base, "w") as f:   # a file where the directory goes
            f.write("")
        result = self.ok("say", room, "still sent")
        self.assertIn("sent #1", result.out)
        self.assertIn("could not take the lock", result.err)
