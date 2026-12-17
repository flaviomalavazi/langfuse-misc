"""Canonical forms of evaluator definitions and rules, so desired and live state compare reliably."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Optional

# `version=` was added later; markers written before it still parse (version is then None).
MARKER_RE = re.compile(
    r"eval-propagator:v1 key=(?P<key>\S+) major=(?P<major>\d+) hash=(?P<hash>[0-9a-f]{12})"
    r"(?: version=(?P<version>\d+\.\d+))?"
)


def stable_hash(obj: Any, length: int = 12) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:length]


def _num(v: Any) -> Any:
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return float(v)
    return v


def norm_prompt(prompt: Any) -> list[dict[str, str]]:
    if prompt is None:
        return []
    if isinstance(prompt, str):
        return [{"role": "user", "content": prompt}]
    return [{"role": m["role"], "content": m["content"]} for m in prompt]


def norm_mapping(mapping: Optional[list[dict[str, Any]]]) -> Optional[list[dict[str, Any]]]:
    if not mapping:
        return None
    out = []
    for m in mapping:
        if m.get("type") == "legacy" or "source" not in m:
            # Legacy mappings never equal a v2 mapping: keep a marker so they register as a difference.
            out.append({"legacy": True, "variable": m.get("variable")})
            continue
        out.append({"variable": m["variable"], "source": m["source"], "jsonPath": m.get("jsonPath") or None})
    return sorted(out, key=lambda x: str(x.get("variable")))


def norm_output(od: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if od is None:
        return None
    out: dict[str, Any] = {}
    for k, v in od.items():
        if k == "version" or v is None or v == "":
            continue
        if k == "categories":
            out[k] = list(v)
        else:
            out[k] = _num(v)
    return out


def norm_model(mc: Optional[dict[str, Any]]) -> Optional[dict[str, str]]:
    if not mc:
        return None
    return {"provider": mc["provider"], "model": mc["model"]}


def definition_of(obj: dict[str, Any]) -> dict[str, Any]:
    """Extract the canonical definition from a desired request body, a live evaluator or a live version."""
    t = obj["type"]
    if t == "llm_as_judge":
        return {
            "type": t,
            "prompt": norm_prompt(obj.get("prompt")),
            "modelConfig": norm_model(obj.get("modelConfig")),
            "variableMapping": norm_mapping(obj.get("variableMapping")),
            "outputDefinition": norm_output(obj.get("outputDefinition")),
        }
    if t == "code":
        return {"type": t, "sourceCode": obj.get("sourceCode", ""), "sourceCodeLanguage": obj.get("sourceCodeLanguage")}
    # decision_model or future types: compare the raw object minus metadata
    skip = {"id", "name", "description", "createdBy", "status", "pausedAt", "pausedReason", "pausedMessage",
            "evaluationRuleAssignments", "createdAt", "updatedAt", "versionId", "version", "versionCreatedAt",
            "versionCreatedBy", "variables"}
    return {k: v for k, v in obj.items() if k not in skip}


def definition_hash(obj: dict[str, Any]) -> str:
    return stable_hash(definition_of(obj))


# --------------------------------------------------------------------------- ownership marker


def marker_line(key: str, major: int, def_hash: str, version: Optional[str] = None) -> str:
    line = f"eval-propagator:v1 key={key} major={major} hash={def_hash}"
    return f"{line} version={version}" if version else line


def build_description(human: str, managed_by: str, key: str, major: int, def_hash: str, owner: Optional[str],
                      version: Optional[str] = None) -> str:
    owner_part = f" · owner: {owner}" if owner and owner != managed_by else ""
    version_part = f", catalog version {version}" if version else ""
    banner = (
        f"[Platform evaluator managed by {managed_by}{owner_part}{version_part}. "
        f"Do not edit it in the UI: changes are overwritten on the next sync.]"
    )
    parts = [p for p in [human.strip(), banner, marker_line(key, major, def_hash, version)] if p]
    return "\n\n".join(parts)


def parse_marker(description: Optional[str]) -> Optional[dict[str, Any]]:
    if not description:
        return None
    m = MARKER_RE.search(description)
    if not m:
        return None
    return {"key": m["key"], "major": int(m["major"]), "hash": m["hash"], "version": m["version"]}


# --------------------------------------------------------------------------- rules


def norm_filter(filters: Optional[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    out = []
    for f in filters or []:
        item = {k: v for k, v in f.items() if v is not None}
        if "value" in item and isinstance(item["value"], list):
            item["value"] = sorted(str(x) for x in item["value"])
        elif "value" in item:
            item["value"] = _num(item["value"])
        out.append(item)
    return sorted(out, key=lambda x: json.dumps(x, sort_keys=True))


def rule_state(enabled: bool, sampling: float, filters: Any, assignments: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "enabled": bool(enabled),
        "sampling": round(float(sampling), 6),
        "filter": norm_filter(filters),
        "evaluatorAssignments": sorted(
            (
                {"evaluatorId": a["evaluatorId"], "variableMapping": norm_mapping(a.get("variableMapping"))}
                for a in assignments
            ),
            key=lambda a: a["evaluatorId"],
        ),
    }
