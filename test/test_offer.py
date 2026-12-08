"""game_loop.offer.json is checked by game_loop's own reader, not by ours.

The offer is adopted into other projects by game_loop, which refuses a rule whose
`fires_on` or `silent_on` examples fail, and refuses the whole file if its frame
is wrong. The first draft of this file was refused for its tool name, by a check
nobody here had run. So the suite runs the checker game_loop ships, from the copy
this repo vendors in `.game_loop/bin/remind.py`, and fails on what it would.
"""
import importlib.util
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import ROOT  # noqa: E402

OFFER = os.path.join(ROOT, "game_loop.offer.json")
REMIND = os.path.join(ROOT, ".game_loop", "bin", "remind.py")


def load_remind():
    spec = importlib.util.spec_from_file_location("gl_remind", REMIND)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@unittest.skipUnless(os.path.isfile(REMIND), "game_loop's remind.py is not vendored here")
class OfferTest(unittest.TestCase):
    def setUp(self):
        self.remind = load_remind()
        with open(OFFER) as f:
            self.doc = json.load(f)

    def test_game_loop_accepts_the_frame(self):
        offer, problems = self.remind.check_offer(self.doc)
        self.assertEqual(problems, [])
        self.assertEqual(offer["tool"], "llm_chat")

    def test_every_rule_passes_its_own_examples(self):
        offer, _ = self.remind.check_offer(self.doc)
        results = self.remind.offer_rules(offer)
        self.assertTrue(results, "the offer holds no rules")
        for rule, problems in results:
            self.assertEqual(problems, [], rule.get("name"))

    def test_a_broken_example_is_caught(self):
        # Pair: the check above can fail. A silent_on line the rule fires on is refused.
        doc = json.loads(json.dumps(self.doc))
        doc["reminders"][0]["silent_on"].append("llm_chat say ops --to acme \"lamp #78 is out\"")
        offer, _ = self.remind.check_offer(doc)
        _rule, problems = self.remind.offer_rules(offer)[0]
        self.assertTrue(any("FIRES" in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main()
