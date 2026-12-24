"""`secret open`: into the Keychain, printing only the byte count.

The Keychain and age are the sandbox's (harness.py), and `secret key` runs
first in every case.
"""
import os

from .harness import Case, proves

VALUE = "acme-token-1"


class SecretOpenTest(Case):
    def setUp(self):
        super().setUp()
        self.public = self.machine_key()
        self.room_ = self.opened()
        self.joined(self.room_, "bob")
        self.ok("say", self.room_, "--secret", "--to", "bob",
                stdin=VALUE + "\n")
        self.seq = str(self.transcript(self.room_)[-1]["seq"])

    def open(self, *flags, seq=None):
        return self.cli("secret", "open", self.room_, seq or self.seq, *flags,
                        agent="bob")

    @proves("SECRET-003")
    def test_open_stores_the_value_and_prints_only_its_size(self):
        said = self.open("--keychain", "acme-api")
        self.assertEqual(said.code, 0, said)
        self.assertEqual(self.keychain().get("acme-api"), VALUE.encode())
        self.assertNotIn(VALUE, said.both)
        self.assertRegex(said.out, r"\b%d\b" % len(VALUE))
        for call in self.tool_calls():
            self.assertNotIn(VALUE, repr(call["argv"]), call)

    @proves("SECRET-003")
    def test_an_existing_item_needs_replace(self):
        self.install_security({"acme-api": "old",
                               "llm-chat-age-key": self.identity()})
        said = self.open("--keychain", "acme-api")
        self.assertNotEqual(said.code, 0, said)
        self.assertEqual(self.keychain()["acme-api"], b"old")
        said = self.open("--keychain", "acme-api", "--replace")
        self.assertEqual(said.code, 0, said)
        self.assertEqual(self.keychain()["acme-api"], VALUE.encode())

    @proves("SECRET-003")
    def test_a_message_for_another_machine_stores_nothing(self):
        _, elsewhere = self.toy_identity()
        armor = self.toy_lock("bob-token", elsewhere)
        self.ok("say", self.room_, "--file", "-", stdin=armor)
        seq = str(self.transcript(self.room_)[-1]["seq"])
        held = self.keychain()
        said = self.open("--keychain", "bob-api", seq=seq)
        self.assertNotEqual(said.code, 0, said)
        self.assertNotIn("bob-token", said.both)
        self.assertEqual(self.keychain(), held)

    @proves("SECRET-003")
    def test_file_opens_a_saved_message(self):
        text = self.transcript(self.room_)[-1]["text"]
        saved = os.path.join(self.sandbox, "saved.txt")
        with open(saved, "w") as f:
            f.write(text)
        said = self.cli("secret", "open", "--file", saved, "--keychain",
                        "acme-api", agent="bob")
        self.assertEqual(said.code, 0, said)
        self.assertEqual(self.keychain().get("acme-api"), VALUE.encode())
        said = self.cli("secret", "open", "--file", "-", "--keychain",
                        "acme-api2", agent="bob", stdin=text)
        self.assertEqual(said.code, 0, said)
        self.assertEqual(self.keychain().get("acme-api2"), VALUE.encode())

    def identity(self):
        return self.keychain()["llm-chat-age-key"].decode()
