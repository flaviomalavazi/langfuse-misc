"""Human-readable plan / apply output (terminal text and GitHub-flavoured Markdown)."""

from __future__ import annotations

from typing import Iterable

from .executor import ApplyResult
from .planner import ORDER, ProjectPlan

SYMBOL = {
    "create_evaluator": "+",
    "update_evaluator": "~",
    "update_evaluator_metadata": "~",
    "create_rule": "+",
    "update_rule": "~",
    "replace_rule": "±",
    "disable_rule": "-",
    "delete_rule": "x",
    "delete_evaluator": "x",
}

LABEL = {
    "create_evaluator": "create evaluator",
    "update_evaluator": "update evaluator (new version)",
    "update_evaluator_metadata": "update evaluator metadata",
    "create_rule": "create rule",
    "update_rule": "update rule",
    "replace_rule": "replace rule",
    "disable_rule": "disable rule",
    "delete_rule": "delete rule",
    "delete_evaluator": "delete evaluator",
}


def summarize(plans: Iterable[ProjectPlan]) -> dict[str, int]:
    counts = {k: 0 for k in ORDER}
    counts["blocked"] = 0
    for p in plans:
        for a in p.actions:
            if a.blocked:
                counts["blocked"] += 1
            else:
                counts[a.kind] += 1
    return counts


def plan_text(plans: list[ProjectPlan]) -> str:
    lines: list[str] = []
    for p in plans:
        lines.append(f"\n=== project: {p.project}")
        for e in p.errors:
            lines.append(f"  ERROR  {e}")
        for a in sorted(p.actions, key=lambda a: ORDER.index(a.kind)):
            flag = " [BLOCKED]" if a.blocked else ""
            lines.append(f"  {SYMBOL[a.kind]} {LABEL[a.kind]:<32} {a.name}{flag}")
            if a.reason:
                lines.append(f"      reason: {a.reason}")
            for c in a.changes:
                lines.append(f"      - {c}")
            if a.blocked:
                lines.append(f"      blocked: {a.blocked}")
        for w in p.warnings:
            lines.append(f"  WARN   {w}")
        if not p.actions and not p.errors:
            lines.append(f"  in sync ({len(p.in_sync)} objects)")
    c = summarize(plans)
    changed = sum(v for k, v in c.items() if k != "blocked")
    lines.append(
        f"\nPlan: {changed} change(s) across {sum(1 for p in plans if p.actions)} of {len(plans)} project(s), "
        f"{c['blocked']} blocked, {sum(len(p.errors) for p in plans)} error(s)."
    )
    return "\n".join(lines)


def plan_markdown(plans: list[ProjectPlan], title: str = "Evaluator propagation plan") -> str:
    c = summarize(plans)
    changed = sum(v for k, v in c.items() if k != "blocked")
    out = [f"## {title}", ""]
    out.append(
        f"**{changed}** change(s) in **{sum(1 for p in plans if p.actions)}/{len(plans)}** project(s) · "
        f"**{c['blocked']}** blocked · **{sum(len(p.errors) for p in plans)}** error(s)"
    )
    out.append("")
    for p in plans:
        icon = "❌" if p.errors or p.blocked else ("🟡" if p.actions else "✅")
        out.append(f"<details{' open' if p.actions or p.errors else ''}><summary>{icon} <b>{p.project}</b> — "
                   f"{len(p.actions)} change(s)</summary>\n")
        if p.errors:
            out += [f"- ❌ {e}" for e in p.errors]
        if p.actions:
            out.append("| | Action | Object | Details |")
            out.append("|---|---|---|---|")
            for a in sorted(p.actions, key=lambda a: ORDER.index(a.kind)):
                details = "; ".join(([a.reason] if a.reason else []) + a.changes)
                if a.blocked:
                    details = f"**BLOCKED:** {a.blocked}"
                out.append(f"| `{SYMBOL[a.kind]}` | {LABEL[a.kind]} | `{a.name}` | {details.replace('|', '/')} |")
        if p.warnings:
            out.append("")
            out += [f"- ⚠️ {w}" for w in p.warnings]
        if not p.actions and not p.errors:
            out.append(f"In sync ({len(p.in_sync)} objects).")
        out.append("\n</details>\n")
    return "\n".join(out)


def apply_text(results: list[ApplyResult]) -> str:
    lines = []
    for r in results:
        lines.append(f"\n=== project: {r.project}: {len(r.applied)} applied, {len(r.failed)} failed")
        for e in r.applied:
            extra = f" (Langfuse version {e['langfuseVersion']})" if e.get("langfuseVersion") else ""
            lines.append(f"  ok    {e['action']:<26} {e['name']}{extra}")
        for f in r.failed:
            lines.append(f"  FAIL  {f['action']:<26} {f['name']}: {f['error']}")
        for w in r.warnings:
            lines.append(f"  WARN  {w}")
    return "\n".join(lines)
