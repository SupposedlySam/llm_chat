"""`game_loop.offer.json`: the reminders llm_chat offers a game_loop project.

The file is documented at the root of the copy ("in the clone"), so it is
found with `checkout_file`. Each reminder carries its own examples, which
the docs say are "checked on adoption": every `fires_on` must trip the rule
and every `silent_on` must not. They are judged here the way the rule reads:
`match` and `near` both found (case ignored) within `window` characters of
each other, and `unless` not found.

The optional `triggers/` scripts are a different matter: what they do is
game_loop's to run, and the suite locates nothing in a copy but install.sh
and this file. GL-001b, not yet covered.
"""
import json
import re

from .harness import Case, proves

NEEDS = ("name", "match", "say", "fires_on", "silent_on")


def trips(rule, text):
    flags = re.IGNORECASE
    unless = rule.get("unless")
    if unless and re.search(unless, text, flags):
        return False
    window = rule.get("window") or len(text)
    for hit in re.finditer(rule["match"], text, flags):
        if not rule.get("near"):
            return True
        for near in re.finditer(rule["near"], text, flags):
            gap = max(hit.start(), near.start()) - min(hit.end(), near.end())
            if gap <= window:
                return True
    return False


class OfferTest(Case):
    def offer(self):
        with open(self.checkout_file("game_loop.offer.json")) as f:
            return json.load(f)

    @proves("GL-001")
    def test_the_offer_names_llm_chat_and_its_reminders(self):
        offer = self.offer()
        self.assertEqual(offer.get("tool"), "llm_chat")
        self.assertIsInstance(offer.get("reminders"), list)
        self.assertTrue(offer["reminders"])
        for rule in offer["reminders"]:
            for key in NEEDS:
                self.assertTrue(rule.get(key), "%s lacks %s" % (
                    rule.get("name"), key))
            self.assertTrue(rule["fires_on"] and rule["silent_on"],
                            rule["name"])

    @proves("GL-001")
    def test_each_reminder_fires_on_its_examples_and_not_on_the_rest(self):
        for rule in self.offer()["reminders"]:
            for text in rule["fires_on"]:
                self.assertTrue(trips(rule, text),
                                "%s should fire on %r" % (rule["name"], text))
            for text in rule["silent_on"]:
                self.assertFalse(trips(rule, text),
                                 "%s should stay silent on %r"
                                 % (rule["name"], text))

    @proves("GL-001")
    def test_the_judge_itself_can_tell_the_difference(self):
        # the check above is worth only what this judge can fail
        rule = {"match": r"\bshipped\b", "near": r"say\b", "window": 20,
                "unless": "FYI:"}
        self.assertTrue(trips(rule, "acme say: Shipped it"))
        self.assertFalse(trips(rule, "acme say: FYI: shipped it"))
        self.assertFalse(trips(rule, "say" + " " * 40 + "shipped"))
        self.assertFalse(trips(rule, "bob shipped it"))
