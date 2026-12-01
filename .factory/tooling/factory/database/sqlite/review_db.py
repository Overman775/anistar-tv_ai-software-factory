"""Physical storage for new Code Review runs."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from factory.database.sqlite.layout import check_layout, preflight_recovery
from factory.database.sqlite.workflow_schema import REVIEW_SCHEMA
from factory.runtime.workflow_core import Invalid, relative, require
from factory.runtime.workspace import controlling_checkout as control_root

DATABASE = ".factory/memory/code-review.sqlite3"


@contextmanager
def database(
    root: Path, *, create: bool = False, write: bool = False
) -> Iterator[sqlite3.Connection]:
    root = control_root(root)
    path = relative(root, DATABASE).absolute()
    for suffix in ("-wal", "-shm", "-journal"):
        relative(root, DATABASE + suffix)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    else:
        require(path.is_file(), "Code Review database is missing; restore it before resuming")
    mode = "rwc" if create else "rw" if write else "ro"
    try:
        if write or create:
            preflight_recovery(path, REVIEW_SCHEMA, "Code Review database", 5)
        with closing(sqlite3.connect(path.as_uri() + f"?mode={mode}", uri=True)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            check_layout(db, REVIEW_SCHEMA, "Code Review database", initialize=create)
            if db.in_transaction:
                db.commit()
            yield db
    except sqlite3.Error as exc:
        raise Invalid(f"Code Review database: {exc}") from exc
