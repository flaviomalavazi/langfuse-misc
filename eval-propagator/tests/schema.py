"""Validate request bodies against the Langfuse OpenAPI schemas (subset vendored in fixtures/).

OpenAPI 3.0 -> JSON Schema conversion: `nullable` becomes an anyOf with null, `$ref` points at `$defs`,
and `oneOf` becomes `anyOf` (the update request's metadata-only branch overlaps the full-definition branches).
We also reject properties that no schema branch declares, which OpenAPI alone would allow.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

import jsonschema

SPEC = json.loads((Path(__file__).parent / "fixtures" / "langfuse_openapi_subset.json").read_text())["schemas"]


def _convert(o: Any) -> Any:
    if isinstance(o, list):
        return [_convert(x) for x in o]
    if not isinstance(o, dict):
        return o
    o = dict(o)
    nullable = o.pop("nullable", False)
    o.pop("title", None)
    if "$ref" in o:
        o["$ref"] = "#/$defs/" + o["$ref"].split("/")[-1]
    if "oneOf" in o:
        o["anyOf"] = o.pop("oneOf")
    out = {k: _convert(v) for k, v in o.items()}
    if nullable:
        return {"anyOf": [out, {"type": "null"}]}
    return out


DEFS = {k: _convert(v) for k, v in SPEC.items()}


def _props(name_or_schema: Any, seen=None) -> set[str]:
    seen = seen or set()
    sch = SPEC[name_or_schema] if isinstance(name_or_schema, str) else name_or_schema
    props = set((sch.get("properties") or {}).keys())
    for key in ("allOf", "oneOf", "anyOf"):
        for sub in sch.get(key, []) or []:
            if "$ref" in sub:
                ref = sub["$ref"].split("/")[-1]
                if ref not in seen:
                    seen.add(ref)
                    props |= _props(ref, seen)
            else:
                props |= _props(sub, seen)
    return props


@functools.lru_cache(maxsize=None)
def _validator(schema_name: str):
    schema = {"$defs": DEFS, "$ref": f"#/$defs/{schema_name}"}
    return jsonschema.Draft202012Validator(schema)


def validate(schema_name: str, body: dict[str, Any]) -> None:
    _validator(schema_name).validate(body)
    unknown = set(body) - _props(schema_name)
    if unknown:
        raise jsonschema.ValidationError(f"{schema_name}: unknown properties {sorted(unknown)}")
    for a in body.get("evaluatorAssignments") or []:
        bad = set(a) - _props("EvaluationRuleEvaluatorAssignmentInput")
        if bad:
            raise jsonschema.ValidationError(f"assignment: unknown properties {sorted(bad)}")
