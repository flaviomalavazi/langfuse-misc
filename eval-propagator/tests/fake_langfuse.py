"""In-memory stand-in for one Langfuse project's evaluator and evaluation-rule API.

It reproduces the behaviour the propagator relies on (stable ids, a new version per definition change,
metadata-only updates without a version, immutable rule targets, assignment bookkeeping, deletes keeping
scores) and validates every request body against the vendored OpenAPI schemas.
"""

from __future__ import annotations

import copy
import datetime as dt
import itertools
from typing import Any

from eval_propagator.errors import LangfuseApiError
from eval_propagator.normalize import definition_of

from . import schema

_ids = itertools.count(1)
DEF_FIELDS = {
    "llm_as_judge": ["prompt", "modelConfig", "variableMapping", "outputDefinition"],
    "code": ["sourceCode", "sourceCodeLanguage"],
}


def _now(clock: list[dt.datetime]) -> str:
    clock[0] += dt.timedelta(minutes=1)
    return clock[0].isoformat().replace("+00:00", "Z")


class FakeLangfuse:
    def __init__(self, providers=("openai", "litellm")):
        self.evaluators: dict[str, dict[str, Any]] = {}
        self.versions: dict[str, list[dict[str, Any]]] = {}
        self.rules: dict[str, dict[str, Any]] = {}
        self.connections = [{"id": f"c{i}", "provider": p} for i, p in enumerate(providers)]
        self.calls: list[tuple[str, str]] = []
        self.clock = [dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)]
        self.fail_on: set[tuple[str, str]] = set()  # (method, name) pairs that should fail

    # ------------------------------------------------------------- helpers
    def _maybe_fail(self, method: str, name: str) -> None:
        if (method, name) in self.fail_on:
            raise LangfuseApiError(method, "/fake", 400, f"forced failure for {name}")

    def _definition(self, body: dict[str, Any]) -> dict[str, Any]:
        d = {"type": body["type"]}
        for f in DEF_FIELDS[body["type"]]:
            d[f] = copy.deepcopy(body.get(f))
        if d["type"] == "llm_as_judge":
            p = d["prompt"]
            d["prompt"] = [{"role": "user", "content": p}] if isinstance(p, str) else p
        return d

    def _view(self, ev: dict[str, Any]) -> dict[str, Any]:
        v = copy.deepcopy(ev)
        v["evaluationRuleAssignments"] = [
            {"evaluationRuleId": r["id"]}
            for r in self.rules.values()
            if any(a["evaluatorId"] == ev["id"] for a in r["evaluatorAssignments"])
        ]
        return v

    # ------------------------------------------------------------- evaluators
    def list_evaluators(self):
        self.calls.append(("GET", "evaluators"))
        return [self._view(e) for e in self.evaluators.values()]

    def create_evaluator(self, body):
        schema.validate("CreateEvaluatorRequest", body)
        self._maybe_fail("POST", body["name"])
        self.calls.append(("POST", body["name"]))
        eid = f"ev{next(_ids)}"
        ts = _now(self.clock)
        d = self._definition(body)
        ev = {"id": eid, "name": body["name"], "description": body.get("description"), "status": "active",
              "pausedAt": None, "pausedReason": None, "pausedMessage": None, "createdAt": ts, "updatedAt": ts,
              "version": 1, "versionId": f"{eid}-v1", "versionCreatedAt": ts, **d}
        self.evaluators[eid] = ev
        self.versions[eid] = [{"id": f"{eid}-v1", "version": 1, "createdAt": ts, "createdBy": None,
                               **copy.deepcopy(d)}]
        return self._view(ev)

    def update_evaluator(self, eid, body):
        schema.validate("UpdateEvaluatorRequest", body)
        ev = self.evaluators[eid]
        self._maybe_fail("PATCH", ev["name"])
        self.calls.append(("PATCH", ev["name"]))
        ts = _now(self.clock)
        if "type" in body:
            if body["type"] != ev["type"]:
                raise LangfuseApiError("PATCH", "/evaluators", 400, "type cannot change")
            d = self._definition(body)
            if definition_of(d) != definition_of(ev):
                ev.update(d)
                ev["version"] += 1
                ev["versionId"] = f"{eid}-v{ev['version']}"
                ev["versionCreatedAt"] = ts
                self.versions[eid].append({"id": ev["versionId"], "version": ev["version"], "createdAt": ts,
                                           "createdBy": None, **copy.deepcopy(d)})
        for k in ("name", "description"):
            if k in body:
                ev[k] = body[k]
        ev["updatedAt"] = ts
        return self._view(ev)

    def delete_evaluator(self, eid):
        self._maybe_fail("DELETE", self.evaluators[eid]["name"])
        self.calls.append(("DELETE", self.evaluators[eid]["name"]))
        del self.evaluators[eid]
        for r in self.rules.values():
            r["evaluatorAssignments"] = [a for a in r["evaluatorAssignments"] if a["evaluatorId"] != eid]
            if not r["evaluatorAssignments"]:
                r["enabled"] = False
        return {"id": eid}

    def list_evaluator_versions(self, eid):
        return list(reversed(self.versions[eid]))

    # ------------------------------------------------------------- rules
    def list_rules(self):
        self.calls.append(("GET", "rules"))
        return copy.deepcopy(list(self.rules.values()))

    def create_rule(self, body):
        schema.validate("CreateEvaluationRuleRequest", body)
        self._maybe_fail("POST", body["name"])
        self.calls.append(("POST", body["name"]))
        for a in body["evaluatorAssignments"]:
            if a["evaluatorId"] not in self.evaluators:
                raise LangfuseApiError("POST", "/evaluation-rules", 404, f"evaluator {a['evaluatorId']} not found")
        if body["enabled"] and not body["evaluatorAssignments"]:
            raise LangfuseApiError("POST", "/evaluation-rules", 400, "enabled rule needs an assignment")
        rid = f"rule{next(_ids)}"
        ts = _now(self.clock)
        rule = {"id": rid, "name": body["name"], "target": body.get("target", "observation"),
                "enabled": body["enabled"], "sampling": body.get("sampling", 1.0),
                "filter": copy.deepcopy(body.get("filter") or []),
                "evaluatorAssignments": [{"evaluatorId": a["evaluatorId"],
                                          "variableMapping": copy.deepcopy(a.get("variableMapping"))}
                                         for a in body["evaluatorAssignments"]],
                "createdBy": None, "createdAt": ts, "updatedAt": ts}
        self.rules[rid] = rule
        return copy.deepcopy(rule)

    def update_rule(self, rid, body):
        schema.validate("UpdateEvaluationRuleRequest", body)
        r = self.rules[rid]
        self._maybe_fail("PATCH", r["name"])
        self.calls.append(("PATCH", r["name"]))
        if "target" in body:
            raise LangfuseApiError("PATCH", "/evaluation-rules", 400, "target cannot change")
        for k in ("name", "enabled", "sampling", "filter"):
            if k in body and body[k] is not None:
                r[k] = copy.deepcopy(body[k])
        if body.get("evaluatorAssignments") is not None:
            r["evaluatorAssignments"] = [{"evaluatorId": a["evaluatorId"],
                                          "variableMapping": copy.deepcopy(a.get("variableMapping"))}
                                         for a in body["evaluatorAssignments"]]
        r["updatedAt"] = _now(self.clock)
        return copy.deepcopy(r)

    def delete_rule(self, rid):
        self.calls.append(("DELETE", self.rules[rid]["name"]))
        del self.rules[rid]
        return {"id": rid}

    def list_llm_connections(self):
        return copy.deepcopy(self.connections)

    # ------------------------------------------------------------- test conveniences
    def by_name(self, name):
        return next(e for e in self.evaluators.values() if e["name"] == name)

    def rule_by_name(self, name):
        return next(r for r in self.rules.values() if r["name"] == name)

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]
