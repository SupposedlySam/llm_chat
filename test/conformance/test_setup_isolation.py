"""Outside the calling repo, llm_chat writes only what README "Security" lists,
and a case reaches nothing of the real machine.

One case runs the commands that write outside a repo: setup (the installer,
the skill, the MCP registration), `secret key`, a secret sent and opened,
`reload --auto on`, and a maintenance task queued. It walks the sandbox's
HOME, TMPDIR and store before and after, and every path written must be one
README "Security" lists. The sandbox's replaced tools (harness.py) stand for
the Keychain and the MCP registration; their logs show each was reached.

THE REAL MACHINE is only read: the real skill file's stat, the real store's
lock directory for this case's port, and this checkout's own `.llm_chat/`,
where a real session may be writing meanwhile, so a file there counts only if
it names this case's sandbox. The real Keychain cannot be listed without
touching it: what stands for it is that the sandbox's `security` received
every call (harness.py, THE LIMIT).
"""
import os
import re
import urllib.parse

from .harness import ROOT, Case, proves

OWN_STATE = os.path.join(ROOT, ".llm_chat")


def walk(root):
    found = {}
    for where, _, files in os.walk(root):
        for name in files:
            path = os.path.join(where, name)
            st = os.lstat(path)
            found[path] = (st.st_size, st.st_mtime_ns)
    return found


def stat_of(path):
    try:
        st = os.stat(path)
        return (st.st_size, st.st_mtime_ns, st.st_ino)
    except FileNotFoundError:
        return None


def naming(root, mark, limit=1 << 20):
    """Files under `root` whose bytes contain `mark`."""
    found = []
    for where, _, files in os.walk(root):
        for name in files:
            path = os.path.join(where, name)
            try:
                if os.path.getsize(path) > limit:
                    continue
                with open(path, "rb") as f:
                    if mark.encode() in f.read():
                        found.append(path)
            except OSError:
                continue
    return found


class IsolationTest(Case):
    def allowed(self, path):
        """README "Security": the store (with restrictions.json, room-locks/,
        room-state/, age.json, known-keys.json), the skill, settings backups
        and doorbells under the temp directory, and the stand-ins for the
        Keychain and the MCP registration."""
        sb = self.sandbox
        rel = os.path.relpath(path, sb)
        if rel.startswith("store" + os.sep):
            return True
        if rel == os.path.join("home", ".claude", "skills", "llm-chat",
                               "SKILL.md"):
            return True
        if rel.startswith(os.path.join("tmp", "llm_chat-settings-backups")
                          + os.sep):
            return True
        if rel.startswith("tmp" + os.sep) and "doorbell" in rel:
            return True
        return rel in ("keychain.json", "tools.log",
                       os.path.join("stubs", "claude"),
                       os.path.join("stubs", "agents.json"))

    @proves("STORE-003", "TOOL-001")
    def test_only_the_listed_paths_are_written_and_the_machine_is_untouched(self):
        real_home = os.path.expanduser("~")
        real_skill = os.path.join(real_home, ".claude", "skills", "llm-chat",
                                  "SKILL.md")
        port = urllib.parse.urlsplit(self.url).port
        real_locks = os.path.join(real_home, ".local", "share", "llm_chat",
                                  "room-locks", "port-%d" % port)
        skill_before = stat_of(real_skill)
        self.assertFalse(os.path.exists(real_locks))
        self.recording_claude()
        project = os.path.join(self.sandbox, "projects")
        before = {p: v for p, v in walk(self.sandbox).items()
                  if not p.startswith(project + os.sep)}

        room = self.room()
        self.ok("setup", room)
        self.machine_key()
        self.ok("setup", room, agent="bob")
        self.ok("say", room, "--secret", "--to", "bob", stdin="acme-token\n")
        seq = str(self.transcript(room)[-1]["seq"])
        self.ok("secret", "open", room, seq, "--keychain", "acme-api",
                agent="bob")
        self.ok("reload", "--auto", "on")
        self.ok("maintenance", "queue", "vacuum", "--why", "acme")

        after = walk(self.sandbox)
        written = sorted(p for p, v in after.items()
                         if not p.startswith(project + os.sep)
                         and before.get(p) != v)
        stray = [p for p in written if not self.allowed(p)]
        self.assertEqual(stray, [], "written outside README's list")
        self.assertTrue(written, "nothing was written outside the project")
        # each stand-in was reached, and nothing went past one
        tools = {c["tool"] for c in self.tool_calls()}
        for tool in ("security", "claude", "age", "age-keygen"):
            self.assertIn(tool, tools)
        self.assertEqual(self.tool_calls("osascript"), [])
        self.assertEqual([c for c in self.tool_calls("git") if c["refused"]],
                         [])
        # the real machine
        self.assertEqual(stat_of(real_skill), skill_before,
                         "the real skill file changed")
        self.assertFalse(os.path.exists(real_locks),
                         "a lock for this case's port in the real store")
        mark = os.path.basename(self.sandbox)
        self.assertTrue(re.fullmatch(r"llm_chat-conf-\w+", mark))
        self.assertEqual(naming(OWN_STATE, mark), [],
                         "this checkout's own .llm_chat/ names the case")
