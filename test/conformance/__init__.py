"""Conformance: judge an llm_chat executable from the outside.

See harness.py for the rule and the one setting, and docs/behaviors.md for the
behavior IDs every test here names.

`load_tests` is what makes discovery run this package's cases concurrently
(parallel.py says why). A test named directly, as the mutation sweep's killer
ledger does, is loaded the ordinary way and runs alone.
"""
import os

from .parallel import ParallelSuite


def load_tests(loader, standard_tests, pattern):
    here = os.path.dirname(os.path.abspath(__file__))
    found = loader.discover(start_dir=here, pattern=pattern or "test_*.py",
                            top_level_dir=os.path.dirname(here))
    return ParallelSuite([standard_tests, found])
