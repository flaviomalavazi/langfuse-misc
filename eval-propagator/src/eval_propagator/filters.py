"""Local validation of evaluation-rule filters, mirroring the Langfuse public API contract.

Catching these in CI means a bad filter fails the pull request, not the deploy to 40 projects.
"""

from __future__ import annotations

from typing import Any

OPERATORS = {
    "string": {"=", "contains", "does not contain", "starts with", "ends with", "is not empty"},
    "number": {"=", ">", "<", ">=", "<="},
    "datetime": {"=", ">", "<", ">=", "<="},
    "stringOptions": {"any of", "none of"},
    "categoryOptions": {"any of", "none of"},
    "arrayOptions": {"any of", "none of", "all of"},
    "stringObject": {"=", "contains", "does not contain", "starts with", "ends with", "is set", "is not set"},
    "numberObject": {"=", ">", "<", ">=", "<="},
    "boolean": {"=", "<>"},
    "null": {"is null", "is not null"},
}

# column -> filter type, for observation rules
OBSERVATION_COLUMNS = {
    "type": "stringOptions",
    "name": "stringOptions",
    "environment": "stringOptions",
    "level": "stringOptions",
    "version": "string",
    "release": "string",
    "statusMessage": "string",
    "providedModelName": "string",
    "promptName": "string",
    "traceName": "stringOptions",
    "userId": "string",
    "sessionId": "string",
    "tags": "arrayOptions",
    "metadata": "stringObject",
    "isRootObservation": "boolean",
    "parentObservationId": "null",
    "experimentId": "stringOptions",
    "isExperimentItemRootSpan": "boolean",
    "calledToolNames": "arrayOptions",
    "toolCalls": "number",
    "datasetId": "stringOptions",
}

TRACE_COLUMNS = {
    k: OBSERVATION_COLUMNS[k]
    for k in ["traceName", "userId", "sessionId", "tags", "metadata", "name", "type", "environment", "version",
              "release", "level", "statusMessage", "providedModelName", "promptName", "isRootObservation"]
}
TRACE_OPERATORS = {
    "string": {"=", "contains", "starts with", "ends with", "is not empty"},
    "stringOptions": {"any of"},
    "arrayOptions": {"any of", "all of"},
    "stringObject": {"=", "contains", "starts with", "ends with", "is set"},
    "boolean": {"="},
}

OBSERVATION_TYPES = {"SPAN", "EVENT", "GENERATION", "AGENT", "TOOL", "CHAIN", "RETRIEVER", "EVALUATOR", "EMBEDDING",
                     "GUARDRAIL"}
LEVELS = {"DEBUG", "DEFAULT", "WARNING", "ERROR"}


def validate_filters(filters: list[dict[str, Any]], target: str) -> list[str]:
    errs: list[str] = []
    columns = TRACE_COLUMNS if target == "trace" else OBSERVATION_COLUMNS
    for i, f in enumerate(filters):
        where = f"filter[{i}]"
        ftype, col, op = f.get("type"), f.get("column"), f.get("operator")
        if ftype not in OPERATORS:
            errs.append(f"{where}: unknown filter type '{ftype}'")
            continue
        if col not in columns:
            errs.append(f"{where}: column '{col}' is not supported on {target} rules")
            continue
        if columns[col] != ftype:
            errs.append(f"{where}: column '{col}' requires type '{columns[col]}', got '{ftype}'")
        allowed = (TRACE_OPERATORS.get(ftype, set()) if target == "trace" else OPERATORS[ftype])
        if op not in allowed:
            errs.append(f"{where}: operator '{op}' is not allowed for type '{ftype}' on {target} rules")
        if ftype in ("stringObject", "numberObject") and not f.get("key"):
            errs.append(f"{where}: '{col}' filters need a 'key'")
        if "value" not in f and ftype != "null":
            errs.append(f"{where}: missing 'value'")
            continue
        v = f.get("value")
        if ftype in ("stringOptions", "arrayOptions", "categoryOptions"):
            if not isinstance(v, list) or not v:
                errs.append(f"{where}: '{ftype}' needs a non-empty list value")
            elif col == "type" and not set(v) <= OBSERVATION_TYPES:
                errs.append(f"{where}: unknown observation types {sorted(set(v) - OBSERVATION_TYPES)}")
            elif col == "level" and not set(v) <= LEVELS:
                errs.append(f"{where}: unknown levels {sorted(set(v) - LEVELS)}")
        elif ftype == "boolean" and not isinstance(v, bool):
            errs.append(f"{where}: boolean filters need true/false")
        elif ftype in ("number", "numberObject") and (isinstance(v, bool) or not isinstance(v, (int, float))):
            errs.append(f"{where}: number filters need a numeric value")
        elif ftype in ("string", "stringObject") and not isinstance(v, str):
            errs.append(f"{where}: string filters need a string value")
    return errs
