# AGENTS.md

Instructions for coding agents (and people) working in this repository. Read this before you edit anything.

## What this repository does

This repository deploys a shared set of **Langfuse evaluators** (LLM-as-a-judge and code evaluators) to many
Langfuse projects. A platform team maintains the evaluators in `catalog/`. Each product team describes its own
Langfuse project in **one file, `projects/<project-name>.yaml`**: which evaluators to run, how to adapt them to its
data, and whether to receive new evaluator versions automatically.

When a pull request changes files, CI comments a plan for every project whose result changes. On merge, CI deploys
those projects through the Langfuse public API, each one in its own job. Nothing is deployed by hand.

In Langfuse, every evaluator deployed from here is named `platform.<key>.v<major>`, and its scores carry the same
name. A team's own evaluators are never touched.

## Who edits what

| Path | Owner | Can a product team's agent edit it? |
|---|---|---|
| `projects/<your-project>.yaml` | the team that owns that Langfuse project | **Yes, this is the only file you normally touch** |
| `projects/<other-project>.yaml` | other teams | No |
| `projects/_template.yaml` | platform team | No: copy it, do not edit it |
| `catalog/`, `settings.yaml` | platform team | No (see "Platform-team tasks" if you are the platform team) |
| `src/`, `tests/`, `ci/` | platform team | No |
| `ledger/` | CI only | Never. CI appends to it |

If your team needs an evaluator that the catalog does not have, do not add it to `catalog/`. Create it as a
team-owned evaluator directly in your Langfuse project, or ask the platform team to add it to the catalog.

## Set up a project file (product teams)

### 1. Install and look at the catalog

```bash
pip install -e .                      # from the repository root; Python 3.10+
eval-propagator catalog               # evaluators, versions, changelogs, bundles, and which project runs what
eval-propagator catalog --json        # the same, machine-readable
```

For each evaluator, `catalog` shows the evaluator name, score type, rule target (`observation` or `trace`), the
prompt variables it needs, every version tag with its changelog, and the bundles it belongs to.

### 2. Find the facts about the team's application

Look at the application code that sends traces to Langfuse before you write any filter or mapping:

- **The Langfuse project name.** It becomes the file name: `projects/<name>.yaml`, lowercase, digits, `-` or
  `_`. Use the same slug the team uses for the project (ask if unsure).
- **Host.** `https://cloud.langfuse.com` (EU, the default), `https://us.cloud.langfuse.com`, or a self-hosted URL.
- **Environment.** The catalog filters on `environment = production`. Check what the app sets (SDK `environment`
  argument or `LANGFUSE_TRACING_ENVIRONMENT`). If production traffic uses another name, override `filter`.
- **Trace names.** Filters on `traceName` only match if the app sets a trace name. With the Python SDK v4, the
  root span's name does **not** become the trace name; the app must use `propagate_attributes(trace_name=...)`. A
  filter on a trace name the app never sets matches nothing, silently.
- **Where the data lives.** LLM judges read `input`, `output` and sometimes `metadata` (for example retrieved RAG
  context). If the app stores context somewhere other than the catalog default, add a `variableMapping` override
  with the right `jsonPath`.
- **Agents.** Trace-level evaluators (target `trace`) score whole conversations. If the project runs several
  agents, use `rules:` with one `suffix` and `filter` per agent.

### 3. Create the file

```bash
cp projects/_template.yaml projects/<name>.yaml
```

Edit it. A minimal file is valid:

```yaml
description: Customer support chatbot
owner: customer-care-team
bundles: [baseline]
```

The three files in `projects/` (other than the template) are worked examples:

| File | Pattern |
|---|---|
| `search-assistant.yaml` | `updates: auto`, own judge model, custom RAG context location, extra trace-name filter |
| `vendor-copilot.yaml` | `updates: manual`, every evaluator pinned to a version tag, two rules for one agent evaluator |
| `customer-support-bot.yaml` | defaults, plus one evaluator held on major 1 while dashboards migrate |

### 4. Choose how the project receives new versions

Catalog versions are tags like `2.1`: **major** `2`, **minor** `1`.

- A **minor** release keeps the score's meaning and scale (wording, clarified rubric). It updates the same
  Langfuse evaluator in place.
- A **major** release changes the meaning or scale. It is a new evaluator and score series
  (`platform.<key>.v3`) that runs next to the old one.

| You want | Write |
|---|---|
| Every new version as soon as the platform team merges it | `updates: auto` (the default) |
| Nothing changes until you decide | `updates: manual` and a `version` tag per evaluator |
| One evaluator frozen, the rest automatic | `updates: auto` and `overrides.<key>.version: "2.1"` |
| Minor fixes automatically, but no new major | `overrides.<key>.version: "2"` |
| Two majors side by side while you compare them | `overrides.<key>.version: ["1.0", "2.1"]` |
| Automatic for one evaluator in a manual project | `overrides.<key>.updates: auto` |

Rules:

- **Quote version tags**: `version: "2.1"`. An unquoted `2.1` is a YAML number and is rejected.
- **A `version` lists every major you run for that evaluator.** Majors you leave out stop in your project: their
  rules are disabled. If the project runs v1 and v2 and you want to freeze v2, write `["1.0", "2.1"]`, not
  `"2.1"`. Before pinning, check what runs today with `eval-propagator render --project <name>` or
  `eval-propagator catalog` ("used by").
- Pinning an *older* tag than the one deployed rolls the evaluator back to that version.
- With `updates: manual`, an evaluator that has no `version` tag is **left exactly as deployed**. It is never
  created, updated or removed, and the plan says "deferred". Set a tag to deploy or update it.
- A pinned project still sees new versions: plans show `update available 2.0 -> 2.1`. To review the change, run
  `eval-propagator diff <key> 2.0 2.1`. To accept it, change the tag in your file and open a PR.
- When the platform team **retires** a major, it stops in every project, pins included.

### 5. Check the file locally (no credentials needed)

```bash
eval-propagator validate                                  # schema and cross-checks for every file
eval-propagator render --project <name>                   # exact evaluators and rules your project will get
eval-propagator plan --offline --project <name>           # what a first deploy would create
```

`validate` must print `OK`. Then read the `render` output: check the versions, the filters and the sampling of
every rule. Fix every `ERROR`. Read every `WARN`: they explain deferred evaluators, available updates and
deprecations.

### 6. Credentials and the pull request

- **Never** put API keys in any file. CI reads each project's key pair from the secrets `LANGFUSE_PK_<NAME>` and
  `LANGFUSE_SK_<NAME>` (the name upper-cased, `-` becomes `_`), for example `LANGFUSE_PK_CUSTOMER_SUPPORT_BOT`.
  Ask the platform team to add them. A project needs one LLM connection (or a default evaluation model) for the
  LLM judges.
- Open a PR that changes only `projects/<name>.yaml`. CI comments the live plan for your project only. On merge,
  only your project is deployed.

### Field reference (project file)

| Field | Meaning |
|---|---|
| `description`, `owner` | Free text: what the app is, who owns the project |
| `host` | Langfuse base URL; default `settings.defaultHost` |
| `publicKeyEnv`, `secretKeyEnv` | Custom secret names (rarely needed) |
| `enabled` | `false` skips the project in deploys |
| `updates` | `auto` or `manual` (default from `settings.defaultUpdates`, normally `auto`) |
| `bundles` | Bundles to run, e.g. `[baseline, rag]` |
| `evaluators` | Extra single evaluators |
| `exclude` | Evaluators to drop from the bundles |
| `modelConfig` | `{provider, model}` for every platform LLM judge; the provider must match an LLM connection in the project |
| `overrides.<key>.version` | Version tag(s): `"2.1"`, `"2"` or a list with one tag per major |
| `overrides.<key>.updates` | `auto` or `manual` for this evaluator only |
| `overrides.<key>.sampling` | 0 to 1 |
| `overrides.<key>.extraFilter` | Filters appended to the catalog's filter |
| `overrides.<key>.filter` | Replaces the catalog's filter |
| `overrides.<key>.variableMapping` | Where each prompt variable comes from (`source`, optional `jsonPath`) |
| `overrides.<key>.modelConfig` | Judge model for this evaluator only |
| `overrides.<key>.enabled` | `false` turns the evaluator's rules off |
| `overrides.<key>.rules` | Several rules: each has `suffix` plus optional `enabled`, `sampling`, `filter`, `extraFilter`, `variableMapping` |

Filter columns and operators: `docs/CATALOG_REFERENCE.md` §1.4. Trace-target rules accept fewer columns and
operators, and can only map variables from `threads`.

### Common errors

| Message | Fix |
|---|---|
| `write version tags as quoted strings` | `version: "2.1"`, not `version: 2.1` |
| `version '1.7' is not in the catalog (available: ...)` | Pick a tag listed by `eval-propagator catalog` |
| `selects major 2 twice` | One tag per major: `["1.0", "2.1"]`, not `["2.0", "2.1"]` |
| `'updates: auto' contradicts` a version | A tag already pins the evaluator: remove `updates` or `version` |
| `name ... must match the file name` | Remove `name:` or rename the file |
| `duplicate key 'overrides'` | A key appears twice (often a second `overrides:` block); merge them into one |
| `prompt variables [...] are not mapped` | Your `variableMapping` must map every variable the prompt uses |
| `trace rules can only map from 'threads'` | Trace-target evaluators read the conversation, not observation fields |
| `modelConfig provider 'x' has no LLM connection` (plan) | Create that LLM connection in the Langfuse project, or change `modelConfig` |

## Platform-team tasks

Only for agents working for the platform team that owns `catalog/` and `settings.yaml`.

- **Release a minor version** (same meaning and scale). Copy the latest version file to the next minor, then
  change the copy, for example `cp v2.1.yaml v2.2.yaml`. Update `changelog` (one or two sentences: the first
  sentence is shown to teams as the reason to update) and the header comment. **Never edit a released version
  file, or a source file a released version uses.** Teams pin them, and CI rejects such edits
  (`validate --base`). A code evaluator's new version gets its own source file, e.g. `pii_leak_v1_1.py`.
- **Release a major version** (the meaning or scale changes). Add `v<N+1>.0.yaml`, add the major to
  `family.yaml` (`majors: {N+1: {lifecycle: active}}`), and mark the old major `deprecated` with a `retireAfter`
  date. Read `docs/VERSIONING.md` first.
- **Retire a major**: `lifecycle: retired` in `family.yaml`. Its rules are disabled in every project.
- **Add an evaluator**: a new folder `catalog/evaluators/<key>/` with `family.yaml` and `v1.0.yaml`, then add the
  key to a bundle in `catalog/bundles.yaml`. Field reference: `docs/CATALOG_REFERENCE.md` §1.
- Before opening a PR: `eval-propagator validate --base origin/main`, `pytest -q`, and
  `eval-propagator affected --base origin/main` to see which projects the change reaches.
- Code changes in `src/` need tests in `tests/`. `tests/fake_langfuse.py` validates requests against the vendored
  Langfuse OpenAPI schemas; no network is needed.

## Repository map

```text
AGENTS.md                         this file
settings.yaml                     platform-wide settings (naming, default host, default update policy)
projects/<name>.yaml              one file per Langfuse project
projects/_template.yaml           starting point for a new project file
catalog/bundles.yaml              named groups of evaluators
catalog/evaluators/<key>/         family.yaml + one immutable v<major>.<minor>.yaml per released version
ledger/<name>.jsonl               deployment history per project (CI writes it)
src/eval_propagator/              the tool
docs/                             ARCHITECTURE, CATALOG_REFERENCE, VERSIONING, OPERATIONS
ci/github-workflows/              PR plan, per-project deploy on merge, nightly drift check
```
