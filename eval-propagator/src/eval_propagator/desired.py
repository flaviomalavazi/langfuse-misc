"""Turn the catalog + one project's subscription into the exact state that project should have."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from .catalog import (
    Catalog,
    EvaluatorSpec,
    ModelConfig,
    ProjectConfig,
    ProjectOverride,
    VariableMapping,
    check_mapping,
)
from .errors import ConfigError
from .filters import validate_filters
from .normalize import build_description, definition_hash, stable_hash

# Placeholders a code evaluator's source may use; substituted at deploy time.
CODE_PLACEHOLDERS = {
    "__PROPAGATOR_SCORE_NAME__": "evaluator name (use it as the score name)",
    "__PROPAGATOR_KEY__": "evaluator family key",
    "__PROPAGATOR_MAJOR__": "major version number",
    "__PROPAGATOR_SOURCE_HASH__": "hash of the source template in the catalog",
}


@dataclass
class DesiredEvaluator:
    spec: EvaluatorSpec
    name: str
    version: str  # catalog version tag, e.g. "2.1"
    description: str
    def_hash: str
    body: dict[str, Any]  # complete create request (also used for full-definition PATCH)

    @property
    def key(self) -> str:
        return self.spec.key

    @property
    def major(self) -> int:
        return self.spec.major


@dataclass
class DesiredRule:
    name: str
    key: str
    major: int
    target: str
    enabled: bool
    sampling: float
    filter: list[dict[str, Any]]
    variableMapping: Optional[list[dict[str, Any]]]  # None = inherit the evaluator's default mapping


@dataclass
class DesiredProject:
    project: ProjectConfig
    evaluators: list[DesiredEvaluator] = field(default_factory=list)
    rules: list[DesiredRule] = field(default_factory=list)
    # (key, major) pairs that exist in the catalog but must not run in this project
    removed: list[tuple[str, int]] = field(default_factory=list)
    # families left exactly as deployed: subscribed, `updates: manual` and no `version` pin yet
    held: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _resolve_model(spec: EvaluatorSpec, project: ProjectConfig, ov: Optional[ProjectOverride]) -> Optional[ModelConfig]:
    if ov is not None and "modelConfig" in ov.model_fields_set:
        return ov.modelConfig
    if "modelConfig" in project.model_fields_set:
        return project.modelConfig
    return spec.modelConfig


def render_source(spec: EvaluatorSpec, evaluator_name: str) -> str:
    src = spec.sourceCode or ""
    values = {
        "__PROPAGATOR_SCORE_NAME__": evaluator_name,
        "__PROPAGATOR_KEY__": spec.key,
        "__PROPAGATOR_MAJOR__": str(spec.major),
        "__PROPAGATOR_SOURCE_HASH__": stable_hash(src),
    }
    for k, v in values.items():
        src = src.replace(k, v)
    return src


def build_evaluator(cat: Catalog, spec: EvaluatorSpec, project: ProjectConfig) -> DesiredEvaluator:
    ov = project.overrides.get(spec.key)
    name = cat.settings.evaluator_name(spec.key, spec.major)
    if spec.type == "llm_as_judge":
        model = _resolve_model(spec, project, ov)
        body: dict[str, Any] = {
            "type": "llm_as_judge",
            "prompt": spec.prompt_messages(),
            "modelConfig": model.model_dump() if model else None,
            "variableMapping": [m.model_dump(exclude_none=True) for m in spec.variableMapping]
            if spec.variableMapping else None,
            "outputDefinition": spec.outputDefinition.model_dump(exclude_none=True),  # type: ignore[union-attr]
        }
    else:
        body = {"type": "code", "sourceCode": render_source(spec, name), "sourceCodeLanguage": spec.sourceCodeLanguage}
    h = definition_hash(body)
    description = build_description(spec.description, cat.settings.managedBy, spec.key, spec.major, h, spec.owner,
                                    spec.version)
    body = {"name": name, "description": description, **body}
    return DesiredEvaluator(spec=spec, name=name, version=spec.version, description=description, def_hash=h,
                            body=body)


def build_rules(cat: Catalog, spec: EvaluatorSpec, project: ProjectConfig, evaluator_name: str) -> list[DesiredRule]:
    base = spec.defaultRule
    ov = project.overrides.get(spec.key) or ProjectOverride()

    def mk(suffix, enabled, sampling, flt, extra, mapping) -> DesiredRule:
        return DesiredRule(
            name=cat.settings.rule_name(evaluator_name, suffix),
            key=spec.key,
            major=spec.major,
            target=base.target,
            enabled=base.enabled if enabled is None else enabled,
            sampling=base.sampling if sampling is None else sampling,
            filter=list(base.filter if flt is None else flt) + list(extra),
            variableMapping=[m.model_dump(exclude_none=True) for m in mapping] if mapping else None,
        )

    if ov.rules:
        out = []
        for r in ov.rules:
            out.append(
                mk(
                    r.suffix,
                    r.enabled if r.enabled is not None else ov.enabled,
                    r.sampling if r.sampling is not None else ov.sampling,
                    r.filter if r.filter is not None else ov.filter,
                    list(ov.extraFilter) + list(r.extraFilter),
                    r.variableMapping if r.variableMapping is not None else ov.variableMapping,
                )
            )
        return out
    return [mk(None, ov.enabled, ov.sampling, ov.filter, ov.extraFilter, ov.variableMapping)]


def first_sentence(text: Optional[str]) -> str:
    """The first sentence of a changelog: what plans show to teams deciding whether to take a version."""
    text = " ".join((text or "").split())
    m = re.match(r"^(.+?[.!?])(\s|$)", text)
    return m.group(1) if m else text


def select_versions(cat: Catalog, project: ProjectConfig, key: str, dp: DesiredProject) -> list[EvaluatorSpec]:
    """Which catalog versions of one subscribed family this project runs (at most one per major).

    - `overrides.<key>.version` pins: "2.1" runs exactly 2.1, "2" runs the latest 2.x.
    - no pin and `updates: auto`: the latest minor of every major that is not retired.
    - no pin and `updates: manual`: nothing changes; the family is held as deployed (see DesiredProject.held).
    """
    ov = project.overrides.get(key)
    pins = ov.version if ov else None
    policy = cat.update_policy(project, key)
    live_majors = [m for m in cat.majors(key) if cat.latest(key, m).lifecycle != "retired"]

    if not pins and policy == "manual":
        dp.held.append(key)
        latest = ", ".join(f'"{cat.latest(key, m).version}"' for m in live_majors) or "none"
        dp.warnings.append(
            f"{key}: deferred (updates: manual and no version pin); left as deployed. Latest available: {latest}. "
            f"Set overrides.{key}.version in {project.path or 'the project file'} to deploy or update it."
        )
        return []

    if not pins:
        return [cat.latest(key, m) for m in live_majors]

    chosen: list[EvaluatorSpec] = []
    for sel in pins:
        spec = cat.resolve(key, sel)
        if spec.lifecycle == "retired":
            dp.warnings.append(f"{spec.ref} is retired; the pin '{sel}' in project '{project.name}' is ignored")
            continue
        latest = cat.latest(key, spec.major)
        if latest.version != spec.version:
            dp.warnings.append(
                f"{key}: update available {spec.version} -> {latest.version} (pinned to \"{sel}\"). "
                f"{first_sentence(latest.changelog)} Review with `eval-propagator diff {key} {spec.version} {latest.version}`."
            )
        chosen.append(spec)
    pinned_majors = {s.major for s in chosen}
    newer = [m for m in live_majors if m > max(pinned_majors, default=0)]
    if newer:
        dp.warnings.append(
            f"{key}: new major available: {', '.join(cat.latest(key, m).version for m in newer)} (a new score "
            f"series, see docs/VERSIONING.md); add it to overrides.{key}.version to run it side by side"
        )
    return chosen


def build_desired(cat: Catalog, project: ProjectConfig) -> DesiredProject:
    dp = DesiredProject(project=project)
    errors: list[str] = []
    subscribed = cat.subscribed_keys(project)

    for key in sorted(cat.families):
        majors = cat.majors(key)
        if key not in subscribed:
            dp.removed.extend((key, m) for m in majors)
            continue
        selected = select_versions(cat, project, key, dp)
        if key in dp.held:
            continue
        selected_majors = {s.major for s in selected}
        dp.removed.extend((key, m) for m in majors if m not in selected_majors)
        if not selected:
            dp.warnings.append(f"project '{project.name}' subscribes to '{key}' but no version is deployable")
        for s in selected:
            if s.lifecycle == "deprecated":
                note = f" (retire after {s.retireAfter})" if s.retireAfter else ""
                dp.warnings.append(f"{key}@v{s.major} is deprecated{note}")
            de = build_evaluator(cat, s, project)
            dp.evaluators.append(de)
            for rule in build_rules(cat, s, project, de.name):
                if s.type == "llm_as_judge":
                    eff = rule.variableMapping if rule.variableMapping is not None else (
                        [m.model_dump() for m in s.variableMapping] if s.variableMapping else None
                    )
                    problems = check_mapping(
                        s.prompt_variables(),
                        [VariableMapping.model_validate(m) for m in eff] if eff else None,
                        rule.target,
                    )
                    errors.extend(f"{project.path}: rule '{rule.name}' ({s.ref}): {p}" for p in problems)
                elif rule.variableMapping:
                    errors.append(f"{project.path}: rule '{rule.name}': code evaluators take no variableMapping")
                errors.extend(
                    f"{project.path}: rule '{rule.name}': {p}" for p in validate_filters(rule.filter, rule.target)
                )
                dp.rules.append(rule)

    names = [r.name for r in dp.rules]
    dupes = {n for n in names if names.count(n) > 1}
    if dupes:
        errors.append(f"{project.path}: duplicate rule names {sorted(dupes)}")
    if errors:
        raise ConfigError("\n".join(errors))
    return dp


def render(dp: DesiredProject) -> dict[str, Any]:
    """The project's complete desired state as plain data (used by `render` and by `fingerprint`)."""
    return {
        "project": dp.project.name,
        "evaluators": [{"version": e.version, "definitionHash": e.def_hash, "request": e.body} for e in dp.evaluators],
        "rules": [r.__dict__ for r in dp.rules],
        "held": sorted(dp.held),
        "notDeployedHere": sorted(f"{k}@v{m}" for k, m in dp.removed),
        "warnings": dp.warnings,
    }


def fingerprint(cat: Catalog, dp: DesiredProject) -> str:
    """Hash of everything that decides what `apply` does to this project.

    Two commits with the same fingerprint for a project produce the same plan against the same live state, so CI
    only deploys projects whose fingerprint changed (see `eval-propagator affected`).
    """
    state = render(dp)
    state.pop("warnings")
    p = dp.project
    state["target"] = {
        "host": p.host or cat.settings.defaultHost,
        "enabled": p.enabled,
        "credentials": [p.public_key_env, p.secret_key_env],
        "onDrift": cat.settings.onDrift,
        "removalMode": cat.settings.removalMode,
    }
    return stable_hash(state, length=16)
