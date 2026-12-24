"""Where the machine-wide store is: `LLM_CHAT_STORE`, else under HOME.

Judged by what the client keeps there: a room's lock under
`room-locks/port-<port>/` (STORE-004) and this machine's public key in
`age.json`. The server's own data directory, and the link a copy makes to
it, belong to the server program (STORE-001b). HOME is the sandbox's, so
"unset" lands in the sandbox, never the real store.
"""
import os
import urllib.parse

from .harness import Case, FakeZonai, proves

UNSET = {"LLM_CHAT_STORE": None}


class StoreTest(Case):
    def home_store(self):
        return os.path.join(self.sandbox, "home", ".local", "share", "llm_chat")

    def locks(self, base, url):
        port = urllib.parse.urlsplit(url).port
        path = os.path.join(base, "room-locks", "port-%d" % port)
        return sorted(os.listdir(path)) if os.path.isdir(path) else []

    @proves("STORE-001")
    def test_unset_the_store_is_under_home(self):
        self.ok("open", self.room(), env=UNSET)
        self.assertTrue(self.locks(self.home_store(), self.url))
        self.machine_key(cli=lambda *a, **kw: self.cli(*a, env=UNSET, **kw))
        self.assertTrue(os.path.isfile(os.path.join(self.home_store(),
                                                    "age.json")))
        self.assertEqual(os.listdir(os.path.join(self.sandbox, "store")), [])

    @proves("STORE-001")
    def test_set_the_store_is_there_and_nothing_is_under_home(self):
        self.ok("open", self.room())
        self.machine_key()
        store = os.path.join(self.sandbox, "store")
        self.assertTrue(self.locks(store, self.url))
        self.assertTrue(os.path.isfile(os.path.join(store, "age.json")))
        self.assertFalse(os.path.exists(self.home_store()))

    @proves("STORE-001")
    def test_a_port_is_its_own_workspace(self):
        other = FakeZonai().start()
        self.addCleanup(other.stop)
        one, two = self.room("acme-one"), self.room("acme-two")
        self.ok("open", one)
        self.ok("open", two, server=other.url)
        store = os.path.join(self.sandbox, "store")
        self.assertEqual([n for n in self.locks(store, self.url)
                          if two in n], [])
        self.assertEqual([n for n in self.locks(store, other.url)
                          if one in n], [])
        self.assertTrue([n for n in self.locks(store, other.url)
                         if two in n])
        # a room on one port is not a room on the other
        self.assertNotIn(two, [r["name"] for r in self.ok(
            "channels", "--json", agent=None).json])
