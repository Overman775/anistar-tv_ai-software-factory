"""Role-specific managed Review submission schemas built from wire contracts."""

from typing import Any

from factory.review import reviewer_jobs
from factory.review.protocol.contracts import PacketSchema
from factory.review.protocol.evidence import EVIDENCE
from factory.review.protocol.lenses import FINDING, LENS_GATE, LENS_RESULT
from factory.review.protocol.qa import DISMISSAL, MERGE, OVERRIDE, QA_RESULT


def _add(definitions: dict[str, Any], name: str, schema: dict[str, Any]) -> None:
    definitions.update(schema.pop("$defs", {}))
    definitions[name] = schema


def _reference(name: str) -> dict[str, str]:
    return {"$ref": f"#/$defs/{name}"}


def _definitions() -> dict[str, Any]:
    definitions: dict[str, Any] = {}
    for name, adapter in (
        ("Evidence", EVIDENCE),
        ("Finding", FINDING),
        ("LensGate", LENS_GATE),
        ("LensResult", LENS_RESULT),
        ("QA", QA_RESULT),
        ("Dismissal", DISMISSAL),
        ("ManualMerge", MERGE),
        ("SeverityOverride", OVERRIDE),
    ):
        _add(definitions, name, adapter.json_schema(schema_generator=PacketSchema))
    definitions["Finding"]["properties"]["evidence"]["items"] = _reference("Evidence")
    definitions["LensGate"]["properties"]["evidence"]["items"] = _reference("Evidence")
    definitions["LensResult"]["properties"]["gates"]["items"] = _reference("LensGate")
    definitions["LensResult"]["properties"]["findings"]["items"] = _reference("Finding")
    qa = definitions["QA"]["properties"]
    for field, name in (
        ("added_findings", "Finding"),
        ("dismissals", "Dismissal"),
        ("severity_overrides", "SeverityOverride"),
        ("manual_merges", "ManualMerge"),
    ):
        qa[field]["items"] = _reference(name)
    return definitions


def _prune(schema: dict[str, Any], definitions: dict[str, Any]) -> dict[str, Any]:
    pending: list[object] = [schema]
    used: set[str] = set()
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "$ref" and isinstance(item, str) and item.startswith("#/$defs/"):
                    name = item.removeprefix("#/$defs/")
                    if name not in used:
                        used.add(name)
                        pending.append(definitions[name])
                else:
                    pending.append(item)
        elif isinstance(value, list):
            pending.extend(value)
    return {**schema, "$defs": {name: value for name, value in definitions.items() if name in used}}


def main_schema(operations: list[int], *, questions: bool) -> dict[str, Any]:
    definitions = _definitions()
    properties: dict[str, Any] = {
        "reports": {"type": "array", "items": _reference("LensResult")},
    }
    required = ["reports"]
    if operations:
        properties["test_context"] = {
            "type": "object",
            "properties": {
                str(operation): {
                    "type": "object",
                    "properties": {
                        "relation": {"enum": ["explained", "unclear"]},
                        "reason": {"type": "string", "pattern": r"\S"},
                    },
                    "required": ["relation", "reason"],
                    "additionalProperties": False,
                }
                for operation in operations
            },
            "required": [str(operation) for operation in operations],
            "additionalProperties": False,
        }
        required.append("test_context")
    if questions:
        for name, adapter in (
            ("EvidenceQuestion", reviewer_jobs.QUESTION),
            ("QuestionAnswer", reviewer_jobs.ANSWER),
        ):
            _add(definitions, name, adapter.json_schema(schema_generator=PacketSchema))
        properties["questions"] = {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question": _reference("EvidenceQuestion"),
                    "assessment": _reference("QuestionAnswer"),
                },
                "required": ["question", "assessment"],
                "additionalProperties": False,
            },
        }
    return _prune(
        {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        definitions,
    )


def qa_schema() -> dict[str, Any]:
    definitions = _definitions()
    qa = definitions.pop("QA")
    return _prune(qa, definitions)
