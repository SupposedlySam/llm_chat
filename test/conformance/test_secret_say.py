"""`say --secret`: locked to a machine's key, refused before anything is sent.

A bare name locks to this machine's own key, which needs no bridge; the remote
cases are in test_secret_remote.py. The Keychain and age are the sandbox's
(harness.py), and `secret key` runs first in every case.
"""
from .harness import Case, proves

ARMOR = "-----BEGIN AGE ENCRYPTED FILE-----"


class SecretSayTest(Case):
    def setUp(self):
        super().setUp()
        self.public = self.machine_key()
        self.room_ = self.opened()
        self.joined(self.room_, "bob")

    def count(self):
        return len(self.transcript(self.room_))

    @proves("SECRET-002")
    def test_a_secret_from_stdin_is_locked_to_the_key(self):
        said = self.ok("say", self.room_, "--secret", "--to", "bob",
                       stdin="acme-token-1\n")
        text = self.transcript(self.room_)[-1]["text"]
        self.assertIn(ARMOR, text)
        self.assertNotIn("acme-token-1", text)
        self.assertNotIn("acme-token-1", said.both)
        locks = [c["argv"] for c in self.tool_calls("age")
                 if "--armor" in c["argv"]]
        self.assertEqual(len(locks), 1, self.tool_calls("age"))
        self.assertIn(self.public, locks[0])
        for call in self.tool_calls():
            self.assertNotIn("acme-token-1", repr(call), call)

    @proves("SECRET-002")
    def test_refusals_send_nothing(self):
        before = self.count()
        for flags, stdin in (
                (("acme-token-1", "--secret", "--to", "bob"), "x\n"),
                (("--secret", "--to-all"), "x\n"),
                (("--secret", "--to-none"), "x\n"),
                (("--secret",), "x\n"),
                (("--secret", "--to", "bob", "--file", self.tools_log), None),
                (("--secret", "--to", "bob"), "a" * 1801),
                (("--secret", "--to", "bob"), "")):
            said = self.cli("say", self.room_, *flags, stdin=stdin)
            self.assertNotEqual(said.code, 0, (flags, said))
        self.assertEqual(self.count(), before)
        self.assertEqual([c for c in self.tool_calls("age")
                          if "--armor" in c["argv"]], [])

    @proves("SECRET-002")
    def test_1800_bytes_and_file_dash_are_accepted(self):
        self.ok("say", self.room_, "--secret", "--to", "bob", "--file", "-",
                stdin="é" * 900)
        self.assertIn(ARMOR, self.transcript(self.room_)[-1]["text"])
