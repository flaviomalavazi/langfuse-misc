"""Apply a ProjectPlan against a Langfuse project and record every change in the ledger."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from .client import LangfuseApi
from .errors import LangfuseApiError
from .ledger import Ledger
from .normalize import definition_hash
from .planner import Action, ProjectPlan

log = logging.getLogger(__name__)


@dataclass
class ApplyResult:
    project: str
    applied: list[dict[str, Any]] = field(default_factory=list)
    failed: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failed


def _resolve_assignments(body: dict[str, Any], ids: dict[tuple[str, int], str]) -> dict[str, Any]:
    out = dict(body)
    assignments = []
    for a in body.get("evaluatorAssignments", []):
        eid = a["evaluatorId"]
        if eid.startswith("<new:"):
            key, major = eid[5:-1].split("@v")
            resolved = ids.get((key, int(major)))
            if not resolved:
                raise RuntimeError(f"evaluator {key}@v{major} was not created, cannot attach rule")
            a = {**a, "evaluatorId": resolved}
        assignments.append(a)
    out["evaluatorAssignments"] = assignments
    return out


def apply_plan(api: LangfuseApi, plan: ProjectPlan, ledger: Optional[Ledger]) -> ApplyResult:
    res = ApplyResult(project=plan.project)
    ids = dict(plan.live_evaluator_ids)
    failed_keys: set[tuple[Any, Any]] = set()

    for a in plan.runnable:
        if a.is_rule and (a.key, a.major) in failed_keys:
            res.failed.append({"action": a.kind, "name": a.name, "error": "skipped: its evaluator failed"})
            continue
        try:
            entry = _run(api, a, ids, res)
        except (LangfuseApiError, RuntimeError) as e:
            log.error("[%s] %s %s failed: %s", plan.project, a.kind, a.name, e)
            res.failed.append({"action": a.kind, "name": a.name, "error": str(e)})
            if not a.is_rule:
                failed_keys.add((a.key, a.major))
            continue
        res.applied.append(entry)
        if ledger is not None:
            ledger.record(project=plan.project, **entry)
    return res


def _run(api: LangfuseApi, a: Action, ids: dict[tuple[str, int], str], res: ApplyResult) -> dict[str, Any]:
    base = {"action": a.kind, "name": a.name, "key": a.key, "major": a.major, "version": a.version,
            "reason": a.reason, "changes": a.changes}

    if a.kind in ("create_evaluator", "update_evaluator"):
        out = api.create_evaluator(a.body) if a.kind == "create_evaluator" else api.update_evaluator(
            a.target_id, a.body)  # type: ignore[arg-type]
        ids[(a.key, a.major)] = out["id"]  # type: ignore[index]
        returned = definition_hash(out) if out.get("type") else None
        if returned and returned != a.def_hash:
            res.warnings.append(
                f"{a.name}: Langfuse stored the definition in a form that hashes differently "
                f"({returned} vs {a.def_hash}). Check normalize.py, or the next run will see a false change."
            )
        if out.get("status") == "paused":
            res.warnings.append(f"{a.name} is paused after {a.kind}: {out.get('pausedMessage')}")
        return {**base, "evaluatorId": out["id"], "langfuseVersion": out.get("version"),
                "langfuseVersionId": out.get("versionId"), "definitionHash": a.def_hash}

    if a.kind == "update_evaluator_metadata":
        out = api.update_evaluator(a.target_id, a.body)  # type: ignore[arg-type]
        return {**base, "evaluatorId": a.target_id, "langfuseVersion": out.get("version"),
                "definitionHash": a.def_hash}

    if a.kind == "create_rule":
        out = api.create_rule(_resolve_assignments(a.body, ids))
        return {**base, "ruleId": out["id"], "evaluatorId": out["evaluatorAssignments"][0]["evaluatorId"]
                if out.get("evaluatorAssignments") else None}

    if a.kind == "replace_rule":
        api.delete_rule(a.target_id)  # type: ignore[arg-type]
        out = api.create_rule(_resolve_assignments(a.body, ids))
        return {**base, "ruleId": out["id"], "replacedRuleId": a.target_id}

    if a.kind == "update_rule":
        out = api.update_rule(a.target_id, _resolve_assignments(a.body, ids))  # type: ignore[arg-type]
        return {**base, "ruleId": a.target_id}

    if a.kind == "disable_rule":
        api.update_rule(a.target_id, {"enabled": False})  # type: ignore[arg-type]
        return {**base, "ruleId": a.target_id}

    if a.kind == "delete_rule":
        api.delete_rule(a.target_id)  # type: ignore[arg-type]
        return {**base, "ruleId": a.target_id}

    if a.kind == "delete_evaluator":
        api.delete_evaluator(a.target_id)  # type: ignore[arg-type]
        return {**base, "evaluatorId": a.target_id}

    raise RuntimeError(f"unknown action {a.kind}")
