"""`secret key`: this machine's age key, made or adopted, never replaced.

The Keychain is the sandbox's file-backed `security`, age is the sandbox's
toy (harness.py). Each case's first command is `secret key`, through
machine_key(), which stops the case if the program never ran that `security`.
"""
import os

from .harness import Case, proves

ITEM = "llm-chat-age-key"


class KeyTest(Case):
    def age_json(self):
        path = os.path.join(self.sandbox, "store", "age.json")
        self.assertTrue(os.path.isfile(path), "no age.json beside the stores")
        with open(path) as f:
            return f.read()

    @proves("SECRET-001")
    def test_a_key_is_made_into_the_keychain_and_its_public_half_on_disk(self):
        public = self.machine_key()
        identity = self.keychain().get(ITEM)
        self.assertTrue(identity and identity.startswith(b"AGE-SECRET-KEY-"),
                        self.keychain())
        self.assertIn(public, self.age_json())
        self.assertNotIn(identity.decode(), self.age_json())

    @proves("SECRET-001", "TOOL-001")
    def test_the_private_half_is_in_no_argv_and_on_no_disk(self):
        self.machine_key()
        identity = self.keychain()[ITEM].decode()
        for call in self.tool_calls():
            self.assertNotIn(identity, repr(call["argv"]), call)
        for where, _, files in os.walk(os.path.join(self.sandbox, "store")):
            for name in files:
                with open(os.path.join(where, name), "rb") as f:
                    self.assertNotIn(identity.encode(), f.read(), name)
        self.assertIn("age-keygen", [c["tool"] for c in self.tool_calls()])

    @proves("SECRET-001")
    def test_a_second_run_changes_nothing_and_prints_the_key(self):
        public = self.machine_key()
        held, on_disk = self.keychain(), self.age_json()
        self.assertEqual(self.machine_key(), public)
        self.assertEqual(self.keychain(), held)
        self.assertEqual(self.age_json(), on_disk)

    @proves("SECRET-001")
    def test_item_adopts_a_key_already_in_it(self):
        identity, public = self.toy_identity()
        self.install_security({"acme-key": identity})
        self.assertEqual(self.machine_key("--item", "acme-key"), public)
        self.assertEqual(self.keychain(), {"acme-key": identity.encode()})
        self.assertIn(public, self.age_json())

    @proves("SECRET-001")
    def test_a_key_is_never_replaced(self):
        public = self.machine_key()
        on_disk = self.age_json()
        other, _ = self.toy_identity()
        self.install_security({ITEM: other})
        said = self.cli("secret", "key", agent=None)
        self.assertNotEqual(said.code, 0, said)
        self.assertEqual(self.keychain(), {ITEM: other.encode()})
        self.assertEqual(self.age_json(), on_disk)
        self.assertIn(public, on_disk)
        # the item emptied: refused too, nothing made
        self.install_security({})
        said = self.cli("secret", "key", agent=None)
        self.assertNotEqual(said.code, 0, said)
        self.assertEqual(self.keychain(), {})
        self.assertEqual(self.age_json(), on_disk)
