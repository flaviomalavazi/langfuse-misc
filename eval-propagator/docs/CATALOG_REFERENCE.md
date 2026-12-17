# Catalog and project reference

Everything below is validated by `eval-propagator validate`, which runs on every pull request. Unknown fields are
errors, so typos fail fast.

## 1. Evaluators: `catalog/evaluators/<key>/`

Each evaluator family is one folder, named after its `key`. It holds:

- `family.yaml`: what stays the same across versions, plus the lifecycle of each major;
- one **immutable** file per released version, `v<major>.<minor>.yaml`, e.g. `v2.0.yaml`, `v2.1.yaml`;
- code evaluator source files, referenced by `sourceFile`. A source file used by a released version is
  immutable too, so a new version of a code evaluator gets its own source file.

The version tag comes from the file name: `v2.1.yaml` is version `2.1`. Projects pin these tags (§3.3). That
is why `validate --base <ref>` (run on every PR) rejects edits to files that already exist on the base branch.
To change an evaluator, copy the latest file to the next tag and change the copy. See
[VERSIONING.md](VERSIONING.md).

### 1.0 `family.yaml`

```yaml
key: answer-helpfulness            # must equal the folder name
title: Answer helpfulness
owner: ai-platform                 # shown in the banner when it differs from settings.managedBy
labels: [baseline, quality]        # free-form
majors:
  1: {lifecycle: deprecated, retireAfter: 2027-02-28}
  2: {lifecycle: active}
```

| Field | Type | Required | Meaning |
|---|---|---|---|
| `key` | slug (`[a-z0-9][a-z0-9_-]{1,62}`) | yes | Family identifier. Stable forever; part of names and markers. |
| `title` | string | yes | Human title for docs and dashboards. |
| `owner` | string | no | Owning team. |
| `labels` | list of strings | no | Free-form, for your own tooling. |
| `majors.<N>.lifecycle` | `active` \| `deprecated` \| `retired` | no (`active`) | Per major. `deprecated` keeps running and is flagged; `retired` stops running everywhere, pins included. |
| `majors.<N>.retireAfter` | date | no | Informational for deprecated majors. `validate` warns once the date has passed. |

Every major listed here needs at least one version file. A major with version files but no entry here is
`active`.

### 1.0.1 Version file: `v<major>.<minor>.yaml`

| Field | Type | Required | Meaning |
|---|---|---|---|
| `changelog` | string | no (recommended) | What changed and why. The first sentence is shown to pinned teams as "update available". |
| `description` | string | no | First paragraph of the evaluator description in Langfuse. |
| `type` | `llm_as_judge` \| `code` | yes | All versions of one major must have the same type (Langfuse cannot change an evaluator's type). |
| `prompt` | string, or list of `{role: system\|user\|assistant, content}` | judge | Uses `{{variable}}` placeholders. A string is one `user` message. |
| `outputDefinition` | object | judge | See 1.1. |
| `variableMapping` | list of mappings | judge | Default mapping of every prompt variable. See 1.2. |
| `modelConfig` | `{provider, model}` or `null` | no | `null` = the project's default evaluation model. Projects can override it. |
| `sourceFile` | path, relative to the folder | code | Python or TypeScript source, under 256 KB. |
| `sourceCodeLanguage` | `PYTHON` \| `TYPESCRIPT` | code | |
| `defaultRule` | object | no | See 1.3. A pinned project also keeps the rule defaults of its pinned version. |

### 1.1 `outputDefinition`

| `dataType` | Fields |
|---|---|
| `NUMERIC` | `minValue`, `maxValue` (optional; min ≤ max) |
| `BOOLEAN` | none |
| `CATEGORICAL` | `categories` (≥ 2 unique), `shouldAllowMultipleMatches` (defaults to `false`) |

All types accept `scoreValueInstructions` and `scoreReasoningInstructions`. These are the UI's "Score description" and
"Reasoning description" fields: extra guidance for the judge's structured output.

### 1.2 Variable mapping

```yaml
- {variable: input,   source: input}
- {variable: context, source: metadata, jsonPath: "$.retrieved_context"}
- {variable: messages, source: threads, jsonPath: "$[0].messages"}   # trace rules only
```

- `source` is one of `input`, `output`, `metadata`, `tool_calls`, `expected_output`, `experiment_item_metadata` (for
  observation rules), or `threads` (for trace rules, and the only source allowed there).
- `jsonPath` must start with `$` and must not use negative indices. Write `$[-1:]`, not `$[-1]`.
- Every `{{variable}}` in the prompt must be mapped, and every mapped variable must appear in the prompt. This is
  checked for the default mapping and for the effective mapping of every rule in every project.

### 1.3 `defaultRule`

| Field | Default | Meaning |
|---|---|---|
| `target` | `observation` | `observation` scores each matching observation. `trace` scores the whole trace's messages once it stops receiving observations. Immutable once created: changing it replaces the rule. |
| `enabled` | `true` | |
| `sampling` | `1.0` | Fraction of matches evaluated, from 0 to 1. |
| `filter` | `[]` | List of filter conditions, all of which must match (see 1.4). An empty list matches everything. |

### 1.4 Filters

Each filter is `{type, column, operator, value}`, plus `key` for `metadata`. The column decides the type:

| Column | Type | Trace rules |
|---|---|---|
| `type` (`SPAN`, `EVENT`, `GENERATION`, `AGENT`, `TOOL`, `CHAIN`, `RETRIEVER`, `EVALUATOR`, `EMBEDDING`, `GUARDRAIL`) | `stringOptions` | yes |
| `name`, `environment`, `traceName` | `stringOptions` | yes |
| `level` (`DEBUG`, `DEFAULT`, `WARNING`, `ERROR`) | `stringOptions` | yes |
| `version`, `release`, `statusMessage`, `providedModelName`, `promptName`, `userId`, `sessionId` | `string` | yes |
| `tags` | `arrayOptions` | yes |
| `metadata` (requires `key`) | `stringObject` | yes |
| `isRootObservation` | `boolean` | yes |
| `parentObservationId` | `null` | no |
| `experimentId`, `datasetId` | `stringOptions` | no |
| `isExperimentItemRootSpan` | `boolean` | no |
| `calledToolNames` | `arrayOptions` | no |
| `toolCalls` | `number` | no |

Operators by type:

| Type | Observation rules | Trace rules |
|---|---|---|
| `string` | `=`, `contains`, `does not contain`, `starts with`, `ends with`, `is not empty` | the same, without `does not contain` |
| `number` | `=`, `>`, `<`, `>=`, `<=` | not available |
| `stringOptions` | `any of`, `none of` | `any of` |
| `arrayOptions` | `any of`, `none of`, `all of` | `any of`, `all of` |
| `stringObject` | `=`, `contains`, `does not contain`, `starts with`, `ends with`, `is set`, `is not set` | `=`, `contains`, `starts with`, `ends with`, `is set` |
| `boolean` | `=`, `<>` | `=` |
| `null` | `is null`, `is not null` | not available |

The shipped evaluators filter on `isRootObservation = true` and `environment any of [production]`. They score each
request's top-level answer in production only, so development traffic costs nothing.

### 1.5 Code evaluator placeholders

The propagator replaces these strings in a code evaluator's source before uploading it:

| Placeholder | Replaced with |
|---|---|
| `__PROPAGATOR_SCORE_NAME__` | the evaluator name, e.g. `platform.pii-leak.v1`. Use it as the score name. |
| `__PROPAGATOR_KEY__` | family key |
| `__PROPAGATOR_MAJOR__` | major number |
| `__PROPAGATOR_SOURCE_HASH__` | 12-character hash of the source file as written in the catalog |

Put them in the score `metadata` (see `pii-leak/pii_leak.py`). Then every score records exactly which evaluator
version produced it.

## 2. Bundles: `catalog/bundles.yaml`

```yaml
bundles:
  baseline: [answer-helpfulness, language-consistency, pii-leak]
  rag: [groundedness]
  agents: [task-completion]
```

A bundle lists families, not versions. Which versions of a subscribed family a project runs is decided by the
project's update policy and version tags (§3.3). Adding a family to a bundle deploys it to every `auto`
subscriber on the next merge. `manual` subscribers only get a "deferred" notice until they pin a version.

## 3. Settings and projects

### 3.1 `settings.yaml`

Platform-wide, owned by the platform team. All fields sit under a top-level `settings:` key.

| Field | Default | Meaning |
|---|---|---|
| `managedBy` | `ai-platform` | Team name shown in the banner of every managed evaluator. |
| `defaultHost` | `https://cloud.langfuse.com` | Langfuse base URL. Projects can set `host` (other regions, self-hosted). |
| `defaultUpdates` | `auto` | Update policy of projects that do not set `updates` (3.3). |
| `evaluatorNamePattern` | `platform.{key}.v{major}` | Must contain `{key}` and `{major}`. Changing it renames every managed evaluator (a metadata-only update). |
| `ruleNamePattern` | `{evaluatorName}` | Name of the single rule. |
| `ruleNameWithSuffixPattern` | `{evaluatorName}#{suffix}` | Name of each rule when a project defines `rules:`. |
| `onDrift` | `overwrite` | Default policy when a managed evaluator was edited outside the propagator (`overwrite`, `fail` or `skip`). CLI `--on-drift` wins. |
| `removalMode` | `disable` | What happens to platform objects a project should no longer run. `disable` turns rules off and keeps evaluators; `delete` deletes rules and evaluators. `--prune` forces delete for one run. |

> **Renaming rules:** rules are matched by name, so changing a rule pattern creates new rules and retires the
> old-named ones.

### 3.2 `projects/<name>.yaml`

One file per Langfuse project, owned by the team that owns the project (see `ci/CODEOWNERS.example`). The file
name is the project name. Files starting with `_` are ignored; `projects/_template.yaml` is the starting point.
[AGENTS.md](../AGENTS.md) walks through creating one.

| Field | Meaning |
|---|---|
| `name` | Optional. If present it must equal the file name. Used in the ledger, CLI flags and the default env var names. |
| `description`, `owner` | Free text. |
| `host` | Overrides `settings.defaultHost`. |
| `publicKeyEnv` / `secretKeyEnv` | Env vars holding this project's API key pair. Defaults: `LANGFUSE_PK_<NAME>` / `LANGFUSE_SK_<NAME>`, with the name upper-cased and `-` turned into `_`. The JSON map in `LANGFUSE_PROJECT_KEYS` is the fallback. |
| `enabled` | `false` skips the project unless it is named with `--project`. |
| `updates` | `auto` or `manual` (3.3). Default: `settings.defaultUpdates`. |
| `bundles` | Bundles to subscribe to. |
| `evaluators` | Extra individual families. |
| `exclude` | Families to drop from the bundles. |
| `modelConfig` | Judge model for every platform LLM evaluator in this project. `null` means the project default; omitting it means the catalog value. |
| `overrides.<key>` | Per-family adjustments (3.4). An entry with every field commented out is allowed and changes nothing. |

### 3.3 Update policy and version tags

For every subscribed family, the propagator picks the catalog versions the project runs, at most one per major:

| Configuration | Versions deployed |
|---|---|
| `overrides.<key>.version: "2.1"` | exactly 2.1 |
| `overrides.<key>.version: "2"` | the latest 2.x: new minors arrive automatically, new majors do not |
| `overrides.<key>.version: ["1.0", "2.1"]` | both, side by side (one tag per major) |
| no `version`, policy `auto` | the latest minor of every major that is not retired |
| no `version`, policy `manual` | **held**: whatever is deployed is left untouched (not created, updated, disabled or deleted, even with `--prune`) |

The policy is `overrides.<key>.updates`, else the project's `updates`, else `settings.defaultUpdates`. A
`version` together with `updates: auto` on the same override is rejected as contradictory.

- Version tags must be quoted strings (`"2.1"`). An unquoted number is rejected, because YAML reads `2.10` as
  `2.1`.
- A `version` lists every major the project runs for that family. Majors that are not listed are removed from the
  project (rules disabled, or deleted with `removalMode: delete` / `--prune`).
- Pinning a tag older than the deployed one rolls the evaluator back: same evaluator id, a new Langfuse version
  with the older definition.
- Retired majors stop everywhere: a pin to a retired major is ignored with a warning.
- Plans tell pinned and held projects about newer versions ("update available 2.0 -> 2.1", "new major
  available", "deferred"), with the changelog's first sentence. They never act on them.
- A pinned version also pins that version's `defaultRule`. The project's own overrides still apply on top.

### 3.4 `overrides.<key>`

Unset fields inherit from the deployed version's `defaultRule` and definition.

| Field | Effect |
|---|---|
| `version` | Version tag(s), see 3.3. |
| `updates` | `auto` or `manual` for this family only, see 3.3. |
| `enabled` | Rule on or off for this project. |
| `sampling` | Replaces the sampling rate. |
| `filter` | **Replaces** the default filter list. |
| `extraFilter` | **Appended** to the (default or replaced) filter list. This is the common case, e.g. "only my `search-chat` traces". |
| `variableMapping` | Rule-level mapping override, e.g. "my context is in `metadata.rag.chunks`". The evaluator definition stays identical across projects. |
| `modelConfig` | Judge model for this family only. It takes precedence over the project-level `modelConfig`. Explicit `null` means the project default. |
| `rules: [...]` | Several rules for the same evaluator. Each item has a required `suffix` and optional `enabled`, `sampling`, `filter`, `extraFilter`, `variableMapping`. Item values win over the override-level values, which win over the catalog. Both `extraFilter` lists are appended. |

Model precedence: `overrides.<key>.modelConfig` → `project.modelConfig` → catalog `modelConfig` → project default
evaluation model.

## 4. Commands that help when editing

```bash
eval-propagator catalog                          # evaluators, version tags, changelogs, who runs what
eval-propagator diff answer-helpfulness 2.0 2.1  # what a version bump changes
eval-propagator validate                         # all checks, no network
eval-propagator validate --base origin/main      # plus: released versions were not edited
eval-propagator render --project search-assistant | jq '.rules'   # what exactly a project will get
eval-propagator plan --offline --project search-assistant
eval-propagator affected --base origin/main      # which projects a change reaches
```
