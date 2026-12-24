"""A copy vendored into the project, at `<project>/.lamp/llm_chat`.

The copy is the program under judgement, copied whole into that directory
(nothing of lamp's is needed or present). It must work the way a clone
does: setup from it wires the project, the hooks it registered deliver a
message from another member, and `version` names it as the copy this repo
runs.
"""
import json
import os

from .harness import checkout, copy_program, proves
from .host import HostCase


class VendoredTest(HostCase):
    @proves("LEGACY-008")
    def test_a_vendored_copy_is_used_like_a_clone(self):
        vendored = os.path.join(self.project("acme"), ".lamp")
        self.program = copy_program(vendored, name="llm_chat")
        self.assertEqual(checkout(self.program),
                         os.path.join(vendored, "llm_chat"))
        room = self.room()
        acme = self.host("acme", room)
        self.joined(room, "bob")
        self.say(room, "bob checked the vendored copy", "--to", "acme",
                 agent="bob")
        self.assertIn("bob checked the vendored copy", acme.tool_call())
        record = json.loads(self.ok("version", "--json").out)
        self.assertEqual(os.path.realpath(record["copy"]),
                         os.path.realpath(checkout(self.program)))
        self.assertIs(record["wired"], True)
