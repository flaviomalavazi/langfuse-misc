"""Compare desired state with what is live in a Langfuse project and produce an ordered action plan."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .desired import DesiredProject, DesiredRule
from .normalize import definition_hash, definition_of, parse_marker, rule_state

# Execution order of action kinds.
ORDER = [
    "create_evaluator",
    "update_evaluator",
    "update_evaluator_metadata",
    "replace_rule",
    "create_rule",
    "update_rule",
    "disable_rule",
    "delete_rule",
    "delete_evaluator",
]


@dataclass
class Action:
    kind: str
    project: str
    name: str
    key: Optional[str] = None
    major: Optional[int] = None
    target_id: Optional[str] = None  # live object id (updates/deletes)
    body: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    changes: list[str] = field(default_factory=list)
    blocked: Optional[str] = None  # why the action will not run
    def_hash: Optional[str] = None
    rule: Optional[DesiredRule] = None
    version: Optional[str] = None  # catalog version tag of the evaluator this action deploys

    @property
    def is_rule(self) -> bool:
        return self.kind.endswith("_rule")

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "project": self.project,
            "name": self.name,
            "key": self.key,
            "major": self.major,
            "targetId": self.target_id,
            "reason": self.reason,
            "changes": self.changes,
            "blocked": self.blocked,
            "definitionHash": self.def_hash,
            "version": self.version,
        }


@dataclass
class ProjectPlan:
    project: str
    actions: list[Action] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    live_evaluator_ids: dict[tuple[str, int], str] = field(default_factory=dict)
    in_sync: list[str] = field(default_factory=list)

    @property
    def runnable(self) -> list[Action]:
        return sorted((a for a in self.actions if not a.blocked), key=lambda a: ORDER.index(a.kind))

    @property
    def blocked(self) -> list[Action]:
        return [a for a in self.actions if a.blocked]

    @property
    def has_changes(self) -> bool:
        return bool(self.actions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "actions": [a.to_dict() for a in sorted(self.actions, key=lambda a: ORDER.index(a.kind))],
            "warnings": self.warnings,
            "errors": self.errors,
            "inSync": self.in_sync,
        }


@dataclass
class PlanOptions:
    on_drift: str = "overwrite"  # overwrite | fail | skip
    removal_mode: str = "disable"  # disable | delete
    prune: bool = False  # allow deletes regardless of removal_mode
    adopt: bool = False  # take over unmanaged evaluators that already use a platform name


def _diff_definition(live: dict[str, Any], desired_body: dict[str, Any]) -> list[str]:
    a, b = definition_of(live), definition_of(desired_body)
    return [f"{k} changed" for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)]


def _diff_rule(live_state: dict[str, Any], desired_state: dict[str, Any]) -> list[str]:
    out = []
    for k in ["enabled", "sampling", "filter", "evaluatorAssignments"]:
        if live_state.get(k) != desired_state.get(k):
            if k in ("enabled", "sampling"):
                out.append(f"{k}: {live_state.get(k)} -> {desired_state.get(k)}")
            else:
                out.append(f"{k} changed")
    return out


def _rule_body(dr: DesiredRule, evaluator_id: str, include_target: bool) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": dr.name,
        "enabled": dr.enabled,
        "sampling": dr.sampling,
        "filter": dr.filter,
        "evaluatorAssignments": [{"evaluatorId": evaluator_id, "variableMapping": dr.variableMapping}],
    }
    if include_target:
        body["target"] = dr.target
    return body


def _live_rule_target(rule: dict[str, Any]) -> str:
    return rule.get("target") or "observation"


def plan_project(
    desired: DesiredProject,
    live_evaluators: list[dict[str, Any]],
    live_rules: list[dict[str, Any]],
    llm_connections: Optional[list[dict[str, Any]]],
    opts: PlanOptions,
) -> ProjectPlan:
    pname = desired.project.name
    plan = ProjectPlan(project=pname, warnings=list(desired.warnings))

    # ---------------------------------------------------------------- index live state
    managed: dict[tuple[str, int], list[dict[str, Any]]] = {}
    unmanaged_by_name: dict[str, list[dict[str, Any]]] = {}
    for ev in live_evaluators:
        mk = parse_marker(ev.get("description"))
        if mk:
            managed.setdefault((mk["key"], mk["major"]), []).append({**ev, "_marker": mk})
        else:
            unmanaged_by_name.setdefault(ev["name"], []).append(ev)
    for k, evs in managed.items():
        evs.sort(key=lambda e: e.get("createdAt") or "")
        if len(evs) > 1:
            plan.warnings.append(
                f"{len(evs)} managed evaluators carry the marker for {k[0]}@v{k[1]}; managing {evs[0]['id']}, "
                f"the others ({', '.join(e['id'] for e in evs[1:])}) are treated as leftovers"
            )

    managed_ids = {evs[0]["id"]: k for k, evs in managed.items()}
    leftover_ids = {e["id"]: k for k, evs in managed.items() for e in evs[1:]}

    providers = {c.get("provider") for c in (llm_connections or [])}

    def evaluator_name_of(key_major: tuple[str, int]) -> Optional[str]:
        evs = managed.get(key_major)
        return evs[0]["name"] if evs else None

    def rules_of(evaluator_id: str) -> list[dict[str, Any]]:
        return [
            r
            for r in live_rules
            if any(a.get("evaluatorId") == evaluator_id for a in r.get("evaluatorAssignments") or [])
        ]

    claimed_rule_ids: set[str] = set()
    blocked_keys: set[tuple[str, int]] = set()

    # ---------------------------------------------------------------- evaluators
    for de in desired.evaluators:
        km = (de.key, de.major)
        body_mc = de.body.get("modelConfig")
        if de.body["type"] == "llm_as_judge" and llm_connections is not None:
            if body_mc and body_mc["provider"] not in providers:
                plan.errors.append(
                    f"{de.name}: modelConfig provider '{body_mc['provider']}' has no LLM connection in this project "
                    f"(available: {sorted(p for p in providers if p) or 'none'})"
                )
                blocked_keys.add(km)
                continue
            if not body_mc and not providers:
                plan.warnings.append(
                    f"{de.name}: uses the project's default evaluation model, but the project has no LLM connection"
                )

        live = (managed.get(km) or [None])[0]
        if live is None:
            same_name = unmanaged_by_name.get(de.name, [])
            if same_name and not opts.adopt:
                plan.actions.append(
                    Action(
                        "create_evaluator", pname, de.name, de.key, de.major, version=de.version, body=de.body, def_hash=de.def_hash,
                        reason="not deployed yet",
                        blocked=f"an unmanaged evaluator named '{de.name}' already exists "
                        f"({same_name[0]['id']}); rename it or re-run with --adopt",
                    )
                )
                blocked_keys.add(km)
                continue
            if same_name and opts.adopt:
                target = same_name[0]
                plan.actions.append(
                    Action(
                        "update_evaluator", pname, de.name, de.key, de.major, version=de.version, target_id=target["id"], body=de.body,
                        def_hash=de.def_hash, reason="adopting existing unmanaged evaluator",
                        changes=_diff_definition(target, de.body) + ["ownership marker added"],
                    )
                )
                plan.live_evaluator_ids[km] = target["id"]
                managed_ids[target["id"]] = km
                managed[km] = [{**target, "_marker": None}]
                continue
            plan.actions.append(
                Action("create_evaluator", pname, de.name, de.key, de.major, version=de.version, body=de.body, def_hash=de.def_hash,
                       reason="not deployed yet")
            )
            continue

        plan.live_evaluator_ids[km] = live["id"]
        if live.get("type") != de.body["type"]:
            plan.actions.append(
                Action(
                    "update_evaluator", pname, de.name, de.key, de.major, version=de.version, target_id=live["id"], body=de.body,
                    blocked=f"live evaluator is type '{live.get('type')}' but the catalog says '{de.body['type']}'; "
                    "Langfuse cannot change an evaluator's type - bump the major version instead",
                )
            )
            blocked_keys.add(km)
            continue

        live_hash = definition_hash(live)
        drifted = live_hash != live["_marker"]["hash"]
        if live_hash != de.def_hash:
            changes = _diff_definition(live, de.body)
            if drifted and opts.on_drift == "fail":
                plan.actions.append(
                    Action("update_evaluator", pname, de.name, de.key, de.major, version=de.version, target_id=live["id"], body=de.body,
                           def_hash=de.def_hash, changes=changes,
                           blocked="definition was edited outside the propagator (drift) and on-drift=fail")
                )
                continue
            if drifted and opts.on_drift == "skip":
                plan.warnings.append(f"{de.name}: drift detected, left untouched because on-drift=skip")
                continue
            live_version = live["_marker"].get("version")
            reason = "catalog definition changed"
            if live_version and live_version != de.version:
                reason = f"catalog version {live_version} -> {de.version}"
            if drifted:
                reason = "definition was edited outside the propagator (drift); restoring catalog definition"
            plan.actions.append(
                Action("update_evaluator", pname, de.name, de.key, de.major, version=de.version, target_id=live["id"], body=de.body,
                       def_hash=de.def_hash, reason=reason, changes=changes)
            )
        elif live.get("name") != de.name or (live.get("description") or "") != de.description:
            changes = []
            if live.get("name") != de.name:
                changes.append(f"name: {live.get('name')} -> {de.name}")
            if (live.get("description") or "") != de.description:
                changes.append("description changed")
            live_version = (live.get("_marker") or {}).get("version")
            reason = "metadata changed (no new evaluator version)"
            if live_version != de.version:
                reason = (f"catalog version {live_version or 'unknown'} -> {de.version}; definition unchanged, "
                          "so no new Langfuse version")
            plan.actions.append(
                Action("update_evaluator_metadata", pname, de.name, de.key, de.major, version=de.version, target_id=live["id"],
                       body={"name": de.name, "description": de.description}, def_hash=de.def_hash,
                       reason=reason, changes=changes)
            )
        else:
            plan.in_sync.append(de.name)
        if live.get("status") == "paused":
            plan.warnings.append(
                f"{de.name} is PAUSED in Langfuse ({live.get('pausedReason')}): {live.get('pausedMessage')}"
            )

    # ---------------------------------------------------------------- rules
    for dr in desired.rules:
        km = (dr.key, dr.major)
        if km in blocked_keys:
            continue
        ev_id = plan.live_evaluator_ids.get(km)
        candidates = [r for r in live_rules if r.get("name") == dr.name and r["id"] not in claimed_rule_ids]
        if ev_id:
            attached = [r for r in candidates if any(
                a.get("evaluatorId") == ev_id for a in r.get("evaluatorAssignments") or [])]
            candidates = attached or candidates
        if ev_id is None:
            candidates = []  # evaluator is created in this run; any same-named rule is not ours
        live_rule = candidates[0] if candidates else None
        if len(candidates) > 1:
            plan.warnings.append(f"several rules are named '{dr.name}'; managing {live_rule['id']}")

        eid = ev_id or f"<new:{dr.key}@v{dr.major}>"
        if live_rule is None:
            plan.actions.append(
                Action("create_rule", pname, dr.name, dr.key, dr.major, body=_rule_body(dr, eid, True),
                       reason="rule not deployed yet", rule=dr)
            )
            continue
        claimed_rule_ids.add(live_rule["id"])
        if _live_rule_target(live_rule) != dr.target:
            plan.actions.append(
                Action("replace_rule", pname, dr.name, dr.key, dr.major, target_id=live_rule["id"],
                       body=_rule_body(dr, eid, True), rule=dr,
                       reason=f"target changed {_live_rule_target(live_rule)} -> {dr.target} (targets are immutable: "
                       "the old rule is deleted and a new one created)")
            )
            continue
        want = rule_state(dr.enabled, dr.sampling, dr.filter,
                          [{"evaluatorId": eid, "variableMapping": dr.variableMapping}])
        have = rule_state(live_rule.get("enabled"), live_rule.get("sampling", 1), live_rule.get("filter"),
                          live_rule.get("evaluatorAssignments") or [])
        if want != have:
            plan.actions.append(
                Action("update_rule", pname, dr.name, dr.key, dr.major, target_id=live_rule["id"],
                       body=_rule_body(dr, eid, False), reason="rule differs from catalog",
                       changes=_diff_rule(have, want), rule=dr)
            )
        else:
            plan.in_sync.append(dr.name)

    # ---------------------------------------------------------------- removals
    allow_delete = opts.prune or opts.removal_mode == "delete"
    desired_keys = {(d.key, d.major) for d in desired.evaluators}

    def retire_rule(r: dict[str, Any], why: str, key=None, major=None) -> None:
        claimed_rule_ids.add(r["id"])
        if allow_delete:
            plan.actions.append(Action("delete_rule", pname, r["name"], key, major, target_id=r["id"], reason=why))
        elif r.get("enabled"):
            plan.actions.append(Action("disable_rule", pname, r["name"], key, major, target_id=r["id"],
                                       body={"enabled": False}, reason=why))

    # managed rules that are no longer desired for desired evaluators (e.g. a suffix was removed)
    for km, ev_id in plan.live_evaluator_ids.items():
        ev_name = evaluator_name_of(km) or ""
        for r in rules_of(ev_id):
            if r["id"] in claimed_rule_ids:
                continue
            if r.get("name", "").startswith(ev_name):
                retire_rule(r, "rule no longer in the catalog/project config", *km)
            else:
                plan.warnings.append(
                    f"rule '{r.get('name')}' ({r['id']}) was created outside the propagator but uses {ev_name}; "
                    "left untouched"
                )
                claimed_rule_ids.add(r["id"])

    # evaluators that must not run here any more (retired, unpinned, unsubscribed, or removed from the catalog)
    held = set(desired.held)
    for ev_id, km in list(managed_ids.items()) + list(leftover_ids.items()):
        if km in desired_keys and ev_id not in leftover_ids:
            continue
        if km[0] in held and ev_id not in leftover_ids:
            ev = next(e for e in live_evaluators if e["id"] == ev_id)
            mk = parse_marker(ev.get("description")) or {}
            plan.in_sync.append(f"{ev['name']} (held at catalog {mk.get('version') or 'unknown'})")
            for r in rules_of(ev_id):
                claimed_rule_ids.add(r["id"])
            continue
        ev = next(e for e in live_evaluators if e["id"] == ev_id)
        why = "duplicate managed evaluator" if ev_id in leftover_ids else (
            "no longer subscribed / retired / not in catalog")
        for r in rules_of(ev_id):
            if r["id"] in claimed_rule_ids:
                continue
            if r.get("name", "").startswith(ev["name"]):
                retire_rule(r, why, *km)
            else:
                plan.warnings.append(f"rule '{r.get('name')}' uses retiring evaluator {ev['name']}; left untouched")
        if allow_delete:
            plan.actions.append(Action("delete_evaluator", pname, ev["name"], km[0], km[1], target_id=ev_id,
                                       reason=why + " (scores already written are kept)"))
        elif not any(a.target_id == ev_id for a in plan.actions):
            plan.in_sync.append(f"{ev['name']} (retired, rules disabled; delete with --prune)")

    return plan
