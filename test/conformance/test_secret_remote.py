"""A secret to another machine: its key from the hub, pinned on first use.

Two machines in the sandbox (bridges.py): `acme` and `bob`, each with its own
copy, store and fake server, bridged through one fake hub. They share the
sandbox's file-backed `security`, so bob's key lives in its own item. `secret
key` runs first on each, through machine_key().

A bridge reads the hub's keys when it starts (README: it publishes this
machine's key "within 30 seconds"), so bob's bridge starts first and acme's
after bob's key is on the hub; a key swapped on the hub reaches acme when its
bridge starts again.
"""
import time

from .bridges import HUB_ROOM, HubCase
from .fakehub import SECRET
from .harness import proves

ARMOR = "-----BEGIN AGE ENCRYPTED FILE-----"
VALUE = "acme-token-1"


class RemoteSecretTest(HubCase):
    def setUp(self):
        super().setUp()
        self.install_security({"llm-chat-hub": SECRET})
        self.b = self.machine("bob")
        self.machine_key()
        self.bob_public = self.machine_key("--item", "bob-age-key",
                                           cli=self.b.cli)
        self.fake = self.hub()
        self.bridged(self.fake, machine=self.b, namespace="bob")
        self.b.ok("join", HUB_ROOM, agent="owner")
        self.wait(lambda: (self.fake.keys.get("bob") or {}).get("age")
                  == self.bob_public, "bob's key on the hub")
        self.leash = self.bridged(self.fake)
        self.wait_member(self.a, "bob.owner")

    def send(self, value=VALUE):
        return self.a.cli("say", HUB_ROOM, "--secret", "--to", "bob.owner",
                          stdin=value + "\n")

    def sent(self):
        return [m for m in self.a.transcript(HUB_ROOM)
                if ARMOR in (m.get("text") or "")]

    def locked_to(self):
        return [c["argv"][c["argv"].index("-r") + 1]
                for c in self.tool_calls("age") if "--armor" in c["argv"]]

    @proves("SECRET-002", "SECRET-003", "SECRET-004")
    def test_a_secret_to_another_machine_opens_only_there(self):
        said = self.send()
        self.assertEqual(said.code, 0, said)
        self.assertEqual(self.locked_to(), [self.bob_public])
        self.assertIn(self.bob_public, said.both, "the pinned key is not "
                      "printed for comparing")
        with open(self.a.store + "/known-keys.json") as f:
            self.assertIn(self.bob_public, f.read())
        # it reaches bob through the hub, and opens into bob's Keychain
        def on_bob():
            found = [m for m in self.b.transcript(HUB_ROOM, agent="owner")
                     if ARMOR in (m.get("text") or "")]
            return found and found[-1]
        message = self.wait(on_bob, "the secret on machine bob")
        opened = self.b.cli("secret", "open", HUB_ROOM, str(message["seq"]),
                            "--keychain", "bob-api", agent="owner")
        self.assertEqual(opened.code, 0, opened)
        self.assertEqual(self.keychain().get("bob-api"), VALUE.encode())

    @proves("SECRET-004")
    def test_a_changed_key_is_refused_until_trusted(self):
        self.assertEqual(self.send().code, 0)
        count = len(self.sent())
        _, swapped = self.toy_identity()
        self.fake.keys["bob"] = {"age": swapped, "set_at": int(time.time())}
        self.leash.kill()
        self.start_hub(self.a)
        # refused before the secret is asked for: an empty input shows it
        self.wait(lambda: "secret trust" in self.a.cli(
            "say", HUB_ROOM, "--secret", "--to", "bob.owner", stdin="").err,
                  "acme refusing bob's changed key")
        refused = self.send()
        self.assertNotEqual(refused.code, 0, refused)
        self.assertEqual(len(self.sent()), count)
        self.assertNotIn(swapped, self.locked_to())
        trusted = self.a.cli("secret", "trust", "bob", agent=None)
        self.assertEqual(trusted.code, 0, trusted)
        self.assertEqual(self.send().code, 0)
        self.assertEqual(self.locked_to()[-1], swapped)
        self.assertEqual(len(self.sent()), count + 1)
