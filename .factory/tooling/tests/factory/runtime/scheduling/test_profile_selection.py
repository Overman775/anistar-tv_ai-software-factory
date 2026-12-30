"""Default assignment routing and its independent transition guards."""

from copy import deepcopy
from unittest import TestCase

import pytest

from factory.runtime.workflow_core import Invalid
from tests.factory.runtime import workflow_fixture
from tests.factory.runtime.store_fixture import overwrite


class AssignmentLineageTests(TestCase):
    def setUp(self) -> None:
        self.f = workflow_fixture.WorkflowFixture(self.addCleanup)
        self.f.g["agents"]["author"] = {"role": "implementer", "profile": "middle-implementer"}
        self.f.config["_defaults"]["implementer"] = "middle-implementer"
        self.f.require_fixture_review()

    @pytest.mark.level("integration")
    def test_senior_implementer_requires_escalation(self) -> None:
        self.f.g["agents"]["author"]["profile"] = "senior-implementer"
        with self.assertRaisesRegex(Invalid, "requires profile middle"):
            self.f.init()

    @pytest.mark.level("integration")
    def test_started_assignment_rejects_new_identity_through_revise_or_reintake(self) -> None:
        f = self.f
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        state = f.ledger.read()
        graph = deepcopy(state["graph"])
        graph["agents"]["replacement"] = graph["agents"]["author"]
        graph["nodes"][0]["agent"] = "replacement"
        with self.assertRaisesRegex(Invalid, "Started assignments"):
            f.ledger.revise(graph, "new worker")
        with self.assertRaisesRegex(Invalid, "Started assignments"):
            f.ledger.reintake(graph, "new worker", "approved source")
        self.assertEqual(state, f.ledger.read())

    @pytest.mark.level("integration")
    def test_replacement_cannot_accept_an_unregistered_profile(self) -> None:
        f = self.f
        f.init()
        f.start("write-label")
        f.ledger.finish("write-label", f.report("write-label"))
        state = f.ledger.read()
        state["graph"]["agents"]["author"]["profile"] = "senior-implementer"
        overwrite(f.ledger, state)
        with self.assertRaisesRegex(Invalid, "requires profile middle"):
            f.ledger.replace_session("author", "replace", "terminal", "details")
        with self.assertRaisesRegex(Invalid, "requires profile middle"):
            f.claim("verify-label")
