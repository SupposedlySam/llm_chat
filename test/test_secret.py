"""Secret handoff: `secret key`, `say --secret`, `secret open`, `secret trust`.

Each type is tested through fakes at its own boundary: a runner standing in
for `security` and `age`, a dict for the Keychain, a fake Age for the flows
above it, and the suite's FakeServer for the room. One test runs the real
`age` binary, and is skipped where it is not installed.

NO SECRET IS EVER PRINTED, so the assertions are about where bytes went: into
the Keychain, through a pipe, never into argv, a message or stdout.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import FakeServer, load  # noqa: E402

cli = load("llm_chat")

# Valid by the format alone; they open nothing.
KEY_A = "age1" + "q" * 58
KEY_B = "age1" + "p" * 58
KEY_C = "age1" + "z" * 58
ID_A = "AGE-SECRET-KEY-1" + "A" * 58
ID_B = "AGE-SECRET-KEY-1" + "B" * 58
PUBLIC_OF = {ID_A: KEY_A, ID_B: KEY_B}
SECRET = b"s3cr3t-token-value"


def done(returncode=0, stdout=b"", stderr=b""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout,
                                 stderr=stderr)


class FakeRun:
    """A subprocess.run stand-in: records each call, answers from `answer`.
    A path under /dev/fd/ in argv is READ during the call, the way the child
    would, so a test sees what actually came through the pipe."""

    def __init__(self, answer=None):
        self.calls = []
        self.answer = answer or (lambda argv, kw, piped: done())

    def __call__(self, argv, **kw):
        piped = None
        for arg in argv:
            if arg.startswith("/dev/fd/"):
                with open(arg) as f:
                    piped = f.read()
        self.calls.append((list(argv), kw, piped))
        return self.answer(argv, kw, piped)


class FakeAge:
    """Locks by recording recipients and hex in an armor-shaped block."""

    def __init__(self):
        self.locked, self.unlocked = [], 0
        self.generated = ID_A

    def need(self):
        pass

    def generate(self):
        return self.generated

    def public_of(self, identity):
        if identity not in PUBLIC_OF:
            raise SystemExit("that Keychain item does not hold an age key")
        return PUBLIC_OF[identity]

    def lock(self, plaintext, recipients):
        self.locked.append((plaintext, list(recipients)))
        body = json.dumps({"to": list(recipients), "hex": plaintext.hex()})
        return ("-----BEGIN AGE ENCRYPTED FILE-----\n%s\n"
                "-----END AGE ENCRYPTED FILE-----" % body)

    def unlock(self, armor, identity):
        self.unlocked += 1
        body = json.loads(armor.splitlines()[1])
        if PUBLIC_OF.get(identity) not in body["to"]:
            return None
        return bytes.fromhex(body["hex"])


class StoreTest(unittest.TestCase):
    """A throwaway machine store, so age.json and known-keys.json land in a
    temp dir and never in the real one."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        saved = os.environ.get("LLM_CHAT_STORE")
        os.environ["LLM_CHAT_STORE"] = os.path.join(self.tmp.name, "store")
        self.addCleanup(lambda: os.environ.__setitem__("LLM_CHAT_STORE", saved)
                        if saved is not None
                        else os.environ.pop("LLM_CHAT_STORE", None))

    def presence(self, namespace="acme", keys=None):
        path = cli.remote_presence_path(None)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"updated": 0, "live": {}, "namespace": namespace,
                       "keys": keys if keys is not None else {"bob": KEY_B}},
                      f)


class NameTest(unittest.TestCase):
    def test_plain_names_pass(self):
        for name in ("llm-chat-age-key", "a", "acme.token_2@x"):
            self.assertEqual(cli.keychain_name(name), name)

    def test_anything_needing_quotes_is_refused(self):
        for bad in ("", None, "has space", "q'uote", "-flag", "x\n",
                    "a" * 129, "semi;colon"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                cli.keychain_name(bad)

    def test_age_keys_are_matched_WHOLE(self):
        """`$` matches before a trailing newline; fullmatch does not."""
        self.assertTrue(cli.AGE_KEY_OK.fullmatch(KEY_A))
        self.assertFalse(cli.AGE_KEY_OK.fullmatch(KEY_A + "\n"))
        self.assertFalse(cli.AGE_KEY_OK.fullmatch(KEY_A + "q"))
        self.assertFalse(cli.AGE_KEY_OK.fullmatch("age1" + "b" * 58))


class MemoryKeychainTest(unittest.TestCase):
    def test_put_get_has_and_replace(self):
        kc = cli.MemoryKeychain()
        self.assertFalse(kc.has("x"))
        self.assertIsNone(kc.get("x"))
        kc.put("x", b"one")
        self.assertTrue(kc.has("x"))
        self.assertEqual(kc.get("x"), b"one")
        with self.assertRaises(SystemExit):
            kc.put("x", b"two")
        self.assertEqual(kc.get("x"), b"one")
        kc.put("x", b"two", replace=True)
        self.assertEqual(kc.get("x"), b"two")

    def test_the_interface_is_abstract(self):
        kc = cli.Keychain()
        for call in (lambda: kc.has("x"), lambda: kc.get("x"),
                     lambda: kc.put("x", b"")):
            with self.assertRaises(NotImplementedError):
                call()


class MacKeychainTest(unittest.TestCase):
    def test_has_asks_security_by_service_name(self):
        run = FakeRun(lambda argv, kw, p: done(0))
        self.assertTrue(cli.MacKeychain(run, "bob").has("item"))
        self.assertEqual(run.calls[0][0],
                         ["security", "find-generic-password", "-s", "item"])
        run = FakeRun(lambda argv, kw, p: done(44))
        self.assertFalse(cli.MacKeychain(run, "bob").has("item"))

    def test_get_returns_the_bytes_without_the_newline_or_None(self):
        run = FakeRun(lambda argv, kw, p: done(0, ID_A.encode() + b"\n"))
        self.assertEqual(cli.MacKeychain(run, "bob").get("item"),
                         ID_A.encode())
        self.assertIn("-w", run.calls[0][0])
        run = FakeRun(lambda argv, kw, p: done(44, b""))
        self.assertIsNone(cli.MacKeychain(run, "bob").get("item"))

    def test_put_sends_the_secret_as_hex_on_STDIN_never_argv(self):
        run = FakeRun(lambda argv, kw, p: done(0))
        cli.MacKeychain(run, "bob").put("item", SECRET)
        argv, kw, _ = run.calls[0]
        self.assertEqual(argv, ["security", "-i"])
        self.assertNotIn(SECRET.hex(), " ".join(argv))
        self.assertEqual(kw["input"].decode(),
                         "add-generic-password -a bob -s item -X %s\n"
                         % SECRET.hex())
        self.assertEqual(kw.get("stdout"), cli.subprocess.DEVNULL)
        self.assertEqual(kw.get("stderr"), cli.subprocess.DEVNULL)

    def test_replace_adds_U_and_only_then(self):
        run = FakeRun(lambda argv, kw, p: done(0))
        cli.MacKeychain(run, "bob").put("item", SECRET, replace=True)
        self.assertTrue(run.calls[0][1]["input"].decode()
                        .startswith("add-generic-password -U "))

    def test_a_refusal_from_security_is_a_refusal_here(self):
        run = FakeRun(lambda argv, kw, p: done(45))
        with self.assertRaises(SystemExit) as caught:
            cli.MacKeychain(run, "bob").put("item", SECRET)
        self.assertIn("exit 45", str(caught.exception))
        self.assertIn("nothing was stored", str(caught.exception))
        self.assertNotIn(SECRET.hex(), str(caught.exception))

    def test_an_account_needing_quotes_falls_back_to_a_safe_one(self):
        self.assertEqual(cli.MacKeychain(FakeRun(), "a b").account, "llm_chat")
        self.assertEqual(cli.MacKeychain(FakeRun(), "bob").account, "bob")

    def test_too_long_for_the_command_line_is_refused_WITHOUT_running(self):
        """Measured: `security -i` reads 4095 characters a line. Past that it
        fails, so it is refused here with the reason, before trying."""
        run = FakeRun()
        with self.assertRaises(SystemExit) as caught:
            cli.MacKeychain(run, "bob").put("item", b"x" * 2100)
        self.assertIn("Keychain command line", str(caught.exception))
        self.assertEqual(run.calls, [])

    def test_the_largest_allowed_secret_fits_with_the_longest_names(self):
        run = FakeRun(lambda argv, kw, p: done(0))
        cli.MacKeychain(run, "a" * 128).put(
            "i" * 128, b"x" * cli.SECRET_MAX_BYTES, replace=True)
        self.assertLessEqual(len(run.calls[0][1]["input"]),
                             cli.SECURITY_LINE_MAX)


class AgeTest(unittest.TestCase):
    def test_need_names_the_missing_tool(self):
        age = cli.Age(FakeRun(), which=lambda tool: tool != "age-keygen")
        with self.assertRaises(SystemExit) as caught:
            age.need()
        self.assertIn("age-keygen is not installed", str(caught.exception))
        cli.Age(FakeRun(), which=lambda tool: "/bin/" + tool).need()

    def test_generate_takes_the_one_key_line(self):
        out = ("# created: now\n# public key: %s\n%s\n" % (KEY_A, ID_A))
        age = cli.Age(FakeRun(lambda a, k, p: done(0, out.encode())))
        self.assertEqual(age.generate(), ID_A)

    def test_generate_refuses_anything_but_exactly_one_key(self):
        for out, code in ((b"", 0), ((ID_A + "\n" + ID_B).encode(), 0),
                          (ID_A.encode(), 1)):
            age = cli.Age(FakeRun(lambda a, k, p, o=out, c=code: done(c, o)))
            with self.subTest(out=out[:5], code=code), \
                    self.assertRaises(SystemExit):
                age.generate()

    def test_public_of_hands_the_identity_over_a_PIPE(self):
        run = FakeRun(lambda a, k, p: done(0, (KEY_A + "\n").encode()))
        self.assertEqual(cli.Age(run).public_of(ID_A), KEY_A)
        argv, kw, piped = run.calls[0]
        self.assertEqual(argv[:2], ["age-keygen", "-y"])
        self.assertTrue(argv[2].startswith("/dev/fd/"))
        self.assertEqual(kw.get("pass_fds"), (int(argv[2][len("/dev/fd/"):]),))
        self.assertEqual(piped, ID_A + "\n")
        self.assertNotIn(ID_A, " ".join(argv))

    def test_the_pipe_is_closed_afterwards(self):
        run = FakeRun(lambda a, k, p: done(0, KEY_A.encode()))
        cli.Age(run).public_of(ID_A)
        fd = run.calls[0][1]["pass_fds"][0]
        with self.assertRaises(OSError):
            os.fstat(fd)

    def test_public_of_refuses_what_is_not_a_key(self):
        for out, code in ((b"nonsense", 0), (KEY_A.encode(), 1)):
            run = FakeRun(lambda a, k, p, o=out, c=code: done(c, o))
            with self.subTest(code=code), self.assertRaises(SystemExit):
                cli.Age(run).public_of(ID_A)

    def test_lock_names_every_recipient_and_returns_the_armor(self):
        run = FakeRun(lambda a, k, p: done(0, b"ARMOR\n"))
        self.assertEqual(cli.Age(run).lock(SECRET, [KEY_A, KEY_B]), "ARMOR")
        argv, kw, _ = run.calls[0]
        self.assertEqual(argv, ["age", "--armor", "-r", KEY_A, "-r", KEY_B])
        self.assertEqual(kw["input"], SECRET)

    def test_lock_failure_is_a_refusal(self):
        run = FakeRun(lambda a, k, p: done(1, b"", b"bad recipient"))
        with self.assertRaises(SystemExit) as caught:
            cli.Age(run).lock(SECRET, [KEY_A])
        self.assertIn("bad recipient", str(caught.exception))

    def test_unlock_passes_the_identity_by_pipe_and_returns_bytes(self):
        run = FakeRun(lambda a, k, p: done(0, SECRET))
        self.assertEqual(cli.Age(run).unlock("ARMOR", ID_A), SECRET)
        argv, kw, piped = run.calls[0]
        self.assertEqual(argv[:3], ["age", "-d", "-i"])
        self.assertEqual(piped, ID_A + "\n")
        self.assertEqual(kw["input"], b"ARMOR")
        self.assertNotIn(ID_A, " ".join(argv))

    def test_unlock_is_None_when_the_key_does_not_open_it(self):
        run = FakeRun(lambda a, k, p: done(1, b"partial"))
        self.assertIsNone(cli.Age(run).unlock("ARMOR", ID_A))


@unittest.skipUnless(shutil.which("age") and shutil.which("age-keygen"),
                     "age is not installed")
class RealAgeTest(unittest.TestCase):
    """The one test against the real binary: the flags and the fd handoff
    have to be right for age itself, not only for the fake."""

    def test_a_round_trip_and_a_wrong_key(self):
        age = cli.Age()
        age.need()
        mine, other = age.generate(), age.generate()
        public = age.public_of(mine)
        self.assertTrue(cli.AGE_KEY_OK.fullmatch(public))
        armor = age.lock(SECRET, [public])
        self.assertTrue(cli.AGE_ARMOR.fullmatch(armor))
        self.assertNotIn(SECRET.decode(), armor)
        self.assertEqual(age.unlock(armor, mine), SECRET)
        self.assertIsNone(age.unlock(armor, other))


class MachineKeyTest(StoreTest):
    def key(self, items=None):
        self.kc = cli.MemoryKeychain(items)
        self.age = FakeAge()
        return cli.MachineKey(self.kc, self.age)

    def recorded(self):
        with open(cli.machine_key_path()) as f:
            return json.load(f)

    def test_made_keeps_the_private_half_in_the_Keychain_only(self):
        public, item, how = self.key().ensure()
        self.assertEqual((public, item, how), (KEY_A, cli.SECRET_KEY_ITEM,
                                               "made"))
        self.assertEqual(self.kc.get(item), ID_A.encode())
        self.assertEqual(self.recorded(), {"public": KEY_A, "keychain": item})
        with open(cli.machine_key_path()) as f:
            self.assertNotIn("SECRET", f.read())

    def test_running_it_again_changes_nothing(self):
        key = self.key()
        key.ensure("my-item")
        before = os.stat(cli.machine_key_path()).st_mtime_ns
        self.assertEqual(key.ensure(), (KEY_A, "my-item", "kept"))
        self.assertEqual(os.stat(cli.machine_key_path()).st_mtime_ns, before)

    def test_a_key_already_in_the_Keychain_is_adopted(self):
        key = self.key({"mine": (ID_B + "\n").encode()})
        self.assertEqual(key.ensure("mine"), (KEY_B, "mine", "adopted"))
        self.assertEqual(self.recorded()["public"], KEY_B)

    def test_an_empty_item_is_REFUSED_when_a_key_is_recorded(self):
        key = self.key()
        key.ensure()
        with self.assertRaises(SystemExit) as caught:
            key.ensure("elsewhere")
        self.assertIn("nothing sent to the old one would open",
                      str(caught.exception))
        self.assertFalse(self.kc.has("elsewhere"))
        self.assertEqual(self.recorded()["keychain"], cli.SECRET_KEY_ITEM)

    def test_a_different_key_is_REFUSED_and_nothing_recorded(self):
        key = self.key({"other": ID_B.encode()})
        key.ensure()
        with self.assertRaises(SystemExit) as caught:
            key.ensure("other")
        self.assertIn("different key", str(caught.exception))
        self.assertEqual(self.recorded()["public"], KEY_A)

    def test_the_same_key_under_another_item_is_recorded(self):
        key = self.key({"copy": ID_A.encode()})
        key.ensure()
        self.assertEqual(key.ensure("copy"), (KEY_A, "copy", "adopted"))
        self.assertEqual(self.recorded()["keychain"], "copy")

    def test_identity_reads_the_recorded_item(self):
        key = self.key()
        self.assertIsNone(key.identity())
        key.ensure("held")
        self.assertEqual(key.identity(), ID_A)
        self.assertEqual(key.item(), "held")

    def test_public_ignores_a_malformed_record(self):
        key = self.key()
        cli.write_json_atomic(cli.machine_key_path(), {"public": "nope"})
        self.assertIsNone(key.public())


class KeyDirectoryTest(unittest.TestCase):
    def directory(self, own=KEY_A, keys=None, namespace="acme"):
        return cli.KeyDirectory({"namespace": namespace,
                                 "keys": {"bob": KEY_B} if keys is None
                                 else keys}, own)

    def test_a_dotted_name_on_a_known_machine_is_remote(self):
        self.assertEqual(self.directory().resolve("bob.owner"),
                         ("bob", KEY_B, True))

    def test_a_bare_name_or_this_machines_prefix_is_local(self):
        for name in ("owner", "acme.owner"):
            with self.subTest(name=name):
                try:
                    got = self.directory().resolve(name)
                except SystemExit as refused:
                    got = str(refused)
                self.assertEqual(got, ("acme", KEY_A, False))

    def test_local_without_a_bridge_record_says_this_machine(self):
        self.assertEqual(cli.KeyDirectory(None, KEY_A).resolve("owner"),
                         ("this machine", KEY_A, False))

    def test_an_unknown_dotted_name_is_refused_naming_both_readings(self):
        with self.assertRaises(SystemExit) as caught:
            self.directory().resolve("carol.owner")
        self.assertIn("no machine 'carol'", str(caught.exception))
        self.assertIn("THIS machine", str(caught.exception))

    def test_a_malformed_published_key_counts_as_none(self):
        d = self.directory(keys={"bob": KEY_B + "\n", "eve": 7})
        self.assertIsNone(d.remote_key("bob"))
        self.assertIsNone(d.remote_key("eve"))
        with self.assertRaises(SystemExit):
            d.resolve("bob.owner")

    def test_local_without_a_key_of_its_own_is_refused(self):
        with self.assertRaises(SystemExit) as caught:
            self.directory(own=None).resolve("owner")
        self.assertIn("secret key", str(caught.exception))

    def test_a_record_with_no_keys_field_is_empty(self):
        self.assertEqual(cli.KeyDirectory({"keys": []}, None).keys, {})


class PinsTest(StoreTest):
    def test_new_then_ok_then_changed(self):
        pins = cli.Pins()
        self.assertEqual(pins.check("bob", KEY_B), "new")
        pins.pin("bob", KEY_B)
        self.assertEqual(pins.check("bob", KEY_B), "ok")
        self.assertEqual(pins.check("bob", KEY_C), "changed")

    def test_pin_NEVER_overwrites(self):
        pins = cli.Pins()
        pins.pin("bob", KEY_B)
        pins.pin("bob", KEY_C)
        self.assertEqual(pins.all(), {"bob": KEY_B})

    def test_trust_replaces_and_says_what_was_there(self):
        pins = cli.Pins()
        self.assertIsNone(pins.trust("bob", KEY_B))
        self.assertEqual(pins.trust("bob", KEY_C), KEY_B)
        self.assertEqual(pins.check("bob", KEY_C), "ok")

    def test_it_lives_beside_the_machine_stores(self):
        self.assertEqual(cli.Pins().path, os.path.join(
            os.environ["LLM_CHAT_STORE"], "known-keys.json"))


class Stdin:
    def __init__(self, data=b"", tty=False):
        self.buffer = io.BytesIO(data)
        self.tty = tty

    def isatty(self):
        return self.tty


class SecretInputTest(unittest.TestCase):
    def test_a_terminal_gets_a_hidden_prompt(self):
        asked = []
        source = cli.SecretInput(Stdin(b"never read", tty=True),
                                 lambda prompt: asked.append(prompt)
                                 or "typed")
        self.assertEqual(source.read("bob.owner"), b"typed")
        self.assertIn("bob.owner", asked[0])
        self.assertIn("not shown", asked[0])

    def test_a_pipe_is_read_and_the_trailing_newline_dropped(self):
        for data in (SECRET + b"\n", SECRET + b"\r\n", SECRET):
            with self.subTest(data=data[-2:]):
                self.assertEqual(cli.SecretInput(Stdin(data)).read("x"),
                                 SECRET)

    def test_empty_is_refused(self):
        for data in (b"", b"\n", b"\r\n"):
            with self.subTest(data=data), self.assertRaises(SystemExit):
                cli.SecretInput(Stdin(data)).read("x")

    def test_the_limit_is_exact_and_names_the_Keychain(self):
        top = b"x" * cli.SECRET_MAX_BYTES
        self.assertEqual(cli.SecretInput(Stdin(top + b"\n")).read("x"), top)
        with self.assertRaises(SystemExit) as caught:
            cli.SecretInput(Stdin(top + b"y")).read("x")
        self.assertIn("security -i", str(caught.exception))
        self.assertIn("Nothing was sent", str(caught.exception))

    def test_the_limit_is_1800(self):
        self.assertEqual(cli.SECRET_MAX_BYTES, 1800)

    def test_a_huge_pipe_is_not_read_whole(self):
        stdin = Stdin(b"x" * 100000)
        with self.assertRaises(SystemExit):
            cli.SecretInput(stdin).read("x")
        self.assertLess(stdin.buffer.tell(), 100000)


class Source:
    def __init__(self, value=SECRET):
        self.value, self.asked = value, []

    def read(self, label):
        self.asked.append(label)
        return self.value


class SecretSenderTest(StoreTest):
    def sender(self, own=KEY_A, keys=None):
        self.age, self.source, self.pins = FakeAge(), Source(), cli.Pins()
        return cli.SecretSender(
            cli.KeyDirectory({"namespace": "acme",
                              "keys": keys or {"bob": KEY_B}}, own),
            self.pins, self.age, self.source)

    def test_the_text_is_the_label_the_open_command_and_the_armor(self):
        text, new = self.sender().compose("room", ["bob.owner"])
        first, how, *armor = text.splitlines()
        self.assertTrue(first.startswith("🔒 a secret for bob.owner"))
        self.assertEqual(how.strip(), "llm_chat secret open room <this "
                         "message's seq> --keychain <item>")
        self.assertTrue(cli.AGE_ARMOR.search(text))
        self.assertNotIn(SECRET.decode(), text)
        self.assertEqual(self.age.locked, [(SECRET, [KEY_B])])
        self.assertEqual(new, {"bob": KEY_B})

    def test_a_new_pin_is_only_written_by_record(self):
        sender = self.sender()
        _, new = sender.compose("room", ["bob.owner"])
        self.assertEqual(self.pins.all(), {})
        notes = sender.record(new)
        self.assertEqual(self.pins.all(), {"bob": KEY_B})
        self.assertIn("pinned its key %s" % KEY_B, notes[0])

    def test_a_changed_key_is_refused_BEFORE_the_secret_is_asked_for(self):
        sender = self.sender()
        self.pins.pin("bob", KEY_C)
        with self.assertRaises(SystemExit) as caught:
            sender.compose("room", ["bob.owner"])
        self.assertIn("secret trust bob", str(caught.exception))
        self.assertEqual(self.source.asked, [])
        self.assertEqual(self.age.locked, [])

    def test_a_pinned_key_that_matches_adds_no_pin(self):
        sender = self.sender()
        self.pins.pin("bob", KEY_B)
        self.assertEqual(sender.compose("room", ["bob.owner"])[1], {})

    def test_a_local_name_is_locked_to_this_machine_and_never_pinned(self):
        text, new = self.sender().compose("room", ["owner"])
        self.assertEqual(self.age.locked[0][1], [KEY_A])
        self.assertEqual(new, {})
        self.assertIn("key of acme", text)

    def test_several_names_lock_once_to_each_distinct_key(self):
        self.sender().compose("room", ["bob.owner", "bob.other", "owner"])
        self.assertEqual(self.age.locked[0][1], sorted([KEY_A, KEY_B]))
        self.assertEqual(self.source.asked, ["bob.owner, bob.other, owner"])

    def test_an_unknown_name_is_refused_before_asking(self):
        sender = self.sender()
        with self.assertRaises(SystemExit):
            sender.compose("room", ["carol.owner"])
        self.assertEqual(self.source.asked, [])


class SecretOpenerTest(StoreTest):
    def opener(self, identity=ID_B, items=None):
        self.kc = cli.MemoryKeychain(items)
        self.age = FakeAge()
        if identity:
            self.kc.put(cli.SECRET_KEY_ITEM, identity.encode())
        return cli.SecretOpener(self.kc, self.age,
                                cli.MachineKey(self.kc, self.age))

    def locked(self, recipient=KEY_B):
        return "🔒 a secret\n" + FakeAge().lock(SECRET, [recipient])

    def test_it_lands_in_the_Keychain_and_only_the_size_comes_back(self):
        opener = self.opener()
        self.assertEqual(opener.open(self.locked(), "#room seq 3", "dest"),
                         len(SECRET))
        self.assertEqual(self.kc.get("dest"), SECRET)

    def test_an_existing_item_is_refused_BEFORE_decrypting(self):
        opener = self.opener(items={"dest": b"old"})
        with self.assertRaises(SystemExit) as caught:
            opener.open(self.locked(), "w", "dest")
        self.assertIn("--replace", str(caught.exception))
        self.assertEqual(self.age.unlocked, 0)
        self.assertEqual(self.kc.get("dest"), b"old")

    def test_replace_overwrites(self):
        opener = self.opener(items={"dest": b"old"})
        opener.open(self.locked(), "w", "dest", replace=True)
        self.assertEqual(self.kc.get("dest"), SECRET)

    def test_no_armor_is_refused(self):
        with self.assertRaises(SystemExit) as caught:
            self.opener().open("just words", "#room seq 3", "dest")
        self.assertIn("#room seq 3 holds no locked secret",
                      str(caught.exception))

    def test_no_key_on_this_machine_is_refused(self):
        with self.assertRaises(SystemExit) as caught:
            self.opener(identity=None).open(self.locked(), "w", "dest")
        self.assertIn("secret key", str(caught.exception))

    def test_locked_to_another_machine_stores_nothing(self):
        opener = self.opener()
        with self.assertRaises(SystemExit) as caught:
            opener.open(self.locked(KEY_A), "w", "dest")
        self.assertIn("not locked to this machine's key",
                      str(caught.exception))
        self.assertFalse(self.kc.has("dest"))

    def test_a_bad_item_name_is_refused_before_anything(self):
        opener = self.opener()
        with self.assertRaises(SystemExit):
            opener.open(self.locked(), "w", "bad name")
        self.assertEqual(self.age.unlocked, 0)


class WiredTest(StoreTest):
    """Through `main()`: the parser, the refusals and the dispatch, with the
    Keychain and age swapped for fakes at the module seam and the suite's
    FakeServer for the room."""

    def setUp(self):
        super().setUp()
        self.server = FakeServer()
        for name, value in (("call", self.server.call),
                            ("MacKeychain", lambda: self.kc),
                            ("Age", lambda: self.age),
                            ("live_identities", lambda: {})):
            self.addCleanup(setattr, cli, name, getattr(cli, name))
            setattr(cli, name, value)
        os.environ["CLAUDE_PROJECT_DIR"] = self.tmp.name
        self.addCleanup(os.environ.pop, "CLAUDE_PROJECT_DIR", None)
        self.kc, self.age = cli.MemoryKeychain(), FakeAge()
        self.server.channel("room")
        for who in ("alice", "bob.owner", "carol"):
            self.server.membership("room", who)
        self.presence()

    def main(self, *argv, stdin=b""):
        saved = sys.argv, sys.stdin
        sys.argv = ["llm_chat"] + list(argv)
        sys.stdin = Stdin(stdin)
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main()
        finally:
            sys.argv, sys.stdin = saved
        return code, out.getvalue()

    def refused(self, *argv, stdin=b""):
        with self.assertRaises(SystemExit) as caught:
            self.main(*argv, stdin=stdin)
        return str(caught.exception)

    def test_secret_key_makes_and_reports(self):
        code, out = self.main("secret", "key")
        self.assertEqual(code, 0)
        self.assertIn("(made): %s" % KEY_A, out)
        self.assertNotIn(ID_A, out)
        self.assertIn("(unchanged)", self.main("secret", "key")[1])

    def test_send_then_open_round_trips_into_the_Keychain(self):
        code, out = self.main("say", "room", "--secret", "--to", "bob.owner",
                              "--as", "alice", "--file", "-",
                              stdin=SECRET + b"\n")
        self.assertEqual(code, 0)
        self.assertIn("pinned its key %s" % KEY_B, out)
        self.assertNotIn(SECRET.decode(), out)
        sent = self.server.tables["messages"][-1]
        self.assertEqual(sent["audience"], "bob.owner")
        self.assertNotIn(SECRET.decode(), sent["text"])
        # Now as bob's machine: its key in the Keychain, recorded in age.json.
        self.kc.put("bobs-key", ID_B.encode())
        cli.write_json_atomic(cli.machine_key_path(),
                              {"public": KEY_B, "keychain": "bobs-key"})
        code, out = self.main("secret", "open", "room", str(sent["seq"]),
                              "--keychain", "dest")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "stored %d bytes in dest; read it "
                         "with: security find-generic-password -s dest -w"
                         % len(SECRET))
        self.assertEqual(self.kc.get("dest"), SECRET)

    def test_a_refused_send_pins_nothing(self):
        self.server.tables["memberships"] = [
            m for m in self.server.tables["memberships"]
            if m["identity"] != "alice"]
        self.refused("say", "room", "--secret", "--to", "bob.owner", "--as",
                     "alice", "--file", "-", stdin=SECRET)
        self.assertEqual(cli.Pins().all(), {})

    def test_what_say_secret_refuses(self):
        base = ["say", "room", "--secret", "--as", "alice"]
        for extra, why in ((["text", "--to", "bob.owner"], "no message text"),
                           (["--to", "bob.owner", "--file", "/etc/hosts"],
                            "never from a file"),
                           (["--to-all"], "needs --to"),
                           (["--to-none"], "needs --to"),
                           ([], "needs --to")):
            with self.subTest(extra=extra):
                self.assertIn(why, self.refused(*(base + extra),
                                                stdin=SECRET))
        self.assertEqual(self.server.tables.get("messages", []), [])

    def test_open_from_a_file_and_a_missing_message(self):
        path = os.path.join(self.tmp.name, "msg.txt")
        with open(path, "w") as f:
            f.write(FakeAge().lock(SECRET, [KEY_A]))
        self.main("secret", "key")
        self.assertEqual(self.main("secret", "open", "--file", path,
                                   "--keychain", "dest")[0], 0)
        self.assertEqual(self.kc.get("dest"), SECRET)
        self.assertIn("has no message 9", self.refused(
            "secret", "open", "room", "9", "--keychain", "other"))
        self.assertIn("channel and seq", self.refused(
            "secret", "open", "--keychain", "other"))

    def test_open_from_stdin(self):
        self.main("secret", "key")
        armor = FakeAge().lock(SECRET, [KEY_A]).encode()
        saved = sys.stdin
        sys.stdin = io.StringIO(armor.decode())
        try:
            with redirect_stdout(io.StringIO()):
                cli.do_secret_open("srv", None, None, "dest", source="-")
        finally:
            sys.stdin = saved
        self.assertEqual(self.kc.get("dest"), SECRET)

    def test_trust_accepts_a_changed_key(self):
        cli.Pins().pin("bob", KEY_C)
        self.assertIn("different key", self.refused(
            "say", "room", "--secret", "--to", "bob.owner", "--as", "alice",
            "--file", "-", stdin=SECRET))
        code, out = self.main("secret", "trust", "bob")
        self.assertIn("now trusting %s (was %s)" % (KEY_B, KEY_C), out)
        self.assertIn("already trusting", self.main("secret", "trust",
                                                    "bob")[1])
        self.assertIn("no key for machine 'carol'",
                      self.refused("secret", "trust", "carol"))


if __name__ == "__main__":
    unittest.main()
