"""The doorbell as two programs on one machine share it: where it is, what it
is called, and what is written to it.

Two copies of llm_chat, or two implementations, meet here without talking to
each other first. So these cases hold one end of the socket themselves, and
judge the executable at the other.
"""
import hashlib
import json
import os
import socket
import time

from .harness import proves
from .host import DEADLINE, HostCase


def bell_dir(tmp, server):
    """The documented directory: the temp dir, and a hash of the server."""
    key = server.strip().rstrip("/").lower()
    return os.path.join(tmp, "llm_chat-doorbells-%s"
                        % hashlib.sha256(key.encode()).hexdigest()[:10])


def bell_path(tmp, server, room, name):
    """The documented path of one member's bell in one room."""
    plain = "%s__%s.sock" % (room, name)
    path = os.path.join(bell_dir(tmp, server), plain)
    if len(path.encode()) <= 103:
        return path
    return os.path.join(bell_dir(tmp, server), "h-%s.sock"
                        % hashlib.sha256(plain.encode()).hexdigest()[:16])


class DoorbellCase(HostCase):
    def bell(self, room, name="bob"):
        return bell_path(os.path.join(self.sandbox, "tmp"), self.url, room,
                         name)

    def elsewhere(self):
        """The environment of a sender who cannot see these doorbells."""
        path = os.path.join(self.sandbox, "elsewhere")
        os.makedirs(path, exist_ok=True)
        return {"TMPDIR": path}

    def write(self, room, data):
        """Connect to bob's bell as another program would, and write `data`."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(DEADLINE)
            conn.connect(self.bell(room))
            if data:
                conn.sendall(data)

    def hold(self, room, name="bob"):
        """Hold `name`'s bell in `room`, as another program's listener."""
        path = self.bell(room, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        bell = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(bell.close)
        bell.bind(path)
        bell.listen(8)
        bell.settimeout(DEADLINE)
        return bell

    def heard(self, bell):
        """The bytes the next caller of `bell` writes."""
        try:
            conn, _ = bell.accept()
        except socket.timeout:
            self.fail("nobody rang the bell")
        with conn:
            conn.settimeout(DEADLINE)
            data = b""
            while True:
                more = conn.recv(64)
                if not more:
                    return data
                data += more


class WhereTheBellIsTest(DoorbellCase):
    rows_judged = ("WAKE-003c",)

    @proves("WAKE-003c")
    def test_a_listener_binds_the_documented_path(self):
        room = self.opened()
        self.host("bob", room).armed()
        self.assertEqual(os.listdir(bell_dir(
            os.path.join(self.sandbox, "tmp"), self.url)),
            ["%s__bob.sock" % room])
        self.assertTrue(os.path.exists(self.bell(room)), self.bell(room))

    @proves("WAKE-003c")
    def test_a_name_too_long_is_hashed_as_documented(self):
        room = self.opened(room="acme-" + "x" * 59)
        self.host("bob", room).armed()
        self.assertRegex(self.bell(room), r"/h-[0-9a-f]{16}\.sock$")
        self.assertTrue(os.path.exists(self.bell(room)), self.bell(room))

    @proves("WAKE-003c")
    def test_a_trailing_slash_or_a_capital_is_the_same_server(self):
        room = self.opened()
        self.joined(room, "bob")
        bell = self.hold(room)
        self.ok("say", room, "same place", "--to", "bob",
                server=self.url.replace("localhost", "LocalHost") + "/")
        self.assertEqual(self.heard(bell), b"1")


class WhatIsWrittenTest(DoorbellCase):
    rows_judged = ("WAKE-003d",)

    @proves("WAKE-003d")
    def test_say_writes_1_to_any_program_holding_the_bell(self):
        room = self.opened()
        self.joined(room, "bob")
        bell = self.hold(room)
        self.assert_rang(self.say(room, "hello", "--to", "bob"), "bob")
        self.assertEqual(self.heard(bell), b"1")

    @proves("WAKE-003d")
    def test_joining_or_leaving_writes_r_to_the_bells_held_before(self):
        room = self.opened()
        other = self.opened(room=self.room("other"))
        self.joined(room, "bob")
        bell = self.hold(room)
        self.joined(other, "bob")
        self.assertEqual(self.heard(bell), b"r")
        self.ok("leave", other, agent="bob")
        self.assertEqual(self.heard(bell), b"r")

    @proves("WAKE-003d")
    def test_nothing_written_wakes_nobody_and_a_byte_does(self):
        room = self.opened()
        bob = self.host("bob", room)
        bob.armed()
        self.ok("say", room, "quiet one", "--to", "bob", env=self.elsewhere())
        self.write(room, b"")
        time.sleep(1.5)
        self.assertEqual(bob.inbox.posts, [], "a probe woke the session")
        self.write(room, b"1")
        self.assertIn("quiet one", self.wake_of(bob))

    @proves("WAKE-003d")
    def test_r_makes_a_listener_read_its_rooms_again(self):
        room = self.opened()
        other = self.opened(room=self.room("other"))
        bob = self.host("bob", room)
        bob.armed()
        bob.ok("join", other, env=self.elsewhere())
        self.assertFalse(os.path.exists(self.bell(other)))
        self.write(room, b"r")
        deadline = time.time() + DEADLINE
        while time.time() < deadline and not os.path.exists(self.bell(other)):
            time.sleep(0.05)
        self.assertTrue(os.path.exists(self.bell(other)),
                        "no bell for the room joined meanwhile")
        self.assertEqual(bob.inbox.posts, [])


class RestrictionsFileTest(HostCase):
    """The other file two programs share: both must hold to one limit."""

    rows_judged = ("RESTR-003",)

    def path(self):
        return os.path.join(self.sandbox, "store", "restrictions.json")

    @proves("RESTR-003")
    def test_the_file_maps_each_real_path_to_its_rooms(self):
        room = self.opened()
        self.ok("restrict", "--project", self.project("acme"), "--rooms", room,
                agent="bob")
        with open(self.path()) as f:
            self.assertEqual(json.load(f), {
                os.path.realpath(self.project("acme")): [room]})

    @proves("RESTR-003")
    def test_a_limit_another_program_wrote_is_held(self):
        room = self.opened()
        gone = os.path.join(self.sandbox, "projects", "gone")
        with open(self.path(), "w") as f:
            json.dump({os.path.realpath(self.project("acme")): [room],
                       gone: ["nowhere"]}, f)
        self.ok("say", room, "still mine")
        refused = self.cli("open", self.room("other"))
        self.assertEqual(refused.code, 1, refused)
        self.assertIn("is restricted to", refused.both)

    @proves("RESTR-003b")
    def test_a_damaged_file_lifts_nothing_and_is_not_replaced(self):
        room = self.opened()
        for torn in ('{"/projects/acme": ["room"', "[]"):
            with self.subTest(torn=torn):
                with open(self.path(), "w") as f:
                    f.write(torn)
                for args in (("say", room, "hello"),
                             ("restrict", "--project", self.project("bob"),
                              "--rooms", room)):
                    refused = self.cli(*args)
                    self.assertEqual(refused.code, 1, refused)
                    self.assertIn(self.path(), refused.both)
                self.ok("read", room, "--all", "--peek")
                with open(self.path()) as f:
                    self.assertEqual(f.read(), torn)
