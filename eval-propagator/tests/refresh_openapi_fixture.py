"""Refresh tests/fixtures/langfuse_openapi_subset.json from the live Langfuse OpenAPI spec.

    python tests/refresh_openapi_fixture.py [URL]

Keeps only the schemas reachable from the request/response types the propagator uses.
"""

import datetime as dt
import json
import sys
from pathlib import Path

import requests
import yaml

URL = sys.argv[1] if len(sys.argv) > 1 else "https://cloud.langfuse.com/generated/api/openapi.yml"
ROOTS = ["CreateEvaluatorRequest", "UpdateEvaluatorRequest", "CreateEvaluationRuleRequest",
         "UpdateEvaluationRuleRequest", "Evaluator", "EvaluationRule"]

spec = yaml.safe_load(requests.get(URL, timeout=60).text)
schemas = spec["components"]["schemas"]
keep: set[str] = set()


def collect(name: str) -> None:
    if name in keep:
        return
    keep.add(name)

    def walk(o):
        if isinstance(o, dict):
            if "$ref" in o:
                collect(o["$ref"].split("/")[-1])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(schemas[name])


def strip(o):
    if isinstance(o, dict):
        return {k: strip(v) for k, v in o.items() if not (k in ("description", "example") and isinstance(v, str))}
    if isinstance(o, list):
        return [strip(x) for x in o]
    return o


for r in ROOTS:
    collect(r)
out = {"source": URL, "retrieved": dt.date.today().isoformat(), "schemas": {n: strip(schemas[n]) for n in sorted(keep)}}
path = Path(__file__).parent / "fixtures" / "langfuse_openapi_subset.json"
path.write_text(json.dumps(out, indent=1))
print(f"wrote {len(keep)} schemas to {path}")
