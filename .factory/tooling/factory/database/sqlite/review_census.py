"""Read compact ledger event references before opening individual verified run archives."""

from pathlib import Path

from factory.database.sqlite import workflow_db
from factory.runtime.retro.overview import Overview, SourceEvent


def census(root: Path, project: str) -> Overview:
    result = Overview()
    # Ledger record IDs reflect insertion order, including late events and equal source times.
    with workflow_db.database(root) as db:
        db.execute("BEGIN")
        for run, seq, index, stamp, kind in db.execute(
            """
            SELECT r.run_id,rec.id,rec.ordinal,t.value,k.value
            FROM runs r JOIN graph_records rec ON rec.run_id=r.run_id
              AND rec.domain='run' AND rec.collection='events'
            JOIN graph_fields t ON t.record_id=rec.id AND t.parent=0 AND t.name='at'
            JOIN graph_fields k ON k.record_id=rec.id AND k.parent=0 AND k.name='event'
            LEFT JOIN graph_fields d ON d.record_id=rec.id AND d.parent=0 AND d.name='decision'
            WHERE r.project_id=? AND (r.workspace=? OR EXISTS (
                SELECT 1 FROM history_bindings b WHERE b.run_id=r.run_id
                   AND b.source=r.workspace AND b.target=?))
              AND (EXISTS (SELECT 1 FROM closed_runs c WHERE c.run_id=r.run_id)
                   OR r.current=1 AND r.status='active' AND r.sha256 IS NULL
                      AND k.value<>'archived')
              AND (k.value IN ('archived','approval_resumed','source_prerequisite_resolved',
                 'task_resumed')
                OR k.value='correction_decided' AND d.value IN ('human','blocked')
                OR k.value='finished' AND d.value='await_approval')
            ORDER BY rec.id
            """,
            (project, str(root.resolve()), str(root.resolve())),
        ):
            result.events.append(
                SourceEvent(
                    run_id=run,
                    sequence=seq,
                    at=float(stamp),
                    kind=kind,
                    reference=f"{run}/events/{index}",
                )
            )
    return result
