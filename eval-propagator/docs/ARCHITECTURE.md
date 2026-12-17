# Architecture

## 1. Problem

In Langfuse, evaluators (how to score) and evaluation rules (what to score, how often) belong to one project. Large
organizations usually run many projects, often one per team or per application. A central AI platform team wants
three things:

1. **A minimum standard everywhere.** Every LLM application gets the same baseline evaluators, so quality, safety
   and language can be compared across teams.
2. **No reinvention.** Teams that are new to evals get good evaluators without writing judge prompts. Mature teams
   keep their own custom evaluators next to the shared ones.
3. **Central control of changes.** An evaluator is reviewed once and updated everywhere, and score series stay
   interpretable when an evaluator changes.

Until Langfuse has organization-level evaluators, the public API provides the building blocks:

- `POST/PATCH/DELETE /api/public/v2/evaluators` (stable evaluator id; a definition change creates a new version);
- `POST/PATCH/DELETE /api/public/v2/evaluation-rules` (filters, sampling, evaluator assignments with optional
  per-rule variable mapping);
- `GET /api/public/v2/evaluators/{id}/versions` (full definition and timestamp of every version);
- `GET /api/public/llm-connections` (which judge model providers a project has).

`eval-propagator` is a declarative reconciler on top of those endpoints. It works like Terraform for evaluators:
desired state lives in Git, `plan` shows the difference, and `apply` closes it.

## 2. Components

| Module | Responsibility |
|---|---|
| `catalog.py` | Pydantic models and loader for `settings.yaml`, `catalog/` (`family.yaml` + one file per version) and `projects/<name>.yaml`. It does structural validation and cross-references (bundles, keys, version tags, folder/file naming) and loads code evaluator sources. |
| `filters.py` | Local copy of the API's filter contract: columns, the filter type per column, and operators. Trace rules get the reduced column and operator set. |
| `desired.py` | Builds one project's **desired state** from catalog + subscription + update policy + overrides. It selects the catalog version per major (§3.4), resolves the judge model, renders code evaluator placeholders, expands per-project rules, and validates variable mappings against each rule's target. Its `fingerprint()` drives change detection (§5). |
| `normalize.py` | Canonical forms for evaluator definitions and rules, the definition hash, and the ownership marker (build/parse). |
| `client.py` | HTTP client: Basic auth with a project key pair, cursor/page pagination, and retries with backoff and `Retry-After` (POSTs are only retried on 429). |
| `planner.py` | Diffs desired against live state for one project and returns an ordered `ProjectPlan` of actions. Some actions are blocked, with a reason. |
| `executor.py` | Executes runnable actions in order, resolves ids of newly created evaluators for rule assignments, isolates failures, and writes ledger entries. |
| `ledger.py` | Append-only JSONL deployment ledger, one file per project, plus the hash-to-git-revision join used by `history`. |
| `gitref.py` | Reads the repository at another git revision, for `affected` and for the released-version immutability check. |
| `report.py` | Text output for terminals and Markdown for PR comments and `$GITHUB_STEP_SUMMARY`. |
| `cli.py` | Commands (including `catalog`, `diff` and `affected`), credential resolution, parallel planning across projects. |

## 3. Data model

### 3.1 Catalog (what the platform team writes)

- An **evaluator family** is identified by a `key`, for example `answer-helpfulness`, and lives in
  `catalog/evaluators/<key>/`.
- `family.yaml` holds the title, owner and labels, and the **lifecycle of each major**:
  - `active`: deployed;
  - `deprecated`: still deployed, flagged in plans and status, with an optional `retireAfter` date;
  - `retired`: no longer deployed anywhere, pins included; its rules are disabled, or deleted with `--prune`.
- Each **released version** is its own immutable file, `v<major>.<minor>.yaml`, holding the full Langfuse
  definition, a `defaultRule` and a `changelog`:
  - for LLM-as-a-judge: prompt, output definition, default variable mapping, optional model;
  - for code evaluators: the source file and its language.
- **Bundles** (`catalog/bundles.yaml`) are named lists of families.
- `settings.yaml` holds platform-wide settings (naming, default host, default update policy, drift and removal
  policies).

Keeping old versions as files, instead of reconstructing them from git history, makes pins work offline, in
forks and in local runs, and keeps every deployable definition reviewable in the working tree. The cost is some
duplication between versions; `eval-propagator diff` shows the real change, and PR checks stop anyone from editing
a released file.

### 3.2 Projects (who gets what)

Each Langfuse project is one file, `projects/<name>.yaml`, owned by the team that owns the project (CODEOWNERS).
It holds:

- credentials, by environment variable name;
- subscriptions: `bundles`, single `evaluators`, and `exclude`;
- the update policy, `updates: auto | manual`;
- an optional project-wide `modelConfig`;
- per-family `overrides`: `version` tags, `updates`, `enabled`, `sampling`, `filter`, `extraFilter`,
  `variableMapping`, `modelConfig`, and `rules[]` for several rules per evaluator.

Field-by-field semantics are in [CATALOG_REFERENCE.md](CATALOG_REFERENCE.md). [AGENTS.md](../AGENTS.md) is the
guide for teams (and their coding agents) writing these files.

### 3.3 What gets created in a Langfuse project

For every `(key, major)` whose version the project selects (§3.4):

- **One evaluator**, named `platform.<key>.v<major>` (`settings.evaluatorNamePattern`).
  - Its definition is the catalog definition. The project's model override is the only per-project input that
    changes the evaluator itself.
  - Its description is the catalog description, then a banner, then the **ownership marker**:
    ```
    Rates how well the application's final answer resolves ...

    [Platform evaluator managed by ai-platform, catalog version 2.1. Do not edit it in the UI: changes are overwritten on the next sync.]

    eval-propagator:v1 key=answer-helpfulness major=2 hash=4aaf6a1bc2c0 version=2.1
    ```
- **One or more rules**, named `platform.<key>.v<major>`, or `platform.<key>.v<major>#<suffix>` when the project
  defines several. Each rule assigns only that evaluator.
  - Per-project variable mappings live on the rule's assignment (`variableMapping` override), not on the evaluator.
  - So one evaluator definition, and one score meaning, can be fed from different data locations in different
    projects.

The design keeps project-specific *data plumbing* (filters, mappings, sampling) on rules, and the *judgement* (prompt,
scale, model) on the evaluator. Two projects running `platform.groundedness.v1` therefore apply the same rubric, even
if their retrieved context sits under different metadata keys.

### 3.4 Version selection (`desired.select_versions`)

For each subscribed family, at most one version per major:

1. If `overrides.<key>.version` is set, each tag selects one version: `"2.1"` exactly, `"2"` the latest 2.x.
   Pins to retired majors are dropped with a warning. Newer minors or majors become plan notices.
2. Otherwise, if the family's policy is `auto` (`overrides.<key>.updates`, then the project's `updates`, then
   `settings.defaultUpdates`), the latest minor of every major that is not retired is selected.
3. Otherwise, the policy is `manual` and the family is **held**: no version is selected, and the planner leaves
   every live object of that family as it is (step 4 below). A team can therefore switch to `manual` without
   losing what already runs.

Projects that run different minors of one major share the evaluator name and score series. The marker's
`version=` field and `history` tell them apart.

## 4. Reconciliation algorithm (`planner.plan_project`)

Inputs: the desired state for one project, live evaluators, live rules, live LLM connections, and the options
(`on_drift`, `removal_mode`, `prune`, `adopt`).

**Step 1: index live state.**

- An evaluator is *managed* when its description contains a parseable marker. The marker gives `(key, major, hash)`.
- If several evaluators carry the marker for the same `(key, major)`, the oldest is managed and the others count as
  leftovers. They are removed by the removal step, which only deletes with `--prune`.
- Everything without a marker is *team-owned* and never modified.

**Step 2: evaluators.** For each desired evaluator:

1. **Preflight.** If the judge has an explicit `modelConfig` whose `provider` has no LLM connection in the project,
   the evaluator and its rules are blocked, and the project reports an error. Other evaluators in the project still
   proceed. Without a `modelConfig`, the judge uses the project's default evaluation model; a project with no LLM
   connection at all gets a warning.
2. **Not deployed.** The evaluator is created. If an unmanaged evaluator already has the exact platform name, the
   create is blocked: rename it, or run with `--adopt` to take it over. Adopting replaces its definition and adds
   the marker, and keeps its id and existing scores.
3. **Deployed.** The tool computes `live_hash = hash(canonical(live definition))`.
   - If `live_hash ≠ marker.hash`, the definition was changed outside the propagator: **drift**.
   - If `live_hash ≠ desired_hash`, the tool updates the evaluator with a full-definition PATCH, which creates a new
     Langfuse version. On drift, `on_drift` decides: `overwrite` (default) restores the catalog, `fail` blocks the
     update, `skip` leaves the evaluator alone with a warning.
   - If only the name or description differ, the tool sends a metadata-only PATCH, which creates no new version.
   - A type change (judge ↔ code) is blocked, because Langfuse cannot change an evaluator's type. Bump the major
     instead.
   - Paused evaluators (for example, a broken model connection) are reported as warnings.

**Step 3: rules.** For each desired rule:

- The tool looks for a live rule with the same name that assigns the managed evaluator.
- If none exists, the rule is created. If the evaluator is also new in this run, the assignment holds a placeholder,
  which is resolved at apply time.
- If the live rule's `target` differs, it is **replaced** (delete and create), because targets are immutable.
- Otherwise the tool compares the canonical `(enabled, sampling, filter, assignments)`. On any difference it sends a
  PATCH with the full desired rule. That also reverts sampling or filters someone edited in the UI.

**Step 4: removals.**

- A rule is *managed* when it assigns a managed evaluator and its name starts with that evaluator's name. Managed
  rules that are no longer desired are disabled; with `removalMode: delete` or `--prune` they are deleted. This
  covers a removed suffix or a retired, unpinned or unsubscribed evaluator.
- Managed evaluators that are no longer desired are deleted only with `--prune`. Langfuse keeps the scores they
  already produced.
- Rules that a team created by hand and attached to a platform evaluator are never touched. They show up as
  warnings.
- Families that are **held** (`manual`, no version tag) are skipped entirely: their evaluators and rules are
  neither updated, disabled nor deleted, even with `--prune`.

**Execution order** (`planner.ORDER`):

```
create_evaluator → update_evaluator → update_evaluator_metadata → replace_rule → create_rule → update_rule
→ disable_rule → delete_rule → delete_evaluator
```

Evaluators exist before the rules that reference them. Rules are removed before their evaluators, so Langfuse never
disables a rule implicitly because its last assignment disappeared.

## 5. Change detection and per-project deploys (`eval-propagator affected`)

A merge deploys only the projects whose **desired state** changed. `affected --base <rev>` builds every enabled
project's desired state twice, from the working tree and from `<rev>`. It compares their `fingerprint()`: a hash
of the rendered evaluator bodies, rules, held families, selected versions, target host, credential names and the
drift and removal policies. Projects with different fingerprints are affected. That covers:

- a change to `projects/<name>.yaml` (only that project);
- a new catalog version, bundle change or setting change (exactly the projects that would run something different;
  pinned and held projects are not affected by releases they do not take);
- a new project file.

Two cases select every enabled project: a change to the propagator itself (`src/`, `pyproject.toml`), because
planning behaviour may change; and a base revision that cannot be used (first push, force push, or a base that does
not load). A deleted project file is reported, not deployed: the propagator stops managing that project, and its
platform evaluators stay in Langfuse.

The apply workflow runs one matrix job per affected project. Each job writes its ledger entries to a fresh
directory. A final job appends them to `ledger/<project>.jsonl` on `main`, so parallel jobs never conflict.
The nightly drift check still plans every project, because drift happens in Langfuse, not in git.

## 6. Canonicalisation and hashing

Desired and live objects are compared through `normalize.definition_of()`:

- `prompt`: always a list of `{role, content}`. A string prompt becomes one `user` message, which is how the API
  treats the string shortcut.
- `variableMapping`: sorted by variable; a missing `jsonPath` becomes `null`; an empty list becomes `null`.
- `outputDefinition`: drops `null` and empty-string fields and the internal `version`, and casts numbers to float.
- `modelConfig`: `{provider, model}` or `null`.
- `code`: `sourceCode`, after placeholder rendering, and `sourceCodeLanguage`.

The definition hash is the first 12 hex characters of SHA-256 over the sorted-key JSON of that canonical form. After
every create or update, the executor hashes what Langfuse returned. If the two hashes differ, it warns. Such a
mismatch means the API normalized something in a way `normalize.py` does not, and the next run would show a false
change. Rules are compared through `rule_state()`: filters are sorted and list values sorted, sampling is rounded,
and assignments are sorted by evaluator id.

## 7. Failure handling

- **Per project.** In CI, each affected project is deployed in its own job (`fail-fast: false`). Locally, projects
  are planned in parallel (`--parallel`, default 4) and applied one by one. If a project cannot be read (missing
  credentials, 401, network), that project reports an error and the others continue.
- **Per object.** If an evaluator create or update fails, every rule action for that evaluator is skipped in this
  run. Other evaluators continue. The process exits with `1`, and the next run picks up where this one stopped,
  because the plan is computed from live state every time.
- **HTTP.**
  - GET, PATCH and DELETE are retried on 429 and 5xx, honouring `Retry-After`, with exponential backoff and jitter.
  - POST is retried only on 429 or on a failed connection. A 5xx may have created the object, and a blind retry
    could create a duplicate. If that happens anyway, the duplicate carries the marker and is treated as a leftover.
- **Concurrency.** CI serialises deploy runs with a concurrency group; inside a run, each project has its own
  job and its own ledger file. The tool itself takes no lock.

## 8. Security

- Credentials are project-scoped Langfuse API keys. They are read from environment variables (CI secrets) or from
  one JSON secret, and are never written to disk, the ledger or logs.
- The tool needs read/write access to evaluators and evaluation rules, plus read access to LLM connections. Langfuse
  project API keys carry no finer-grained scopes; treat them as project admin credentials and give them only to the
  apply job.
- Pull requests from forks receive no secrets, so their plans run `--offline`.
- Code evaluators run in Langfuse's sandbox: standard library only, no network, 2 s limit. Review their sources like
  any production code.

## 9. Assumptions and known limits

These come from the public API contract. Confirm them in a sandbox project during the
[first-run checklist](OPERATIONS.md#2-first-run-checklist).

1. **Score name of LLM-as-a-judge evaluators.** The v2 API has no separate score-name field. The design assumes that
   managed judges write scores under the evaluator name (`platform.<key>.v<major>`). If Langfuse names them
   differently, the major-in-name convention still identifies the evaluator, but score series must then be told apart
   by evaluator rather than by score name.
2. **No per-score evaluator version for LLM judges.** Langfuse does not stamp the evaluator version on the score.
   Attribution relies on three things (see [VERSIONING.md](VERSIONING.md)):
   - the major version in the name;
   - Langfuse's version timestamps, joined with the ledger;
   - for code evaluators, version metadata written on every score.

   Evaluations that are queued while a deploy happens may straddle the version change, so treat a few minutes around
   each deploy as ambiguous.
3. **Normalization.** If the API returns a definition in a form `normalize.py` does not canonicalise, plans show a
   false "definition changed" on every run. The executor warns about this right after the first apply.
4. **Supported evaluator types:** `llm_as_judge` and `code`. `decision_model` evaluators are left alone; they are
   simply not managed.
5. **Ownership** relies on the description marker and the naming convention, because Langfuse has no labels on
   evaluators. If a user deletes the marker in the UI, the propagator no longer recognises the evaluator. The next
   plan blocks on the name collision, and `--adopt` resolves it.
6. **LLM connections are not propagated.** Each project must already have the judge model's connection. Preflight
   checks this. Langfuse's organization-level LLM connection endpoints could automate it later.
7. **One API key pair per project.** Organization API keys can create project keys
   (`/api/public/organizations/apiKeys`). A future version could use this to onboard projects automatically.
