"""The original paired-trial safeguards now apply during self-improvement."""

import unittest

import pytest

from factory.runtime.knowledge.retune import compare


class PairedTrialTests(unittest.TestCase):
    @pytest.mark.level("unit")
    def test_effect_requires_reproduction_and_preserved_control(self) -> None:
        self.assertEqual("verified", compare("FAIL", "PASS", "PASS", "PASS"))
        self.assertEqual("regression", compare("FAIL", "PASS", "PASS", "FAIL"))
        self.assertEqual("no-effect", compare("FAIL", "FAIL", "PASS", "PASS"))
        self.assertEqual("not-reproduced", compare("PASS", "PASS", "PASS", "PASS"))
        self.assertEqual("blocked", compare("FAIL", "BLOCKED", "PASS", "PASS"))
        self.assertEqual("blocked", compare("FAIL", "PASS", "FAIL", "PASS"))
