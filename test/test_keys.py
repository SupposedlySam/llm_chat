"""The hub's key directory, and the bridge that publishes to it and reads it.

A machine publishes its age PUBLIC key so another machine can lock a secret to
it. The hub stores one key per namespace and takes the namespace from the
credential; the bridge puts this machine's key up when it changes and writes
the other machines' keys into the presence record the CLI reads.

The hub here is the real hub on a temporary SQLite file, reached through its
`handle` method, with a fake clock. The bridge side gets fakes at each of its
boundaries: a counting hub client, a key source, and a list for what it says.
"""
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stderr

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import load  # noqa: E402

cli = load("llm_chat")
bridge_mod = load("llm-chat-bridge")
hub_mod = load(os.path.join("hub", "llm_chat_hub.py"), "llm_chat_hub")

# Valid by the format alone: `age1` and 58 bech32 characters. These are not
# real keys and open nothing.
KEY_A = "age1" + "q" * 58
KEY_B = "age1" + "p" * 58
KEY_C = "age1" + "z" * 58


class Clock:
    def __init__(self, now=1000):
        self.now = now

    def __call__(self):
        return self.now


def hub_with_store(test):
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    store = hub_mod.Store(os.path.join(tmp.name, "h.db"))
    test.addCleanup(store.db.close)
    clock = Clock()
    hub = hub_mod.Hub(store, hub_mod.insecure_namespaces,
                      keys=hub_mod.KeyDirectory(store, clock=clock))
    return hub, clock


class HubKeysTest(unittest.TestCase):
    def setUp(self):
        self.hub, self.clock = hub_with_store(self)

    def call(self, method, ns, body=None):
        return self.hub.handle(method, "/v1/keys", {},
                               {"X-Hub-Namespace": ns}, body)

    def keys(self):
        status, payload = self.call("GET", "bob")
        self.assertEqual(status, 200)
        return payload["keys"]

    def test_PUT_then_GET_returns_each_namespace_with_when_it_was_set(self):
        self.assertEqual(self.call("PUT", "jonah", {"age": KEY_A}),
                         (200, {"namespace": "jonah", "changed": True}))
        self.clock.now = 2000
        self.call("PUT", "bob", {"age": KEY_B})
        self.assertEqual(self.keys(), {
            "jonah": {"age": KEY_A, "set_at": 1000},
            "bob": {"age": KEY_B, "set_at": 2000}})

    def test_the_SAME_key_again_is_unchanged_and_keeps_its_set_at(self):
        self.call("PUT", "jonah", {"age": KEY_A})
        self.clock.now = 5000
        self.assertEqual(self.call("PUT", "jonah", {"age": KEY_A}),
                         (200, {"namespace": "jonah", "changed": False}))
        self.assertEqual(self.keys()["jonah"]["set_at"], 1000)

    def test_a_NEW_key_replaces_the_old_one_and_says_so(self):
        self.call("PUT", "jonah", {"age": KEY_A})
        self.clock.now = 5000
        self.assertEqual(self.call("PUT", "jonah", {"age": KEY_B})[1],
                         {"namespace": "jonah", "changed": True})
        self.assertEqual(self.keys()["jonah"],
                         {"age": KEY_B, "set_at": 5000})

    def test_the_namespace_comes_from_the_CREDENTIAL_never_the_body(self):
        status, payload = self.call(
            "PUT", "jonah", {"age": KEY_A, "namespace": "bob"})
        self.assertEqual((status, payload["namespace"]), (200, "jonah"))
        self.assertEqual(sorted(self.keys()), ["jonah"],
                         "a body naming another machine must not set its key")

    def test_anything_but_an_age_public_key_is_a_400(self):
        bad = {
            "missing": {},
            "not a string": {"age": 7},
            "empty": {"age": ""},
            "too short": {"age": KEY_A[:-1]},
            "too long": {"age": KEY_A + "q"},
            "upper case": {"age": KEY_A.upper()},
            "not bech32 (b)": {"age": "age1" + "b" * 58},
            "a SECRET key": {"age": "AGE-SECRET-KEY-1" + "Q" * 58},
            "padded": {"age": " " + KEY_A},
            "trailing newline": {"age": KEY_A + "\n"},
        }
        for name, body in bad.items():
            with self.subTest(case=name):
                with self.assertRaises(hub_mod.Refused) as refused:
                    self.call("PUT", "jonah", body)
                self.assertEqual(refused.exception.status, 400)
        for body in (None, [KEY_A], KEY_A):
            with self.subTest(body=body):
                with self.assertRaises(hub_mod.Refused) as refused:
                    self.call("PUT", "jonah", body)
                self.assertEqual(refused.exception.status, 400)
        self.assertEqual(self.keys(), {}, "nothing refused was stored")

    def test_keys_need_a_credential_like_every_other_route(self):
        for method in ("GET", "PUT"):
            with self.subTest(method=method):
                with self.assertRaises(hub_mod.Refused) as refused:
                    self.hub.handle(method, "/v1/keys", {}, {},
                                    {"age": KEY_A})
                self.assertEqual(refused.exception.status, 401)

    def test_a_key_is_kept_across_a_restart_of_the_hub(self):
        self.call("PUT", "jonah", {"age": KEY_A})
        again = hub_mod.Hub(self.hub.store, hub_mod.insecure_namespaces)
        self.assertEqual(again.keys.all_keys()["jonah"]["age"], KEY_A)

    def test_over_HTTP_the_log_never_carries_the_body(self):
        """Method, path and status only, as for messages."""
        from http.server import HTTPServer
        import threading
        server = HTTPServer(("127.0.0.1", 0), hub_mod.make_handler(self.hub))
        self.addCleanup(server.server_close)
        client = bridge_mod.Hub({
            "hub": "http://127.0.0.1:%d" % server.server_address[1],
            "namespace": "jonah", "dev_namespace_header": True})
        result = {}
        worker = threading.Thread(target=lambda: result.update(
            v=client.request("PUT", "/v1/keys", {"age": KEY_A})))
        log = io.StringIO()
        with redirect_stderr(log):
            worker.start()
            while worker.is_alive():
                server.timeout = 0.05
                server.handle_request()
        self.assertEqual(result["v"],
                         (200, {"namespace": "jonah", "changed": True}))
        self.assertIn("PUT /v1/keys", log.getvalue())
        self.assertNotIn(KEY_A, log.getvalue())


class CountingHub:
    """The bridge's hub seam, served by the real hub, counting requests.
    `fail(method, path)` true makes that request answer 500."""

    def __init__(self, hub, namespace, fail=None):
        self.hub, self.namespace, self.fail = hub, namespace, fail
        self.calls = []

    def request(self, method, path, body=None):
        self.calls.append((method, path))
        if self.fail and self.fail(method, path):
            return 500, {"error": "simulated outage"}
        url = urllib.parse.urlparse(path)
        try:
            return self.hub.handle(method, url.path,
                                   urllib.parse.parse_qs(url.query),
                                   {"X-Hub-Namespace": self.namespace}, body)
        except hub_mod.Refused as refused:
            return refused.status, {"error": str(refused)}

    def puts(self):
        return [c for c in self.calls if c == ("PUT", "/v1/keys")]


class Source:
    """A key source: the key, None for no file, or an exception to raise."""

    def __init__(self, value=None):
        self.value = value

    def public(self):
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


class PublisherTest(unittest.TestCase):
    def setUp(self):
        hub, _ = hub_with_store(self)
        self.hub = CountingHub(hub, "jonah")
        self.source = Source()
        self.said = []
        self.publisher = bridge_mod.KeyPublisher(self.hub, self.source,
                                                 say=self.said.append)

    def published(self):
        return self.hub.hub.keys.all_keys().get("jonah", {}).get("age")

    def test_NO_key_file_is_silent_and_asks_nothing(self):
        self.assertFalse(self.publisher.publish_key())
        self.assertEqual((self.said, self.hub.calls), ([], []))

    def test_NO_age_json_on_disk_is_silent_too(self):
        """The real file source, pointed at a path with nothing there: the
        state of every machine before `secret key` has been run."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        publisher = bridge_mod.KeyPublisher(
            self.hub, bridge_mod.KeyFile(os.path.join(tmp.name, "age.json")),
            say=self.said.append)
        self.assertFalse(publisher.publish_key())
        self.assertEqual((self.said, self.hub.calls), ([], []))

    def test_a_key_is_published_once_and_an_UNCHANGED_one_is_not_reput(self):
        self.source.value = KEY_A
        for _ in range(3):
            self.assertTrue(self.publisher.publish_key())
        self.assertEqual(self.published(), KEY_A)
        self.assertEqual(len(self.hub.puts()), 1,
                         "an unchanged key must not be PUT every cycle")

    def test_a_CHANGED_key_is_published_again(self):
        self.source.value = KEY_A
        self.publisher.publish_key()
        self.source.value = KEY_B
        self.publisher.publish_key()
        self.assertEqual(self.published(), KEY_B)
        self.assertEqual(len(self.hub.puts()), 2)

    def test_a_failure_is_SAID_ONCE_retried_and_said_again_after_a_success(self):
        self.source.value = KEY_A
        self.hub.fail = lambda method, path: path == "/v1/keys"
        for _ in range(3):
            self.assertFalse(self.publisher.publish_key())
        self.assertEqual(len(self.said), 1, self.said)
        self.assertIn("HTTP 500", self.said[0])
        self.assertEqual(len(self.hub.puts()), 3, "each cycle retries")
        self.hub.fail = None
        self.assertTrue(self.publisher.publish_key())
        self.assertEqual(self.published(), KEY_A)
        self.source.value = KEY_B
        self.hub.fail = lambda method, path: True
        self.publisher.publish_key()
        self.assertEqual(len(self.said), 2,
                         "a new failure after a success is news again")

    def test_a_key_the_hub_REFUSES_is_said_with_the_hubs_reason(self):
        self.source.value = "age1notakey"
        self.assertFalse(self.publisher.publish_key())
        [said] = self.said
        self.assertIn("HTTP 400", said)
        self.assertIn("age public key", said)
        self.assertNotIn("age1notakey", said)

    def test_an_unreadable_key_file_is_said_once(self):
        self.source.value = ValueError("age.json has no \"public\" key")
        self.publisher.publish_key()
        self.publisher.publish_key()
        self.assertEqual(len(self.said), 1)
        self.assertIn("age.json", self.said[0])
        self.assertEqual(self.hub.calls, [])

    def test_the_default_voice_is_stderr(self):
        publisher = bridge_mod.KeyPublisher(self.hub, Source(ValueError("x")))
        err = io.StringIO()
        with redirect_stderr(err):
            publisher.publish_key()
        self.assertIn("could not publish this machine's key", err.getvalue())


class KeyFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "age.json")
        self.file = bridge_mod.KeyFile(self.path)

    def write(self, text):
        with open(self.path, "w") as f:
            f.write(text)

    def test_absent_is_None(self):
        self.assertIsNone(self.file.public())

    def test_the_public_key_is_read(self):
        self.write(json.dumps({"public": KEY_A, "keychain": "item"}))
        self.assertEqual(self.file.public(), KEY_A)

    def test_a_file_that_holds_no_key_is_an_error_naming_the_file(self):
        for text in ("{not json", "[]", "{}", '{"public": ""}',
                     '{"public": 7}'):
            with self.subTest(text=text):
                self.write(text)
                with self.assertRaises(ValueError) as problem:
                    self.file.public()
                self.assertIn(self.path, str(problem.exception))


class PresenceRecordTest(unittest.TestCase):
    """The keys land in the record the CLI reads, beside the liveness."""

    def setUp(self):
        hub, _ = hub_with_store(self)
        self.hub = CountingHub(hub, "jonah")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "store", "port-7717.remote.json")
        self.bridge = bridge_mod.Bridge(
            {"hub": "dev", "namespace": "jonah", "rooms": ["acme-desk"],
             "reader": "hub-bridge", "poll_sec": 1},
            hub=self.hub, cli=lambda *a: (0, "", ""),
            state_path=os.path.join(tmp.name, "bridge-state.json"),
            projects=os.path.join(tmp.name, "bridge"))
        for ns, key in (("jonah", KEY_A), ("bob", KEY_B)):
            hub.handle("PUT", "/v1/keys", {}, {"X-Hub-Namespace": ns},
                       {"age": key})

    def record(self):
        self.bridge.fetch_presence(self.path)
        with open(self.path) as f:
            return json.load(f)

    def test_the_record_names_this_machine_and_every_OTHER_machines_key(self):
        record = self.record()
        self.assertEqual(record.get("namespace"), "jonah")
        self.assertEqual(record.get("keys"), {"bob": KEY_B},
                         "this machine's own key is not a remote one")

    def test_a_failed_key_fetch_KEEPS_the_previous_records_keys(self):
        self.record()
        self.hub.fail = lambda method, path: path == "/v1/keys"
        self.hub.hub.handle("PUT", "/v1/keys", {}, {"X-Hub-Namespace": "ann"},
                            {"age": KEY_C})
        self.assertEqual(self.record()["keys"], {"bob": KEY_B})
        self.hub.fail = None
        self.assertEqual(self.record()["keys"], {"bob": KEY_B, "ann": KEY_C})

    def test_a_failed_fetch_with_NO_previous_record_is_empty(self):
        self.hub.fail = lambda method, path: path == "/v1/keys"
        self.assertEqual(self.record()["keys"], {})

    def test_an_answer_without_a_key_table_is_treated_as_a_failure(self):
        self.record()
        keys = bridge_mod.RemoteKeys(
            type("Odd", (), {"request": lambda s, m, p: (200, {})})(), "jonah")
        self.assertEqual(keys.fetch_keys({"bob": KEY_B}), {"bob": KEY_B})

    def test_malformed_rows_from_the_hub_are_dropped(self):
        odd = type("Odd", (), {"request": lambda s, m, p: (200, {"keys": {
            "bob": {"age": KEY_B}, "ann": "flat", "cy": {"age": 7},
            "dee": {}}})})()
        self.assertEqual(bridge_mod.RemoteKeys(odd, "jonah").fetch_keys(None),
                         {"bob": KEY_B})


class KeyPathTest(unittest.TestCase):
    """The bridge and the CLI must find the SAME age.json. The CLI's own
    `machine_key_path` arrives with `secret key`; until then the CLI's side
    is its store base, `machine_store`, which that function is built on."""

    def cli_key_path(self):
        return os.path.join(os.path.dirname(cli.machine_store(0)),
                            "age.json")

    def test_both_find_the_same_file_with_and_without_LLM_CHAT_STORE(self):
        saved = os.environ.get("LLM_CHAT_STORE")
        self.addCleanup(lambda: os.environ.__setitem__("LLM_CHAT_STORE", saved)
                        if saved is not None
                        else os.environ.pop("LLM_CHAT_STORE", None))
        os.environ["LLM_CHAT_STORE"] = "/x/store"
        self.assertEqual(bridge_mod.key_path({"LLM_CHAT_STORE": "/x/store"}),
                         self.cli_key_path())
        self.assertEqual(self.cli_key_path(), "/x/store/age.json")
        os.environ.pop("LLM_CHAT_STORE")
        self.assertEqual(bridge_mod.key_path({}), self.cli_key_path())

    def test_the_key_is_beside_the_presence_record_not_per_port(self):
        env = {"LLM_CHAT_STORE": "/x/store"}
        self.assertEqual(
            os.path.dirname(bridge_mod.key_path(env)),
            os.path.dirname(bridge_mod.presence_path("http://localhost:7800",
                                                     env)))


if __name__ == "__main__":
    unittest.main()
