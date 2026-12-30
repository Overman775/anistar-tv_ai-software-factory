"""Check the first-listing time window and later backlog selection."""

from unittest import TestCase

import pytest

from factory.runtime.retro.overview import Overview, SourceEvent, select


@pytest.mark.level("unit")
class OverviewWindowTests(TestCase):
    def test_time_window_only_on_first_successful_listing(self) -> None:
        day = 86400
        stamps = [(0, 0), (1, 4 * day), (2, 10 * day), (3, 10 * day)]
        events = [
            SourceEvent(run_id=str(i), sequence=i, at=at, kind="archived", reference="ref" + str(i))
            for i, at in stamps
        ]
        queue = select(Overview(events=events), [], 10 * day)
        self.assertEqual([event.run_id for event in queue.events], ["1", "2", "3"])
        self.assertEqual(queue.ignored, ["ref0"])
        prior = [
            {
                "ignored": queue.ignored,
                "accepted": ["ref1"],
                "enumerated": True,
                "arrivals": ["ref2", "ref3"],
            }
        ]
        late = SourceEvent(run_id="4", sequence=4, at=1, kind="incident", reference="late")
        for gap in (1, 3, 10):
            with self.subTest(gap=gap):
                backlog = select(Overview(events=[*events, late]), prior, (10 + gap) * day)
                self.assertEqual([event.run_id for event in backlog.events], ["2", "3", "4"])
