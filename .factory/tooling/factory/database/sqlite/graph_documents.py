"""Immutable typed graph inputs and handoffs, addressed by kind and content identity."""

import json
import math
import sqlite3

from factory.runtime.workflow_core import Invalid, graph_identity, require


def _validate(value: object) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            require(type(key) is str, "Graph input object keys must be text")
            _validate(child)
    elif isinstance(value, list):
        for child in value:
            _validate(child)
    elif type(value) is int:
        require(-(1 << 63) <= value < (1 << 63), "Graph input integer is out of range")
    elif type(value) is float:
        require(math.isfinite(value), "Graph input number must be finite")
    else:
        require(value is None or type(value) in {bool, str}, "Unsupported graph input type")


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        require(key not in result, "Duplicate graph input object key")
        result[key] = value
    return result


def _reject_constant(_: str) -> object:
    raise Invalid("Graph input number must be finite")


def _decode(kind: str, key: str, payload: str) -> object:
    try:
        value: object = json.loads(
            payload, object_pairs_hook=_object, parse_constant=_reject_constant
        )
        _validate(value)
        require(graph_identity([kind, value]) == key, "Graph input digest mismatch")
        return value
    except Invalid:
        raise
    except (ValueError, RecursionError) as exc:
        raise Invalid("Invalid graph input JSON") from exc


def _insert(db: sqlite3.Connection, kind: str, key: str, payload: str, value: object) -> None:
    if not db.execute(
        "INSERT INTO graph_documents(id,kind,payload) VALUES (?,?,?) ON CONFLICT(id) DO NOTHING",
        (key, kind, payload),
    ).rowcount:
        previous = read(db, kind, key)
        # Sorted JSON compares types and signed zero while ignoring object key order.
        require(
            json.dumps(previous, sort_keys=True) == json.dumps(value, sort_keys=True),
            "Graph input content mismatch",
        )


def write(db: sqlite3.Connection, kind: str, value: object) -> str:
    try:
        _validate(value)
        payload = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        key = graph_identity([kind, value])
    except (UnicodeError, RecursionError) as exc:
        raise Invalid("Invalid graph input JSON") from exc
    import_document(db, kind, key, payload)
    return key


def import_document(db: sqlite3.Connection, kind: str, key: str, payload: str) -> None:
    """Verify a source row and preserve the first representation of its document."""
    _insert(db, kind, key, payload, _decode(kind, key, payload))


def read(db: sqlite3.Connection, kind: str, key: str) -> object:
    row = db.execute(
        "SELECT payload FROM graph_documents WHERE id=? AND kind=?", (key, kind)
    ).fetchone()
    require(row is not None, "Unknown graph input for this operation")
    assert row is not None
    return _decode(kind, key, row[0])
