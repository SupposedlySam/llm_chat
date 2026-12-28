"""One table of hub cases (hub_cases.py), run against every hub implementation.

    python3 test/test_hub_parity.py

Two drivers, one interface: `start(rooms)` gives a FRESH hub, `request()`
sends one HTTP request and returns (status, JSON), `logs()` returns what the
hub logged since the last call. Both run the hub as deployed, over real HTTP,
with Cloudflare Access JWTs verified against the test key's JWKS.

- PythonHub: hub/llm_chat_hub.py on a loopback port, on a temporary SQLite
  file. Its JWKS fetch is the verifier's `fetch` seam.
- WorkerHub: hub/worker/src/index.js under Miniflare (hub/worker/test/
  serve.mjs), with its Durable Objects in memory. Its JWKS fetch is answered by
  Miniflare's outbound service; nothing reaches the network.

The Worker needs Node and `npm ci` in hub/worker. Without them its cases SKIP
and say why, because most changes here never touch the Worker; set
HUB_WORKER_REQUIRED=1 (the verify rule for hub/worker/** does) to make a
missing toolchain a failure instead.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr
from http.server import HTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import ROOT, load  # noqa: E402
import access_tokens as tokens  # noqa: E402
import hub_cases  # noqa: E402

hub_mod = load(os.path.join("hub", "llm_chat_hub.py"), "llm_chat_hub")

WORKER = os.path.join(ROOT, "hub", "worker")


def _body(response):
    """The decoded JSON, or a hub_cases.Html when the answer is a page."""
    data = response.read()
    if (response.headers.get("Content-Type") or "").startswith("text/html"):
        return hub_cases.Html(data.decode("utf-8"))
    return json.loads(data or b"null")


def send(url, step):
    """(status, body) for one step, as any HTTP client sees it."""
    headers = {"Content-Type": "application/json"}
    assertion = hub_cases.assertion(step.credential)
    if assertion:
        headers["Cf-Access-Jwt-Assertion"] = assertion
    if step.accept:
        headers["Accept"] = step.accept
    request = urllib.request.Request(url + step.path, data=step.payload(),
                                     method=step.method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, _body(response)
    except urllib.error.HTTPError as refused:
        with refused:
            return refused.code, _body(refused)
    except OSError as dropped:
        # No answer is a wrong answer, for the assertion on it to fail.
        return 0, "no answer: %s" % dropped


class PythonHub:
    """hub/llm_chat_hub.py, served on THIS thread: the client runs in a
    thread instead, so the handler stays where the coverage tracer sees it."""

    def __init__(self, test):
        self.test = test
        self.log = io.StringIO()

    def start(self, rooms=None, contact=None):
        tmp = tempfile.TemporaryDirectory()
        self.test.addCleanup(tmp.cleanup)
        store = hub_mod.Store(os.path.join(tmp.name, "hub.db"))
        self.test.addCleanup(store.db.close)
        verifier = hub_mod.AccessVerifier(tokens.TEAM, tokens.AUD,
                                          fetch=lambda url: tokens.certs())
        # The same parse build_from_env gives HUB_ROOMS and HUB_CONTACT.
        allowed = [r for r in (rooms or "").split(",") if r] or None
        hub = hub_mod.Hub(
            store, hub_mod.access_namespaces(verifier, hub_cases.NAMESPACES),
            allowed, welcome=hub_mod.access_welcome(verifier, contact or ""))
        self.server = HTTPServer(("127.0.0.1", 0), hub_mod.make_handler(hub))
        self.server.timeout = 0.05
        self.test.addCleanup(self.server.server_close)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def request(self, step):
        result = {}
        client = threading.Thread(
            target=lambda: result.update(v=send(self.url, step)))
        with redirect_stderr(self.log):
            client.start()
            while client.is_alive():
                self.server.handle_request()
        return result["v"]

    def logs(self):
        text, self.log = self.log.getvalue(), io.StringIO()
        return text


class WorkerHub:
    """hub/worker under Miniflare, one Node process for the whole class."""

    process = None

    @classmethod
    def available(cls):
        """None when the Worker can run here, else what is missing."""
        if not shutil.which("node"):
            return "node is not on PATH"
        if not os.path.isdir(os.path.join(WORKER, "node_modules", "miniflare")):
            return "hub/worker/node_modules is missing: run `npm ci` in hub/worker"
        return None

    @classmethod
    def launch(cls):
        cls.stderr = tempfile.TemporaryFile(mode="w+")
        cls.process = subprocess.Popen(
            [shutil.which("node"), os.path.join("test", "serve.mjs")],
            cwd=WORKER, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=cls.stderr, text=True)

    @classmethod
    def shutdown(cls):
        if cls.process:
            cls.process.stdin.close()
            try:
                cls.process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                cls.process.kill()
                cls.process.wait()
            cls.process.stdout.close()
            cls.stderr.close()
            cls.process = None

    @classmethod
    def ask(cls, command):
        cls.process.stdin.write(json.dumps(command) + "\n")
        cls.process.stdin.flush()
        line = cls.process.stdout.readline()
        if not line:
            cls.stderr.seek(0)
            raise RuntimeError("serve.mjs exited: " + cls.stderr.read())
        answer = json.loads(line)
        if "error" in answer:
            raise RuntimeError("serve.mjs: " + answer["error"])
        return answer

    def __init__(self, test):
        self.test = test

    def start(self, rooms=None, contact=None):
        env = {"HUB_AUTH": "access", "CF_TEAM_DOMAIN": tokens.TEAM,
               "CF_ACCESS_AUD": tokens.AUD,
               "HUB_NAMESPACES": json.dumps(hub_cases.NAMESPACES),
               "HUB_ROOMS": rooms or ""}
        if contact is not None:
            env["HUB_CONTACT"] = contact
        self.url = self.ask({"op": "start", "env": env,
                             "jwks": tokens.certs()})["url"]

    def request(self, step):
        return send(self.url, step)

    def logs(self):
        return "\n".join(self.ask({"op": "logs"})["logs"])


class Contract:
    """Every case in hub_cases.CASES, plus what a case cannot express, against
    `self.driver`. A test method per case is added below, so a failure names
    the case and every case runs even when one fails."""

    def run_case(self, case):
        self.driver.start(case.rooms, case.contact)
        saved = {}
        for i, step in enumerate(case.steps):
            where = "step %d, %s %s as %s" % (i + 1, step.method, step.path,
                                              step.credential)
            status, payload = self.driver.request(step)
            self.assertEqual(status, step.status, "%s: %r" % (where, payload))
            if step.expect is not None:
                problem = hub_cases.mismatch(step.expect, payload, saved)
                self.assertIsNone(problem, "%s: %s" % (where, problem))

    def test_the_log_carries_method_path_and_status_and_NEVER_a_body(self):
        self.driver.start()
        secret_text = "the body of a message, which is nobody's log line"
        for step in (
                hub_cases.Step("PUT", "/v1/keys", 200, body={"age": hub_cases.KEY_A}),
                hub_cases.Step("POST", hub_cases.R, 201,
                               body=hub_cases.msg(1, text=secret_text)),
                hub_cases.Step("POST", hub_cases.R, 403,
                               body=hub_cases.msg(2, sender="bob.x", text=secret_text))):
            self.assertEqual(self.driver.request(step)[0], step.status)
        log = self.driver.logs()
        for line in ("PUT /v1/keys", "POST /v1/rooms/r/messages"):
            self.assertIn(line, log)
        self.assertIn("403", log)
        self.assertNotIn(hub_cases.KEY_A, log)
        self.assertNotIn(secret_text, log)


def _slug(name):
    return "".join(c if c.isalnum() else "_" for c in name).strip("_")


for _case in hub_cases.CASES:
    setattr(Contract, "test_" + _slug(_case.name),
            lambda self, case=_case: self.run_case(case))


class PythonHubContract(Contract, unittest.TestCase):
    def setUp(self):
        self.driver = PythonHub(self)


class WorkerHubContract(Contract, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        missing = WorkerHub.available()
        if missing:
            if os.environ.get("HUB_WORKER_REQUIRED") == "1":
                raise RuntimeError("HUB_WORKER_REQUIRED=1, and " + missing)
            raise unittest.SkipTest("the Worker cannot run here: " + missing)
        WorkerHub.launch()

    @classmethod
    def tearDownClass(cls):
        WorkerHub.shutdown()

    def setUp(self):
        self.driver = WorkerHub(self)

    def test_the_welcome_page_is_the_python_hubs_byte_for_byte(self):
        """Two copies of one page, one per hub: this keeps them one page."""
        for contact in (hub_cases.CONTACT, None):
            with self.subTest(contact=contact):
                self.driver.start(contact=contact)
                status, page = self.driver.request(hub_cases.Step(
                    "GET", "/", 200, as_="person", accept=hub_cases.BROWSER))
                self.assertEqual(status, 200)
                self.assertIsInstance(page, hub_cases.Html)
                self.assertEqual(str(page), hub_mod.welcome_page(contact))


class TableTest(unittest.TestCase):
    """The table itself: a case that cannot fail is not a case."""

    def test_every_case_has_a_unique_name_and_at_least_one_step(self):
        names = [_slug(c.name) for c in hub_cases.CASES]
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(all(c.steps for c in hub_cases.CASES))

    def test_the_matcher_refuses_what_it_should(self):
        saved = {}
        mismatch = hub_cases.mismatch
        self.assertIsNone(mismatch({"a": [1, hub_cases.ANY_INT]},
                                   {"a": [1, 5]}, saved))
        for expected, actual in (({"a": 1}, {"a": 1, "b": 2}),
                                 ({"a": 1}, {"a": True}),
                                 ([1], [1, 2]), ([1], {"0": 1}),
                                 (hub_cases.ANY_INT, True),
                                 (hub_cases.ANY_STR, ""),
                                 (hub_cases.Contains("x"), 7),
                                 (hub_cases.Contains("x", "y"), "x"),
                                 (hub_cases.Lacks("x", "y"), "ay"),
                                 (hub_cases.Lacks("x"), 7),
                                 (hub_cases.Page(), "a plain str"),
                                 (hub_cases.Page(), {"error": "x"}),
                                 (hub_cases.Page(hub_cases.Contains("y")),
                                  hub_cases.Html("x")),
                                 ({"a": 1}, [1])):
            with self.subTest(expected=expected, actual=actual):
                self.assertIsNotNone(mismatch(expected, actual, saved))
        self.assertIsNone(mismatch(hub_cases.Page(
            hub_cases.Contains("x", "y"), hub_cases.Lacks("z")),
            hub_cases.Html("xy"), saved))
        self.assertIsNone(mismatch(hub_cases.Save("t"), 5, saved))
        self.assertIsNone(mismatch(hub_cases.Same("t"), 5, saved))
        self.assertIsNotNone(mismatch(hub_cases.Same("t"), 6, saved))
        self.assertIsNotNone(mismatch(hub_cases.Same("never"), 5, saved))


if __name__ == "__main__":
    unittest.main()
