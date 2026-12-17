"""Command line interface.

    eval-propagator catalog [--key K] [--json]    # offline: evaluators, versions, changelogs, who runs what
    eval-propagator diff    KEY FROM TO           # offline: what changed between two catalog versions
    eval-propagator validate [--base REF]         # offline: check catalog, settings and projects/*.yaml
    eval-propagator render  --project P           # offline: print the exact payloads for one project
    eval-propagator affected --base REF           # offline: projects whose desired state changed since REF
    eval-propagator plan    [--project P]         # read-only: diff desired vs. live Langfuse projects
    eval-propagator apply   [--project P] --yes   # make the changes, append to ledger/<project>.jsonl
    eval-propagator status  [--project P]         # what is deployed, catalog versions, paused evaluators
    eval-propagator history --project P --key K [--major N] [--at ISO_TS]
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import json
import logging
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

import yaml

from . import gitref
from .catalog import VERSION_FILE_RE, Catalog, ProjectConfig, load_catalog
from .client import LangfuseApi, LangfuseClient
from .desired import build_desired, build_evaluator, fingerprint, render
from .errors import ConfigError, LangfuseApiError, PropagatorError
from .executor import apply_plan
from .ledger import Ledger, git_revision, hash_to_revision, read_ledger, version_to_revision
from .normalize import definition_hash, parse_marker
from .planner import PlanOptions, ProjectPlan, plan_project
from .report import apply_text, plan_markdown, plan_text

log = logging.getLogger("eval_propagator")

# Allows tests (and other embedders) to inject a fake API.
ApiFactory = Any


KEYS_JSON_ENV = "LANGFUSE_PROJECT_KEYS"


def resolve_credentials(project: ProjectConfig) -> tuple[str, str]:
    """Per-project env vars first, then the optional JSON map in $LANGFUSE_PROJECT_KEYS:
    {"<project name>": {"publicKey": "pk-lf-...", "secretKey": "sk-lf-..."}}"""
    pk = os.environ.get(project.public_key_env)
    sk = os.environ.get(project.secret_key_env)
    if (not pk or not sk) and os.environ.get(KEYS_JSON_ENV):
        try:
            entry = json.loads(os.environ[KEYS_JSON_ENV]).get(project.name) or {}
        except json.JSONDecodeError as e:
            raise PropagatorError(f"{KEYS_JSON_ENV} is not valid JSON: {e}") from e
        pk, sk = pk or entry.get("publicKey"), sk or entry.get("secretKey")
    if not pk or not sk:
        raise PropagatorError(
            f"missing credentials for project '{project.name}': set {project.public_key_env} and "
            f"{project.secret_key_env}, or add it to {KEYS_JSON_ENV}"
        )
    return pk, sk


def default_api_factory(cat: Catalog, project: ProjectConfig) -> LangfuseApi:
    pk, sk = resolve_credentials(project)
    return LangfuseClient(project.host or cat.settings.defaultHost, pk, sk)


def _select_projects(cat: Catalog, names: Optional[list[str]]) -> list[ProjectConfig]:
    if names:
        return [cat.project(n) for n in names]
    return [p for p in cat.projects if p.enabled]


def _plan_one(cat: Catalog, project: ProjectConfig, opts: PlanOptions, api_factory, offline: bool
              ) -> tuple[ProjectPlan, Optional[LangfuseApi]]:
    desired = build_desired(cat, project)
    if offline:
        return plan_project(desired, [], [], None, opts), None
    try:
        api = api_factory(cat, project)
        evaluators = api.list_evaluators()
        rules = api.list_rules()
        try:
            connections = api.list_llm_connections()
        except LangfuseApiError as e:
            log.warning("[%s] cannot list LLM connections (%s); skipping model preflight", project.name, e.status)
            connections = None
    except (PropagatorError, LangfuseApiError) as e:
        p = ProjectPlan(project=project.name, errors=[f"cannot read project: {e}"])
        return p, None
    return plan_project(desired, evaluators, rules, connections, opts), api


def _plan_all(cat, projects, opts, api_factory, offline, parallel):
    with ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
        return list(pool.map(lambda p: _plan_one(cat, p, opts, api_factory, offline), projects))


def _opts(args, cat: Catalog) -> PlanOptions:
    return PlanOptions(
        on_drift=args.on_drift or cat.settings.onDrift,
        removal_mode=cat.settings.removalMode,
        prune=args.prune,
        adopt=args.adopt,
    )


def check_released_versions(root: Path, base: str) -> list[str]:
    """Released version files, and the source files they use, must not change after they reach `base`."""
    errors: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        base_root = gitref.materialize(root, base, Path(tmp))
        for f in sorted(base_root.glob("catalog/evaluators/*/*.y*ml")):
            if not VERSION_FILE_RE.match(f.name):
                continue
            rel = f.relative_to(base_root)
            head = root / rel
            if head.exists() and head.read_bytes() != f.read_bytes():
                errors.append(f"{rel}: released versions are immutable; copy it to the next minor (or major) "
                              f"version file and change that instead")
            try:
                src = (yaml.safe_load(f.read_text()) or {}).get("sourceFile")
            except (yaml.YAMLError, AttributeError):
                src = None
            if src:
                bsrc, hsrc = f.parent / src, head.parent / src
                if bsrc.is_file() and hsrc.is_file() and bsrc.read_bytes() != hsrc.read_bytes():
                    errors.append(f"{rel.parent / src}: used by released version {rel.name}, so it is immutable; "
                                  "give the new version its own source file")
    return errors


def cmd_validate(args, api_factory) -> int:
    cat = load_catalog(args.root)
    for p in cat.projects:
        build_desired(cat, p)
    for w in cat.warnings:
        print(f"WARN  {w}")
    if args.base:
        errors = check_released_versions(Path(args.root).resolve(), args.base)
        if errors:
            raise ConfigError("\n".join(errors))
    print(f"OK: {len(cat.specs)} evaluator version(s) in {len(cat.families)} famil(ies), {len(cat.bundles)} "
          f"bundle(s), {len(cat.projects)} project(s).")
    return 0


def _first_line(text) -> str:
    text = (text or "").strip()
    return text.splitlines()[0] if text else ""


def _usage(cat: Catalog) -> dict[str, dict[str, str]]:
    """key -> {project: "2.1" | "held" | "1.0 (pinned)"} for every enabled project."""
    out: dict[str, dict[str, str]] = {}
    for p in cat.projects:
        d = build_desired(cat, p)
        for e in d.evaluators:
            pinned = bool((p.overrides.get(e.key) or None) and p.overrides[e.key].version)
            out.setdefault(e.key, {}).setdefault(p.name or "", "")
            label = e.version + (" (pinned)" if pinned else "")
            prev = out[e.key][p.name or ""]
            out[e.key][p.name or ""] = f"{prev}, {label}" if prev else label
        for k in d.held:
            out.setdefault(k, {})[p.name or ""] = "held (manual, no pin)"
    return out


def cmd_catalog(args, api_factory) -> int:
    cat = load_catalog(args.root)
    usage = _usage(cat)
    rows = []
    for key in sorted(cat.families):
        if args.key and key != args.key:
            continue
        fam = cat.families[key]
        majors = []
        for m in cat.majors(key):
            info = fam.major_info(m)
            versions = [s for s in cat.versions(key) if s.major == m]
            latest = versions[-1]
            majors.append({
                "major": m,
                "evaluatorName": cat.settings.evaluator_name(key, m),
                "lifecycle": info.lifecycle,
                "retireAfter": str(info.retireAfter) if info.retireAfter else None,
                "type": latest.type,
                "scoreType": latest.outputDefinition.dataType if latest.outputDefinition else "code-defined",
                "target": latest.defaultRule.target,
                "promptVariables": latest.prompt_variables(),
                "latest": latest.version,
                "versions": [{"version": s.version, "changelog": (s.changelog or "").strip(), "file": s.path}
                             for s in versions],
            })
        rows.append({"key": key, "title": fam.title, "owner": fam.owner, "labels": fam.labels,
                     "bundles": cat.bundles_of(key), "majors": majors, "usedBy": usage.get(key, {})})
    if args.json:
        print(json.dumps({"bundles": cat.bundles, "evaluators": rows}, indent=2, ensure_ascii=False))
        return 0
    print("Bundles: " + "; ".join(f"{b} = {', '.join(k)}" for b, k in cat.bundles.items()))
    for r in rows:
        print(f"\n{r['key']} - {r['title']}  (bundles: {', '.join(r['bundles']) or '-'}; owner: {r['owner'] or '-'})")
        for m in r["majors"]:
            retire = f", retire after {m['retireAfter']}" if m["retireAfter"] else ""
            print(f"  v{m['major']} {m['evaluatorName']}  [{m['lifecycle']}{retire}]  {m['type']}, "
                  f"{m['scoreType']}, target={m['target']}")
            for v in m["versions"]:
                print(f"      {v['version']:<6} {_first_line(v['changelog'])}")
        if r["usedBy"]:
            print("  used by: " + "; ".join(f"{p} {v}" for p, v in sorted(r["usedBy"].items())))
    return 0


def cmd_diff(args, api_factory) -> int:
    cat = load_catalog(args.root)
    try:
        a, b = cat.resolve(args.key, args.old.lstrip("v")), cat.resolve(args.key, args.new.lstrip("v"))
    except KeyError as e:
        available = ", ".join(s.version for s in cat.versions(args.key)) or "none"
        raise ConfigError(f"unknown version {e} (available for '{args.key}': {available})") from e
    root = Path(args.root)

    def show(path_a: str, path_b: str) -> None:
        ta, tb = (root / path_a).read_text().splitlines(True), (root / path_b).read_text().splitlines(True)
        sys.stdout.writelines(difflib.unified_diff(ta, tb, path_a, path_b))

    show(a.path, b.path)  # type: ignore[arg-type]
    if a.type == "code" and b.type == "code" and a.sourceFile != b.sourceFile:
        base_a, base_b = Path(a.path).parent / a.sourceFile, Path(b.path).parent / b.sourceFile  # type: ignore
        show(str(base_a), str(base_b))
    if a.major != b.major:
        print(f"\nNote: {a.version} and {b.version} are different majors, i.e. different evaluators and score series.")
    return 0


def cmd_affected(args, api_factory) -> int:
    """Projects whose desired state differs from what it was at --base, i.e. the ones a deploy has to touch."""
    root = Path(args.root).resolve()
    cat = load_catalog(root)
    enabled = [p for p in cat.projects if p.enabled]
    reasons: dict[str, str] = {}

    def everything(why: str) -> None:
        for p in enabled:
            reasons.setdefault(p.name or "", why)

    changed: Optional[list[str]] = None
    if args.all:
        everything("--all")
    else:
        try:
            changed = gitref.changed_paths(root, args.base)
        except PropagatorError as e:
            everything(f"cannot compare with {args.base!r} ({e})")
    if changed is not None:
        tool = [c for c in changed if c.startswith("src/") or c == "pyproject.toml"]
        if tool:
            everything(f"propagator code changed ({tool[0]})")
        else:
            with tempfile.TemporaryDirectory() as tmp:
                base_cat = None
                try:
                    base_cat = load_catalog(gitref.materialize(root, args.base, Path(tmp)))
                except (PropagatorError, ConfigError) as e:
                    everything(f"the base revision cannot be loaded ({_first_line(str(e))})")
                if base_cat is not None:
                    base_names = {p.name for p in base_cat.projects}
                    for gone in sorted(base_names - {p.name for p in cat.projects}):
                        print(f"WARN  project '{gone}' was removed: its platform evaluators stay in Langfuse. "
                              "To clean up, set `bundles: []`, apply with --prune, then delete the file.",
                              file=sys.stderr)
                    for p in enabled:
                        head_fp = fingerprint(cat, build_desired(cat, p))
                        if p.name not in base_names:
                            reasons[p.name or ""] = "new project file"
                            continue
                        try:
                            bp = base_cat.project(p.name or "")
                            base_fp = fingerprint(base_cat, build_desired(base_cat, bp))
                        except ConfigError:
                            reasons[p.name or ""] = "project did not build at the base revision"
                            continue
                        if head_fp != base_fp:
                            touched = [c for c in changed if c == p.path] or sorted({
                                c.split("/")[2] for c in changed if c.startswith("catalog/evaluators/")
                                and c.split("/")[2] in cat.subscribed_keys(p)})
                            reasons[p.name or ""] = "desired state changed (" + (
                                ", ".join(touched) if touched else "catalog or settings") + ")"
    names = [p.name or "" for p in enabled if (p.name or "") in reasons]
    for n in names:
        print(f"{n}: {reasons[n]}", file=sys.stderr)
    if not names:
        print("no project is affected", file=sys.stderr)
    if args.format == "json":
        print(json.dumps(names))
    else:
        print("\n".join(names))
    return 0


def cmd_render(args, api_factory) -> int:
    cat = load_catalog(args.root)
    project = cat.project(args.project)
    print(json.dumps(render(build_desired(cat, project)), indent=2, ensure_ascii=False, default=str))
    return 0


def _write_outputs(args, plans: list[ProjectPlan], title: str) -> None:
    if args.markdown_out:
        Path(args.markdown_out).write_text(plan_markdown(plans, title))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps([p.to_dict() for p in plans], indent=2, default=str))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(plan_markdown(plans, title) + "\n")


def cmd_plan(args, api_factory) -> int:
    cat = load_catalog(args.root)
    for w in cat.warnings:
        log.warning(w)
    projects = _select_projects(cat, args.project)
    results = _plan_all(cat, projects, _opts(args, cat), api_factory, args.offline, args.parallel)
    plans = [p for p, _ in results]
    print(plan_text(plans))
    _write_outputs(args, plans, "Evaluator propagation plan" + (" (offline)" if args.offline else ""))
    if any(p.errors or p.blocked for p in plans):
        return 1
    if args.detailed_exitcode and any(p.has_changes for p in plans):
        return 2
    return 0


def cmd_apply(args, api_factory) -> int:
    cat = load_catalog(args.root)
    projects = _select_projects(cat, args.project)
    results = _plan_all(cat, projects, _opts(args, cat), api_factory, False, args.parallel)
    plans = [p for p, _ in results]
    print(plan_text(plans))
    _write_outputs(args, plans, "Evaluator propagation (apply)")
    if not any(p.runnable for p in plans):
        print("\nNothing to apply.")
        return 1 if any(p.errors or p.blocked for p in plans) else 0
    if not args.yes:
        if not sys.stdin.isatty():
            print("\nRefusing to apply without --yes in a non-interactive shell.")
            return 1
        if input("\nApply these changes? Type 'yes': ").strip() != "yes":
            print("Aborted.")
            return 1
    sha = git_revision(Path(args.root))
    applied = []
    for plan, api in results:
        if api is None or not plan.runnable:
            continue
        ledger = Ledger(_ledger_path(args, plan.project), sha)
        applied.append(apply_plan(api, plan, ledger))
    print(apply_text(applied))
    failed = any(not r.ok for r in applied) or any(p.errors or p.blocked for p in plans)
    return 1 if failed else 0


def cmd_status(args, api_factory) -> int:
    cat = load_catalog(args.root)
    rc = 0
    for project in _select_projects(cat, args.project):
        print(f"\n=== {project.name}")
        try:
            api = api_factory(cat, project)
            evaluators = api.list_evaluators()
            rules = api.list_rules()
        except (PropagatorError, LangfuseApiError) as e:
            print(f"  ERROR {e}")
            rc = 1
            continue
        managed = [e for e in evaluators if parse_marker(e.get("description"))]
        print(f"  {len(managed)} platform evaluator(s), {len(evaluators) - len(managed)} team-owned evaluator(s)")
        for e in sorted(managed, key=lambda e: e["name"]):
            mk = parse_marker(e["description"])
            drift = " DRIFT" if definition_hash(e) != mk["hash"] else ""  # type: ignore[index]
            paused = f" PAUSED({e.get('pausedReason')})" if e.get("status") == "paused" else ""
            print(f"  - {e['name']:<36} catalog {mk.get('version') or '?':<5} langfuse v{e.get('version')}  "  # type: ignore[union-attr]
                  f"hash {mk['hash']}{drift}{paused}")  # type: ignore[index]
            for r in rules:
                if any(a.get("evaluatorId") == e["id"] for a in r.get("evaluatorAssignments") or []):
                    state = "on " if r.get("enabled") else "off"
                    print(f"      rule [{state}] {r['name']}  target={r.get('target') or 'observation'} "
                          f"sampling={r.get('sampling')}")
    return rc


def _ledger_path(args, project: str) -> Path:
    return Path(args.root) / args.ledger_dir / f"{project}.jsonl"


def _parse_ts(s: str) -> dt.datetime:
    s = s.replace("Z", "+00:00")
    t = dt.datetime.fromisoformat(s)
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def cmd_history(args, api_factory) -> int:
    cat = load_catalog(args.root)
    project = cat.project(args.project)
    api = api_factory(cat, project)
    evs = [e for e in api.list_evaluators()
           if (mk := parse_marker(e.get("description"))) and mk["key"] == args.key
           and (args.major is None or mk["major"] == args.major)]
    if not evs:
        print(f"No platform evaluator '{args.key}' found in project '{project.name}'.")
        return 1
    entries = read_ledger(_ledger_path(args, project.name or ""))
    revisions = hash_to_revision(entries, project.name or "")
    exact = version_to_revision(entries, project.name or "")
    catalog_versions = {build_evaluator(cat, s, project).def_hash: s.version for s in cat.versions(args.key)}
    at = _parse_ts(args.at) if args.at else None
    rows = []
    for e in sorted(evs, key=lambda e: e["name"]):
        for v in api.list_evaluator_versions(e["id"]):
            h = definition_hash(v)
            rev = exact.get((e["id"], int(v["version"]))) or revisions.get(h, {})
            rows.append({
                "evaluator": e["name"], "evaluatorId": e["id"], "langfuseVersion": v["version"],
                "createdAt": v["createdAt"], "definitionHash": h,
                "catalogVersion": catalog_versions.get(h) or rev.get("version"), "gitSha": rev.get("gitSha"),
                "deployedBy": rev.get("actor"),
            })
    rows.sort(key=lambda r: (r["evaluator"], r["createdAt"]))
    if at:
        live = {}
        for r in rows:
            if _parse_ts(r["createdAt"]) <= at:
                live[r["evaluator"]] = r
        rows = list(live.values())
        print(f"Live at {at.isoformat()}:")
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for r in rows:
        sha = (r["gitSha"] or "-")[:10]
        print(f"  {r['evaluator']:<34} v{r['langfuseVersion']:<4} catalog {r['catalogVersion'] or '-':<5} "
              f"{r['createdAt']}  hash {r['definitionHash']}  git {sha}  by {r['deployedBy'] or '-'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="eval-propagator", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=".", help="repository root containing settings.yaml, catalog/ and projects/")
    ap.add_argument("--ledger-dir", default="ledger",
                    help="directory for the per-project ledgers <project>.jsonl (relative to --root)")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("validate", help="validate catalog, settings and project files (no network)")
    v.add_argument("--base", help="git revision to compare with: released version files must not have changed")

    c = sub.add_parser("catalog", help="list evaluators, versions, changelogs and which project runs what")
    c.add_argument("--key", help="only this evaluator family")
    c.add_argument("--json", action="store_true")

    d = sub.add_parser("diff", help="show what changed between two catalog versions of an evaluator")
    d.add_argument("key")
    d.add_argument("old", help='version tag, e.g. "2.0" (or a major, "2" = its latest minor)')
    d.add_argument("new")

    a = sub.add_parser("affected", help="list projects whose desired state changed since a git revision")
    group = a.add_mutually_exclusive_group(required=True)
    group.add_argument("--base", help="git revision to compare with (e.g. origin/main or a commit SHA)")
    group.add_argument("--all", action="store_true", help="every enabled project (manual full deploys)")
    a.add_argument("--format", choices=["lines", "json"], default="lines")

    r = sub.add_parser("render", help="print the payloads that would be sent to one project (no network)")
    r.add_argument("--project", required=True)

    for name in ("plan", "apply"):
        p = sub.add_parser(name, help=f"{name} changes")
        p.add_argument("--project", action="append", help="limit to this project (repeatable)")
        p.add_argument("--prune", action="store_true", help="delete retired/unsubscribed evaluators and rules")
        p.add_argument("--adopt", action="store_true",
                       help="take over unmanaged evaluators that already use a platform evaluator name")
        p.add_argument("--on-drift", choices=["overwrite", "fail", "skip"], default=None)
        p.add_argument("--parallel", type=int, default=4)
        p.add_argument("--markdown-out", help="write the plan as Markdown (for PR comments)")
        p.add_argument("--json-out", help="write the plan as JSON")
        if name == "plan":
            p.add_argument("--offline", action="store_true", help="plan against empty projects (no credentials)")
            p.add_argument("--detailed-exitcode", action="store_true", help="exit 2 when there are changes")
        else:
            p.add_argument("--yes", action="store_true", help="do not ask for confirmation")

    s = sub.add_parser("status", help="show deployed platform evaluators per project")
    s.add_argument("--project", action="append")

    h = sub.add_parser("history", help="version history of a platform evaluator in one project")
    h.add_argument("--project", required=True)
    h.add_argument("--key", required=True)
    h.add_argument("--major", type=int)
    h.add_argument("--at", help="ISO timestamp: show only the version that was live at that time")
    h.add_argument("--json", action="store_true")
    return ap


COMMANDS = {"validate": cmd_validate, "catalog": cmd_catalog, "diff": cmd_diff, "affected": cmd_affected,
            "render": cmd_render, "plan": cmd_plan, "apply": cmd_apply, "status": cmd_status,
            "history": cmd_history}


def main(argv: Optional[list[str]] = None, api_factory: ApiFactory = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(message)s")
    try:
        return COMMANDS[args.cmd](args, api_factory or default_api_factory)
    except ConfigError as e:
        print(f"Configuration error:\n{e}", file=sys.stderr)
        return 1
    except PropagatorError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
