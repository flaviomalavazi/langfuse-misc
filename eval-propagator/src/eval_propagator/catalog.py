"""Loading and validating the central catalog, the platform settings and the per-project files.

Repository layout read by this module::

    settings.yaml                              # platform-wide settings (owned by the platform team)
    catalog/
      bundles.yaml                             # named groups of evaluator families
      evaluators/<key>/family.yaml             # title, owner, labels and the lifecycle of each major
      evaluators/<key>/v<major>.<minor>.yaml   # one immutable file per released version
      evaluators/<key>/<source files>          # code evaluator sources (immutable once a version uses them)
    projects/<name>.yaml                       # one file per Langfuse project (owned by that project's team)
    projects/_*.yaml                           # ignored (templates, examples)
"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import Any, Literal, Optional, Union

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

from .errors import ConfigError

KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
PROMPT_VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
VERSION_FILE_RE = re.compile(r"^v(?P<major>\d+)\.(?P<minor>\d+)\.ya?ml$")
SELECTOR_RE = re.compile(r"^(?P<major>[1-9]\d*)(?:\.(?P<minor>\d+))?$")

Lifecycle = Literal["active", "deprecated", "retired"]
Target = Literal["observation", "trace"]
UpdatePolicy = Literal["auto", "manual"]
OBSERVATION_SOURCES = {"input", "output", "metadata", "tool_calls", "expected_output", "experiment_item_metadata"}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class ModelConfig(_Strict):
    provider: str
    model: str


class ChatMessage(_Strict):
    role: Literal["system", "user", "assistant"]
    content: str


class VariableMapping(_Strict):
    variable: str
    source: Literal[
        "input", "output", "metadata", "tool_calls", "expected_output", "experiment_item_metadata", "threads"
    ]
    jsonPath: Optional[str] = None

    @field_validator("jsonPath")
    @classmethod
    def _json_path(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        if not v.startswith("$"):
            raise ValueError("jsonPath must start with '$'")
        if re.search(r"\[\s*-\d+\s*\]", v):
            raise ValueError("jsonPath must not use negative indices like $[-1]; use a slice like $[-1:]")
        return v


class OutputDefinition(_Strict):
    dataType: Literal["NUMERIC", "BOOLEAN", "CATEGORICAL"]
    minValue: Optional[float] = None
    maxValue: Optional[float] = None
    categories: Optional[list[str]] = None
    shouldAllowMultipleMatches: Optional[bool] = None
    scoreValueInstructions: Optional[str] = None
    scoreReasoningInstructions: Optional[str] = None

    @model_validator(mode="after")
    def _check(self) -> "OutputDefinition":
        if self.dataType == "CATEGORICAL":
            if not self.categories or len(set(self.categories)) < 2:
                raise ValueError("CATEGORICAL outputs need at least two unique categories")
            if self.shouldAllowMultipleMatches is None:
                self.shouldAllowMultipleMatches = False
        else:
            if self.categories is not None or self.shouldAllowMultipleMatches is not None:
                raise ValueError("categories/shouldAllowMultipleMatches are only valid for CATEGORICAL outputs")
        if self.dataType != "NUMERIC" and (self.minValue is not None or self.maxValue is not None):
            raise ValueError("minValue/maxValue are only valid for NUMERIC outputs")
        if self.minValue is not None and self.maxValue is not None and self.minValue > self.maxValue:
            raise ValueError("minValue must be <= maxValue")
        return self


class RuleSpec(_Strict):
    target: Target = "observation"
    enabled: bool = True
    sampling: float = Field(1.0, ge=0.0, le=1.0)
    filter: list[dict[str, Any]] = Field(default_factory=list)



# --------------------------------------------------------------------------- evaluator families and versions


class MajorInfo(_Strict):
    lifecycle: Lifecycle = "active"
    retireAfter: Optional[dt.date] = None


class FamilySpec(_Strict):
    """`catalog/evaluators/<key>/family.yaml`: what stays the same across every version of an evaluator."""

    key: str
    title: str
    owner: Optional[str] = None
    labels: list[str] = Field(default_factory=list)
    majors: dict[int, MajorInfo] = Field(default_factory=dict)

    @field_validator("key")
    @classmethod
    def _key(cls, v: str) -> str:
        if not KEY_RE.match(v):
            raise ValueError("key must be lowercase letters, digits, '-' or '_' (2-63 chars)")
        return v

    def major_info(self, major: int) -> MajorInfo:
        return self.majors.get(major) or MajorInfo()


class EvaluatorSpec(_Strict):
    """One released version of a platform evaluator: `catalog/evaluators/<key>/v<major>.<minor>.yaml`.

    The key, major and minor come from the folder and file name; title, owner and lifecycle come from family.yaml.
    """

    changelog: Optional[str] = None
    description: str = ""
    type: Literal["llm_as_judge", "code"]

    # llm_as_judge
    prompt: Optional[Union[str, list[ChatMessage]]] = None
    modelConfig: Optional[ModelConfig] = None
    variableMapping: Optional[list[VariableMapping]] = None
    outputDefinition: Optional[OutputDefinition] = None

    # code
    sourceFile: Optional[str] = None
    sourceCodeLanguage: Optional[Literal["PYTHON", "TYPESCRIPT"]] = None

    defaultRule: RuleSpec = Field(default_factory=RuleSpec)

    # filled by the loader, never by authors
    _key: str = PrivateAttr("")
    _major: int = PrivateAttr(0)
    _minor: int = PrivateAttr(0)
    _family: Optional[FamilySpec] = PrivateAttr(None)
    _source_code: Optional[str] = PrivateAttr(None)
    _path: Optional[str] = PrivateAttr(None)

    @model_validator(mode="after")
    def _by_type(self) -> "EvaluatorSpec":
        if self.type == "llm_as_judge":
            if self.prompt is None or self.outputDefinition is None:
                raise ValueError("llm_as_judge evaluators need 'prompt' and 'outputDefinition'")
            if self.sourceFile or self.sourceCodeLanguage:
                raise ValueError("sourceFile/sourceCodeLanguage are only valid for code evaluators")
        else:
            if not self.sourceFile or not self.sourceCodeLanguage:
                raise ValueError("code evaluators need 'sourceFile' and 'sourceCodeLanguage'")
            if self.prompt is not None or self.outputDefinition is not None or self.variableMapping:
                raise ValueError("code evaluators read data from ctx: no prompt, outputDefinition or variableMapping")
            if self.modelConfig is not None:
                raise ValueError("code evaluators do not use modelConfig")
        return self

    # ---- identity (from the file location)
    @property
    def key(self) -> str:
        return self._key

    @property
    def major(self) -> int:
        return self._major

    @property
    def minor(self) -> int:
        return self._minor

    @property
    def version(self) -> str:
        return f"{self._major}.{self._minor}"

    @property
    def ref(self) -> str:
        return f"{self._key}@{self.version}"

    @property
    def path(self) -> Optional[str]:
        return self._path

    @property
    def sourceCode(self) -> Optional[str]:
        return self._source_code

    # ---- family-level metadata
    @property
    def title(self) -> str:
        return self._family.title if self._family else self._key

    @property
    def owner(self) -> Optional[str]:
        return self._family.owner if self._family else None

    @property
    def lifecycle(self) -> str:
        return self._family.major_info(self._major).lifecycle if self._family else "active"

    @property
    def retireAfter(self) -> Optional[dt.date]:
        return self._family.major_info(self._major).retireAfter if self._family else None

    def prompt_messages(self) -> list[dict[str, str]]:
        if self.prompt is None:
            return []
        if isinstance(self.prompt, str):
            return [{"role": "user", "content": self.prompt}]
        return [m.model_dump() for m in self.prompt]

    def prompt_variables(self) -> list[str]:
        seen: list[str] = []
        for m in self.prompt_messages():
            for var in PROMPT_VAR_RE.findall(m["content"]):
                if var not in seen:
                    seen.append(var)
        return seen


# --------------------------------------------------------------------------- projects


def _version_selectors(v: Any) -> Optional[list[str]]:
    """Normalize a `version:` value to a list of selectors ("2" = latest 2.x, "2.1" = exactly 2.1)."""
    if v is None:
        return None
    items = v if isinstance(v, list) else [v]
    if not items:
        raise ValueError("version must not be empty; remove it to follow the update policy")
    out: list[str] = []
    for x in items:
        if isinstance(x, float):
            raise ValueError(
                f'write version tags as quoted strings, e.g. version: "{x}" (YAML reads an unquoted {x} as a number, '
                'and 2.10 would become 2.1)'
            )
        if isinstance(x, bool) or not isinstance(x, (str, int)):
            raise ValueError(f"invalid version tag {x!r}")
        s = str(x).strip().lstrip("v")
        if not SELECTOR_RE.match(s):
            raise ValueError(f"invalid version tag {x!r}: use \"<major>.<minor>\" (e.g. \"2.1\") or \"<major>\" (e.g. \"2\")")
        out.append(s)
    return out


class RuleOverride(_Strict):
    """An extra rule for the same evaluator in one project (e.g. two agents, two filters)."""

    suffix: str
    enabled: Optional[bool] = None
    sampling: Optional[float] = Field(None, ge=0.0, le=1.0)
    filter: Optional[list[dict[str, Any]]] = None
    extraFilter: list[dict[str, Any]] = Field(default_factory=list)
    variableMapping: Optional[list[VariableMapping]] = None

    @field_validator("suffix")
    @classmethod
    def _suffix(cls, v: str) -> str:
        if not KEY_RE.match(v):
            raise ValueError("rule suffix must be lowercase letters, digits, '-' or '_'")
        return v


class ProjectOverride(_Strict):
    """Per-project adjustments to one evaluator family. Unset fields inherit the catalog default."""

    updates: Optional[UpdatePolicy] = None
    version: Optional[list[str]] = None
    enabled: Optional[bool] = None
    sampling: Optional[float] = Field(None, ge=0.0, le=1.0)
    filter: Optional[list[dict[str, Any]]] = None
    extraFilter: list[dict[str, Any]] = Field(default_factory=list)
    variableMapping: Optional[list[VariableMapping]] = None
    modelConfig: Optional[ModelConfig] = None  # explicit null is honoured via model_fields_set
    rules: Optional[list[RuleOverride]] = None

    @field_validator("version", mode="before")
    @classmethod
    def _version(cls, v: Any) -> Optional[list[str]]:
        return _version_selectors(v)

    @model_validator(mode="after")
    def _policy(self) -> "ProjectOverride":
        if self.version and self.updates == "auto":
            raise ValueError("'version' pins this evaluator, so 'updates: auto' contradicts it; remove one of them")
        return self


class ProjectConfig(_Strict):
    """`projects/<name>.yaml`: one Langfuse project, owned by the team that owns the project."""

    name: Optional[str] = None  # defaults to the file name; if given it must equal the file name
    description: Optional[str] = None
    owner: Optional[str] = None  # team or person to contact about this project
    host: Optional[str] = None
    publicKeyEnv: Optional[str] = None  # default: LANGFUSE_PK_<NAME> (upper-case, '-' -> '_')
    secretKeyEnv: Optional[str] = None  # default: LANGFUSE_SK_<NAME>
    enabled: bool = True
    updates: Optional[UpdatePolicy] = None  # default: settings.defaultUpdates
    bundles: list[str] = Field(default_factory=list)
    evaluators: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    modelConfig: Optional[ModelConfig] = None  # project-wide judge model; explicit null = project default
    overrides: dict[str, ProjectOverride] = Field(default_factory=dict)

    _path: Optional[str] = PrivateAttr(None)

    @field_validator("overrides", "bundles", "evaluators", "exclude", mode="before")
    @classmethod
    def _empty_is_default(cls, v: Any) -> Any:
        # An entry whose fields are all commented out parses as null; treat it as "no changes".
        if v is None:
            return None
        if isinstance(v, dict):
            return {k: ({} if val is None else val) for k, val in v.items()}
        return v

    @model_validator(mode="before")
    @classmethod
    def _drop_nulls(cls, data: Any) -> Any:
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if not (v is None and k in (
                "overrides", "bundles", "evaluators", "exclude"))}
        return data

    @field_validator("name")
    @classmethod
    def _name(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not KEY_RE.match(v):
            raise ValueError("project name must be lowercase letters, digits, '-' or '_'")
        return v

    @property
    def path(self) -> Optional[str]:
        return self._path

    @property
    def env_suffix(self) -> str:
        return re.sub(r"[^A-Z0-9]", "_", (self.name or "").upper())

    @property
    def public_key_env(self) -> str:
        return self.publicKeyEnv or f"LANGFUSE_PK_{self.env_suffix}"

    @property
    def secret_key_env(self) -> str:
        return self.secretKeyEnv or f"LANGFUSE_SK_{self.env_suffix}"


class Settings(_Strict):
    managedBy: str = "ai-platform"
    defaultHost: str = "https://cloud.langfuse.com"
    defaultUpdates: UpdatePolicy = "auto"
    evaluatorNamePattern: str = "platform.{key}.v{major}"
    ruleNamePattern: str = "{evaluatorName}"
    ruleNameWithSuffixPattern: str = "{evaluatorName}#{suffix}"
    onDrift: Literal["overwrite", "fail", "skip"] = "overwrite"
    removalMode: Literal["disable", "delete"] = "disable"

    @field_validator("evaluatorNamePattern")
    @classmethod
    def _pattern(cls, v: str) -> str:
        if "{key}" not in v or "{major}" not in v:
            raise ValueError("evaluatorNamePattern must contain {key} and {major}")
        return v

    def evaluator_name(self, key: str, major: int) -> str:
        return self.evaluatorNamePattern.format(key=key, major=major)

    def rule_name(self, evaluator_name: str, suffix: Optional[str]) -> str:
        if suffix:
            return self.ruleNameWithSuffixPattern.format(evaluatorName=evaluator_name, suffix=suffix)
        return self.ruleNamePattern.format(evaluatorName=evaluator_name)


class SettingsFile(_Strict):
    settings: Settings = Field(default_factory=Settings)


class BundlesFile(_Strict):
    bundles: dict[str, list[str]] = Field(default_factory=dict)


# --------------------------------------------------------------------------- loaded catalog


class Catalog(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    root: Path
    settings: Settings
    families: dict[str, FamilySpec]
    specs: list[EvaluatorSpec]
    bundles: dict[str, list[str]]
    projects: list[ProjectConfig]
    warnings: list[str] = Field(default_factory=list)

    # ---- versions
    def versions(self, key: str) -> list[EvaluatorSpec]:
        return sorted((s for s in self.specs if s.key == key), key=lambda s: (s.major, s.minor))

    def majors(self, key: str) -> list[int]:
        return sorted({s.major for s in self.specs if s.key == key})

    def latest(self, key: str, major: int) -> EvaluatorSpec:
        return [s for s in self.versions(key) if s.major == major][-1]

    def spec(self, key: str, version: str) -> EvaluatorSpec:
        for s in self.specs:
            if s.key == key and s.version == version:
                return s
        raise KeyError(f"{key}@{version}")

    def resolve(self, key: str, selector: str) -> EvaluatorSpec:
        """'2' -> the latest 2.x; '2.1' -> exactly 2.1. Raises KeyError if nothing matches."""
        m = SELECTOR_RE.match(selector)
        if not m:
            raise KeyError(f"{key}@{selector}")
        major = int(m["major"])
        if major not in self.majors(key):
            raise KeyError(f"{key}@{selector}")
        if m["minor"] is None:
            return self.latest(key, major)
        return self.spec(key, f"{major}.{int(m['minor'])}")

    def bundles_of(self, key: str) -> list[str]:
        return [b for b, keys in self.bundles.items() if key in keys]

    # ---- projects
    def project(self, name: str) -> ProjectConfig:
        for p in self.projects:
            if p.name == name:
                return p
        known = ", ".join(sorted(p.name or "" for p in self.projects)) or "none"
        raise ConfigError(f"unknown project '{name}' (known: {known}); add projects/{name}.yaml")

    def subscribed_keys(self, project: ProjectConfig) -> list[str]:
        keys: list[str] = []
        for b in project.bundles:
            for k in self.bundles.get(b, []):
                if k not in keys:
                    keys.append(k)
        for k in project.evaluators:
            if k not in keys:
                keys.append(k)
        return [k for k in keys if k not in project.exclude]

    def update_policy(self, project: ProjectConfig, key: str) -> str:
        ov = project.overrides.get(key)
        if ov is not None and ov.updates:
            return ov.updates
        return project.updates or self.settings.defaultUpdates


# --------------------------------------------------------------------------- loading


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate keys. Plain YAML keeps the last one silently, which would drop settings
    (e.g. a second `overrides:` block replacing the first)."""

    def construct_mapping(self, node, deep=False):  # type: ignore[override]
        seen: dict[Any, int] = {}
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r} (first defined on line {seen[key] + 1}); merge the two entries",
                    key_node.start_mark)
            seen[key] = key_node.start_mark.line
        return super().construct_mapping(node, deep=deep)


def _read_yaml(path: Path) -> Any:
    try:
        with path.open() as fh:
            return yaml.load(fh, Loader=_StrictLoader)  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: invalid YAML: {e}") from e


def _fmt_validation(path: Path, e: ValidationError) -> str:
    lines = [f"{path}:"]
    for err in e.errors():
        loc = ".".join(str(x) for x in err["loc"])
        msg = err["msg"]
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, "):]
        lines.append(f"  - {loc or '<root>'}: {msg}")
    return "\n".join(lines)


def _load_settings(root: Path, errors: list[str]) -> Settings:
    if (root / "projects.yaml").exists():
        errors.append(
            "projects.yaml is no longer read: move `settings:` to settings.yaml and each project to "
            "projects/<name>.yaml (see AGENTS.md)"
        )
    path = root / "settings.yaml"
    if not path.exists():
        return Settings()
    try:
        return SettingsFile.model_validate(_read_yaml(path) or {}).settings
    except ValidationError as e:
        errors.append(_fmt_validation(path, e))
        return Settings()


def _load_family(root: Path, fam_dir: Path, errors: list[str], warnings: list[str]
                 ) -> tuple[Optional[FamilySpec], list[EvaluatorSpec]]:
    fam_path = fam_dir / "family.yaml"
    if not fam_path.exists():
        errors.append(f"{fam_dir}: missing family.yaml (title, owner, labels, lifecycle per major)")
        return None, []
    try:
        fam = FamilySpec.model_validate(_read_yaml(fam_path) or {})
    except ValidationError as e:
        errors.append(_fmt_validation(fam_path, e))
        return None, []
    if fam.key != fam_dir.name:
        errors.append(f"{fam_path}: key '{fam.key}' must match its folder name '{fam_dir.name}'")

    specs: list[EvaluatorSpec] = []
    for path in sorted(fam_dir.glob("*.y*ml")):
        if path.name == "family.yaml":
            continue
        m = VERSION_FILE_RE.match(path.name)
        if not m:
            if re.match(r"^v\d+\.ya?ml$", path.name):
                errors.append(f"{path}: version files are named v<major>.<minor>.yaml; rename it to "
                              f"{path.stem}.0.yaml")
            else:
                errors.append(f"{path}: unexpected file; evaluator folders hold family.yaml and v<major>.<minor>.yaml")
            continue
        try:
            spec = EvaluatorSpec.model_validate(_read_yaml(path) or {})
        except ValidationError as e:
            errors.append(_fmt_validation(path, e))
            continue
        spec._key, spec._major, spec._minor = fam.key, int(m["major"]), int(m["minor"])
        spec._family = fam
        spec._path = str(path.relative_to(root))
        if spec.type == "code":
            src = (path.parent / spec.sourceFile).resolve()  # type: ignore[arg-type]
            if not src.is_file() or root not in src.parents:
                errors.append(f"{path}: sourceFile '{spec.sourceFile}' not found inside the repository")
            else:
                spec._source_code = src.read_text()
                if len(spec._source_code.encode()) > 256 * 1024:
                    errors.append(f"{path}: source code exceeds Langfuse's 256 KB limit")
        errors.extend(_validate_spec(spec))
        specs.append(spec)

    if not specs:
        errors.append(f"{fam_dir}: no version files (expected v1.0.yaml)")
    majors = {s.major for s in specs}
    for major in sorted(fam.majors):
        if major not in majors:
            errors.append(f"{fam_path}: majors.{major} has no version file (expected v{major}.0.yaml)")
    for major in sorted(majors):
        minors = sorted(s.minor for s in specs if s.major == major)
        types = {s.type for s in specs if s.major == major}
        if len(types) > 1:
            errors.append(f"{fam_dir}: major {major} mixes evaluator types {sorted(types)}; "
                          "Langfuse cannot change an evaluator's type, so a new type needs a new major")
        if minors[0] != 0:
            warnings.append(f"{fam.key} major {major} has no v{major}.0.yaml (minors: {minors})")
        info = fam.major_info(major)
        if info.lifecycle == "deprecated" and info.retireAfter and info.retireAfter < dt.date.today():
            warnings.append(f"{fam.key}@v{major} is deprecated and past its retireAfter date {info.retireAfter}")
    return fam, specs


def _load_projects(root: Path, errors: list[str]) -> list[ProjectConfig]:
    projects: list[ProjectConfig] = []
    pdir = root / "projects"
    for path in sorted(pdir.glob("*.y*ml")) if pdir.is_dir() else []:
        if path.name.startswith("_"):
            continue
        if not KEY_RE.match(path.stem):
            errors.append(f"{path}: file name must be the project name (lowercase letters, digits, '-' or '_')")
            continue
        try:
            p = ProjectConfig.model_validate(_read_yaml(path) or {})
        except ValidationError as e:
            errors.append(_fmt_validation(path, e))
            continue
        if p.name is not None and p.name != path.stem:
            errors.append(f"{path}: name '{p.name}' must match the file name '{path.stem}' (or be omitted)")
        p.name = path.stem
        p._path = str(path.relative_to(root))
        projects.append(p)
    return projects


def load_catalog(root: Path | str) -> Catalog:
    root = Path(root).resolve()
    errors: list[str] = []
    warnings: list[str] = []

    settings = _load_settings(root, errors)

    bundles_path = root / "catalog" / "bundles.yaml"
    bundles: dict[str, list[str]] = {}
    if bundles_path.exists():
        try:
            bundles = BundlesFile.model_validate(_read_yaml(bundles_path) or {}).bundles
        except ValidationError as e:
            errors.append(_fmt_validation(bundles_path, e))

    families: dict[str, FamilySpec] = {}
    specs: list[EvaluatorSpec] = []
    ev_dir = root / "catalog" / "evaluators"
    for fam_dir in sorted(d for d in ev_dir.iterdir() if d.is_dir()) if ev_dir.is_dir() else []:
        fam, fam_specs = _load_family(root, fam_dir, errors, warnings)
        if fam is not None:
            families[fam.key] = fam
            specs.extend(fam_specs)

    for b, keys in bundles.items():
        for k in keys:
            if k not in families:
                errors.append(f"bundle '{b}' references unknown evaluator '{k}'")

    projects = _load_projects(root, errors)
    cat = Catalog(root=root, settings=settings, families=families, specs=specs, bundles=bundles,
                  projects=projects, warnings=warnings)
    for p in projects:
        where = p.path
        for b in p.bundles:
            if b not in bundles:
                errors.append(f"{where}: unknown bundle '{b}' (available: {', '.join(sorted(bundles)) or 'none'})")
        for k in p.evaluators + p.exclude:
            if k not in families:
                errors.append(f"{where}: unknown evaluator '{k}' (see `eval-propagator catalog`)")
        for k, ov in p.overrides.items():
            if k not in families:
                errors.append(f"{where}: overrides.{k}: unknown evaluator (see `eval-propagator catalog`)")
                continue
            seen_majors: set[int] = set()
            for sel in ov.version or []:
                try:
                    spec = cat.resolve(k, sel)
                except KeyError:
                    available = ", ".join(s.version for s in cat.versions(k))
                    errors.append(f"{where}: overrides.{k}.version '{sel}' is not in the catalog (available: {available})")
                    continue
                if spec.major in seen_majors:
                    errors.append(f"{where}: overrides.{k}.version selects major {spec.major} twice; one project "
                                  "runs one version per major")
                seen_majors.add(spec.major)
            if ov.rules is not None:
                suffixes = [r.suffix for r in ov.rules]
                if len(suffixes) != len(set(suffixes)):
                    errors.append(f"{where}: overrides.{k}.rules has duplicate suffixes")

    if errors:
        raise ConfigError("\n".join(errors))

    for p in cat.projects:
        subscribed = set(cat.subscribed_keys(p))
        for k in p.overrides:
            if k not in subscribed:
                cat.warnings.append(f"project '{p.name}' overrides '{k}' but is not subscribed to it")
    return cat


def _validate_spec(spec: EvaluatorSpec) -> list[str]:
    from .filters import validate_filters

    errs: list[str] = []
    where = spec.path or spec.ref
    errs.extend(f"{where}: defaultRule.{m}" for m in validate_filters(spec.defaultRule.filter, spec.defaultRule.target))
    if spec.type == "llm_as_judge":
        errs.extend(
            f"{where}: {m}"
            for m in check_mapping(spec.prompt_variables(), spec.variableMapping, spec.defaultRule.target)
        )
    return errs


def check_mapping(variables: list[str], mapping: Optional[list[VariableMapping]], target: str) -> list[str]:
    """Return problems with a variable mapping for the given rule target."""
    errs: list[str] = []
    if not mapping:
        if variables:
            errs.append(f"prompt variables {variables} have no variableMapping")
        return errs
    mapped = {m.variable for m in mapping}
    missing = [v for v in variables if v not in mapped]
    if missing:
        errs.append(f"prompt variables {missing} are not mapped")
    unknown = [m.variable for m in mapping if m.variable not in variables]
    if unknown:
        errs.append(f"variableMapping contains {unknown}, which the prompt does not use")
    for m in mapping:
        if target == "trace" and m.source != "threads":
            errs.append(f"trace rules can only map from 'threads' (variable '{m.variable}' uses '{m.source}')")
        if target == "observation" and m.source == "threads":
            errs.append(f"observation rules cannot map from 'threads' (variable '{m.variable}')")
    return errs
