# eval-propagator

**A central catalog of Langfuse evaluators, deployed to many Langfuse projects from Git.**

Langfuse evaluators and evaluation rules live inside a project. There are no organization-level evaluators.
A platform team that wants every LLM application to meet the same minimum standard (helpfulness, language,
PII, groundedness, agent task completion) would have to rebuild the same evaluators by hand in every project and keep them in sync.

`eval-propagator` does that work for you. The platform team keeps evaluators as versioned YAML in one repository.
Each team describes its Langfuse project in its own file, `projects/<name>.yaml`: which evaluators it runs, how
they adapt to its data, and whether it takes new evaluator versions automatically or only when it changes a
version tag. On every merge to `main`, CI deploys exactly the projects whose result changed, each in its own job,
through the Langfuse public API (`/api/public/v2/evaluators` and `/api/public/v2/evaluation-rules`).

**Teams and coding agents setting up a project: start with [AGENTS.md](AGENTS.md).**

```
 platform team                          teams                      eval-propagator           Langfuse projects
 ┌────────────────────────────────┐    ┌──────────────────────┐   ┌──────────────────┐     ┌──────────────────────┐
 │ catalog/evaluators/<key>/      │    │ projects/            │   │ validate / diff  │     │ search-assistant     │
 │   family.yaml                  │    │   search-assistant   │   │ affected (which  │     │   platform.* evals   │
 │   v2.0.yaml  v2.1.yaml  ...    │ ─► │   vendor-copilot   │ ─►│   projects?)     │ ──► │   + team's own evals │
 │ catalog/bundles.yaml           │    │   customer-support-bot│   │ plan / apply     │     ├──────────────────────┤
 │ settings.yaml                  │    │   (one file each)    │   │ status / history │     │ vendor-copilot ... │
 └────────────────────────────────┘    └──────────────────────┘   └────────┬─────────┘     └──────────────────────┘
     PR: plan for the affected projects as a comment                       ▼
     merge: one deploy job per affected project                  ledger/<project>.jsonl
```

## What it does

- **One source of truth.** You write each evaluator once: judge prompt, score type, variable mapping and default
  rule. Every released version is an immutable file (`v2.1.yaml`) that any project can run.
- **Teams choose when to take new versions.** Per project or per evaluator:
  - `updates: auto` (the default) deploys new versions as soon as the platform team merges them;
  - a version tag (`version: "2.1"`) defers updates until the team changes the tag; `"2"` takes minor updates
    but no new majors;
  - `updates: manual` holds every untagged evaluator exactly as deployed.

  Plans always show what is available ("update available 2.1 -> 2.2" plus the changelog), and
  `eval-propagator diff` shows the change.
- **One file per project, deployed on its own.** `projects/<name>.yaml` is owned by its team (CODEOWNERS). A merge
  deploys a project when its file changes, or when a catalog version, bundle or setting it actually runs changes.
  Each affected project gets its own CI job, plan comment section and ledger file.
- **Bundles and subscriptions.** Projects subscribe to bundles (`baseline`, `rag`, `agents`) or to single
  evaluators. A team that has never written an eval gets the baseline on its first merge.
- **Per-project adaptation without forking.** A project can override sampling, filters, variable mapping (its own
  context location), the judge model (its LiteLLM connection), or split one evaluator into several rules (one per
  agent).
- **Platform-owned objects are easy to tell apart.** Managed evaluators use the `platform.<key>.v<major>` name,
  which is also the score name. Their description carries a banner with the catalog version and a
  machine-readable ownership marker. The propagator only touches objects that carry its marker. Team-owned
  evaluators and rules are never modified.
- **Versioning you can reason about.**
  - A *minor* version (wording, a clarified rubric) updates the evaluator in place. Langfuse records a new
    evaluator version.
  - A *major* version (a different scale or meaning) creates a new evaluator and score series. It runs side by
    side with the old one until the old one is retired, so teams can compare the two series before switching
    dashboards.
  - `eval-propagator history --at <timestamp>` tells you which catalog version was live when a score was written.
- **Safe by default.**
  - Plan before apply, with the plan posted on every pull request.
  - Checks that run locally before any deploy: filter columns and operators, prompt variable mappings, score
    definitions, version tags.
  - Released versions cannot be edited: the PR check rejects it.
  - Preflight check that the judge model's LLM connection exists in the project.
  - When an evaluator is no longer wanted, its rules are disabled; nothing is deleted unless you pass `--prune`.
  - Each project is deployed on its own, so a failure in one project does not stop the others.
- **Drift detection.** If someone edits a platform evaluator or rule in the Langfuse UI, the next plan shows it. The
  nightly drift job flags it. Apply restores the catalog definition, or refuses to with `--on-drift fail`.
- **Audit trail.** Every change is appended to `ledger/<project>.jsonl`: timestamp, git SHA, actor, catalog
  version, Langfuse evaluator version and definition hash.

## Quick start

```bash
pip install -e ".[dev]"

eval-propagator catalog                   # offline: evaluators, version tags, changelogs, who runs what
eval-propagator validate                  # offline: checks settings.yaml, catalog/ and projects/*.yaml
eval-propagator render --project vendor-copilot   # offline: exact API payloads for one project
eval-propagator diff answer-helpfulness 2.0 2.1     # offline: what a version bump changes
eval-propagator affected --base origin/main          # offline: projects whose desired state changed
eval-propagator plan --offline            # offline: what would be created in empty projects

export LANGFUSE_PK_VENDOR_COPILOT=pk-lf-...   # project-scoped API keys (see docs/OPERATIONS.md)
export LANGFUSE_SK_VENDOR_COPILOT=sk-lf-...
eval-propagator plan --project vendor-copilot          # read-only diff against the live project
eval-propagator apply --project vendor-copilot --yes   # make it so
eval-propagator status --project vendor-copilot        # catalog versions, paused evaluators, rules, drift
eval-propagator history --project vendor-copilot --key answer-helpfulness --at 2026-12-10T14:00:00Z
pytest -q                                                 # no network needed
```

## Commands

| Command | Network | What it does |
|---|---|---|
| `catalog [--key K] [--json]` | no | Lists evaluator families, majors and lifecycle, every version tag with its changelog, bundles, and which version each project runs. |
| `diff KEY FROM TO` | no | Unified diff between two catalog versions (and their source files). |
| `validate [--base REF]` | no | Loads and validates settings, catalog and project files, and builds every project's desired state. With `--base`, also fails if a released version file (or a source file it uses) changed since `REF`. Run in CI on every PR. |
| `render --project P` | no | Prints the exact create-request bodies and rules for one project, with catalog versions, definition hashes and held evaluators. |
| `affected (--base REF \| --all) [--format lines\|json]` | no | Lists enabled projects whose desired state differs from `REF` (reasons on stderr). CI deploys exactly these. |
| `plan [--project P]... [--offline] [--detailed-exitcode] [--markdown-out f] [--json-out f]` | read | Diffs desired against live state. Exit code is `1` on errors or blocked actions. With `--detailed-exitcode` it is `2` when there are changes. |
| `apply [--project P]... --yes [--prune] [--adopt] [--on-drift overwrite\|fail\|skip]` | write | Plans, then executes in a safe order, appending each change to `ledger/<project>.jsonl`. |
| `status [--project P]...` | read | Lists platform and team evaluator counts, each platform evaluator's catalog and Langfuse version, drift or paused state, and its rules. |
| `history --project P --key K [--major N] [--at TS] [--json]` | read | Shows the Langfuse version history of a platform evaluator with the catalog tag of each version, joined with the ledger (git SHA, actor). `--at` returns the version live at that time. |

Global flags: `--root` (repository root, default `.`), `--ledger-dir` (default `ledger`), `-v`.

## Repository layout

```
AGENTS.md                              # how teams (and their coding agents) set up a project file
settings.yaml                          # platform-wide settings
projects/<name>.yaml                   # one file per Langfuse project, owned by its team
projects/_template.yaml                # starting point for a new project file
catalog/
  bundles.yaml                         # named groups of evaluator families
  evaluators/<key>/family.yaml         # title, owner, lifecycle per major
  evaluators/<key>/v<major>.<minor>.yaml   # one immutable file per released version
  evaluators/<key>/*.py|*.ts           # code evaluator sources
ledger/<name>.jsonl                    # append-only record of every change per project (written by CI)
src/eval_propagator/                   # the tool
tests/                                 # fake Langfuse checked against the official OpenAPI schemas
ci/github-workflows/                   # PR plan, per-project deploy on merge, nightly drift check
ci/CODEOWNERS.example                  # platform owns the catalog, each team owns its project file
docs/
  ARCHITECTURE.md                      # design, version selection, change detection, reconciliation
  CATALOG_REFERENCE.md                 # every field of evaluator, settings and project files
  VERSIONING.md                        # version tags, update policies, side-by-side rollout, score attribution
  OPERATIONS.md                        # setup, onboarding a project, runbooks, troubleshooting
```

## Sample catalog

| Evaluator | Versions | Type | Target | Bundle | Notes |
|---|---|---|---|---|---|
| `answer-helpfulness` v1 | 1.0 | LLM judge, numeric 0–1 | root observation | baseline | `deprecated`, retires 2027-02-28 |
| `answer-helpfulness` v2 | 2.0, 2.1 | LLM judge, numeric (4-level rubric) | root observation | baseline | new scale, so a new major; 2.1 clarifies the rubric |
| `language-consistency` v1 | 1.0 | LLM judge, boolean | root observation | baseline | answers in the user's language |
| `pii-leak` v1 | 1.0 | code (Python) | root observation | baseline | e-mail, phone, card (Luhn), IBAN (checksum); no LLM cost |
| `groundedness` v1 | 1.0 | LLM judge, categorical | root observation | rag | context from `metadata.retrieved_context` by default |
| `task-completion` v1 | 1.0 | LLM judge, boolean | **trace** (messages) | agents | multi-step agents |

The three files in `projects/` show the main patterns:

- `search-assistant`: a mature RAG team on `updates: auto`, with its own context path and judge model;
- `vendor-copilot`: an agent team on `updates: manual` with every evaluator pinned (it runs helpfulness 2.0
  while 2.1 is available), two rules for one evaluator, and an exclusion;
- `customer-support-bot`: a new team on the baseline, holding helpfulness on major 1 (`version: "1"`) during its
  migration.

## Status and limits

**This is a proof of concept, not a battle-tested tool.** Read the code and run it in a sandbox before you point
it at projects that matter.

What has been tested:

- **Automated tests** (`pytest`, no network): every command and the versioning, pinning, change-detection and
  drift logic. They run against a fake Langfuse that validates every request against the official OpenAPI schemas.
- **A local run against a real Langfuse.** Self-hosted Langfuse 4.100 ran via the official docker-compose, with an
  OpenAI-compatible mock serving as the judge model. The test covered the first-run checklist in
  [docs/OPERATIONS.md](docs/OPERATIONS.md#2-first-run-checklist):
  - creating, updating and removing evaluators and rules;
  - drift detection and restore, adoption, and pins, rollbacks and held (`manual`) evaluators;
  - recovery from failed actions;
  - real scores from LLM judges, the code evaluator and trace-level rules.

  It confirmed that scores are named after the evaluator (`platform.<key>.v<major>`).

What has **not** been tested:

- Langfuse Cloud, and real judge models (prompt quality, cost, latency).
- The GitHub Actions workflows in `ci/`: they have not run on GitHub yet.
- Many projects, high traffic, long-running catalogs, and concurrent deploys.

Self-hosted deployments need two settings that are off by default:

- `LANGFUSE_CODE_EVAL_DISPATCHER` for code evaluators. The local dispatcher runs TypeScript only, so Python needs
  the `aws-lambda` or `external` dispatcher.
- `LANGFUSE_EVENTS_DISPATCH_ENABLED=true` for trace-level rules. Without it, Langfuse accepts trace rules but they
  never run.

Assumptions and limits are listed in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#9-assumptions-and-known-limits).

## License

[MIT](LICENSE).
