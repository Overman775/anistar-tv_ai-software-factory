"""Storage order and logical event order can differ after a revision."""

from pathlib import Path

import pytest

from factory.database.sqlite import graph_records
from factory.database.sqlite.graph_records import Collection
from factory.database.sqlite.workflow_db import database
from factory.runtime.workflow_core import Invalid


@pytest.mark.level("integration")
def test_replay_preserves_record_order_without_sorting_field_bodies(tmp_path: Path) -> None:
    with database(tmp_path) as db:
        db.executemany(
            """INSERT INTO runs(run_id,status,revision,workspace,current,origin)
            VALUES (?, 'active', 0, 'fixture', 0, 'direct')""",
            [("first",), ("second",)],
        )
        before = [
            Collection("run", "events", ["old", "kept"]),
            Collection("plan", "events", {"a": 1, "b": 2}),
        ]
        for run in ("first", "second"):
            graph_records.write(db, run, before)
        # The first event gets a new storage ID. Both map entries keep their IDs.
        events = [{"text": "новый", "flags": [False, None]}, "kept"]
        graph_records.write(
            db,
            "first",
            [
                Collection("run", "events", events),
                Collection("plan", "events", {"b": 2, "a": 1}),
                Collection("run", "empty", []),
                Collection("run", "count", 2),
            ],
        )

    with database(tmp_path) as db:
        statements: list[str] = []
        db.set_trace_callback(statements.append)
        actual = graph_records.read(db, "first")
        db.set_trace_callback(None)
        assert actual == {
            ("run", "events"): events,
            ("plan", "events"): {"b": 2, "a": 1},
            ("run", "empty"): [],
            ("run", "count"): 2,
        }
        assert list(actual["plan", "events"]) == ["b", "a"]
        assert graph_records.read(db, "first", domain="run", name="events") == {
            ("run", "events"): events
        }
        assert graph_records.read(db, "second", domain="run") == {
            ("run", "events"): ["old", "kept"]
        }
        (query,) = [sql for sql in statements if "graph_fields" in sql]
        plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + query)]
        assert all("TEMP B-TREE" not in step for step in plan), plan

        db.execute("UPDATE graph_fields SET parent = ordinal WHERE ordinal = 1")
        with pytest.raises(Invalid, match="graph field ownership"):
            graph_records.read(db, "first")
