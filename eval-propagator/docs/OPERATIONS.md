# Operations

## 1. One-time setup

1. **Repository.** Host this folder as the platform team's own repository, for example
   `ai-platform/langfuse-evals`. Copy `ci/github-workflows/*.yml` to `.github/workflows/` at the repository root.
   Protect `main`. Copy `ci/CODEOWNERS.example` to `.github/CODEOWNERS`: the platform team owns `catalog/`,
   `settings.yaml` and the tool; each team owns its `projects/<name>.yaml`. Create the PR label
   `allow-version-edit`, the platform team's escape hatch for fixing a version file nobody runs yet.
2. **API keys.** In each target Langfuse project, open *Settings → API Keys* and create a key pair named
   `eval-propagator`. Store it as GitHub Actions secrets in one of two ways:
   - two secrets per project: `LANGFUSE_PK_<NAME>` and `LANGFUSE_SK_<NAME>`, e.g. `LANGFUSE_PK_VENDOR_COPILOT`;
   - or one secret, `LANGFUSE_PROJECT_KEYS`, holding
     `{"vendor-copilot": {"publicKey": "pk-lf-…", "secretKey": "sk-lf-…"}, …}`.

   The workflows export every `LANGFUSE_*` secret to the job, so adding a project needs no workflow change. The
   per-project deploy jobs export the same set; restrict it in the "Export Langfuse keys" step if each job should
   only see its own project's keys. If you use
   a secrets manager (AWS Secrets Manager, Vault), replace the "Export Langfuse keys" step with your fetch step.
3. **GitHub environment.** Create the environment `langfuse-production`. Add required reviewers if applies should need
   a manual approval on top of the PR review.
4. **LLM connections.** Every project that runs platform LLM judges needs one of the following:
   - an LLM connection whose `provider` matches the `modelConfig` the propagator sends (for example `litellm` for an
     OpenAI-compatible LiteLLM gateway);
   - a default evaluation model, if the judges use `modelConfig: null`.

   `plan` checks the first case and blocks evaluators whose provider is missing.

## 2. First-run checklist

Run this once in a sandbox Langfuse project before rolling out to real teams.

1. Create `projects/sandbox.yaml` with `bundles: [baseline, rag, agents]`, then run `eval-propagator plan
   --project sandbox`.
2. Run `eval-propagator apply --project sandbox --yes`. Check that the output shows **no** warning like "Langfuse
   stored the definition in a form that hashes differently". If it does, extend `normalize.py` for that field.
3. Run `plan --project sandbox --detailed-exitcode` again. It must exit `0`, with no changes.
4. In the Langfuse UI, confirm the following:
   - the evaluators show the `platform.` names and the banner;
   - the rules show the expected filters and sampling;
   - test-running the `pii-leak` code evaluator on a sample returns a score named `platform.pii-leak.v1` with
     `platform_*` metadata.
5. Send a few production-environment traces. Confirm the **score names** written by the LLM judges. The design
   expects `platform.<key>.v<major>`; see ARCHITECTURE §9.1.
6. Edit a platform evaluator's prompt in the UI. `plan` must report drift. `apply` must restore the catalog prompt.
7. Release a new minor (copy the latest version file to the next tag and change its prompt) and apply. The
   evaluator must keep its id, its Langfuse version must go up by 1, and its banner must show the new catalog
   tag. Check that `history` shows both versions with their catalog tags.
8. Pin the sandbox to the old tag with `updates: manual`. `plan` must show "update available" and no action.
   Remove the pin: the plan must show "deferred" and still no action, even with `--prune`.

## 3. Everyday workflows

### Onboard a new team / project
1. Create the project's API key pair and add the secrets (§1.2).
2. The team, or its coding agent following [AGENTS.md](../AGENTS.md), copies `projects/_template.yaml` to
   `projects/<name>.yaml`. Start with `bundles: [baseline]`, then adapt filters and mappings to its data.
3. Add the file to CODEOWNERS for that team.
4. Open a PR. The plan comment lists exactly what will be created in that project, and nothing else. Merge it:
   only that project is deployed.

### Take a new evaluator version in a pinned or manual project
1. The plan, or `eval-propagator catalog`, shows `update available 2.0 -> 2.1` with the changelog.
2. Review it with `eval-propagator diff <key> 2.0 2.1`.
3. Change `overrides.<key>.version` in `projects/<name>.yaml` and open a PR. The plan shows one
   `update evaluator ... catalog version 2.0 -> 2.1` for that project. Merge it.

### Adapt the baseline to a team's data
Add `overrides.<key>` entries in `projects/<name>.yaml`. Examples:

```yaml
overrides:
  answer-helpfulness:
    extraFilter: [{type: stringOptions, column: traceName, operator: "any of", value: [checkout-assistant]}]
    sampling: 0.25
  groundedness:
    variableMapping:
      - {variable: input,   source: input}
      - {variable: output,  source: output}
      - {variable: context, source: metadata, jsonPath: "$.documents"}
```

### Publish a new shared evaluator
1. Create `catalog/evaluators/<key>/family.yaml` and `v1.0.yaml`. For a code evaluator, add its source file next
   to them.
2. Test the prompt or code once in a sandbox project in the Langfuse UI ("Test with sample observations"). Then copy
   it into the YAML.
3. Add the key to a bundle, or to specific projects.
4. Open a PR, review the plan, and merge.

### Change an existing evaluator
See [VERSIONING.md](VERSIONING.md). Copy the latest version file to the next minor for a minor change, or add
`v<N+1>.0.yaml` for a major change; never edit a released file. Run `eval-propagator affected --base origin/main`
to see which projects the release reaches: `auto` projects take it on merge, pinned and manual projects get a
notice.

### Temporarily stop an evaluator in one project
Set `overrides.<key>.enabled: false`. The rule is disabled at the next apply.

### Remove a team from an evaluator
Add the key to the project's `exclude`, or remove the bundle. Its rules are disabled, and deleted with `--prune`.

## 4. Drift

The nightly workflow `eval-catalog-drift.yml` runs `plan --detailed-exitcode` and fails if anything would change.
Typical causes:

| Plan output | Cause | Fix |
|---|---|---|
| `update evaluator … reason: …edited outside the propagator (drift)` | Someone edited a platform evaluator in the UI or the API | Merge-triggered or manual apply restores it. If the edit was intended, port it to the catalog. |
| `update rule … sampling: 0.01 -> 0.1` | Someone changed a platform rule in the UI | Same as above |
| `create evaluator … [BLOCKED] an unmanaged evaluator named … already exists` | The marker was removed from the description, or a team used a `platform.` name | Rename the team's evaluator, or `apply --adopt` |
| `ERROR … provider 'litellm' has no LLM connection` | The project lacks the judge connection | Create the connection, or set `modelConfig` for that project |
| `WARN … is PAUSED in Langfuse (…)` | Langfuse paused the evaluator (credentials, billing, invalid model) | Fix the connection. A definition update reactivates an evaluator paused for an invalid model; others need reactivation in the UI. |

## 5. Troubleshooting

| Symptom | Check |
|---|---|
| `projects.yaml is no longer read` | Move `settings:` to `settings.yaml` and each project to `projects/<name>.yaml` |
| PR check: `released versions are immutable` | Copy the file to the next version tag instead. If no project runs that version yet, the platform team may use the `allow-version-edit` label |
| A merge deployed no project | Nothing's desired state changed: check `eval-propagator affected --base <previous commit>`. Pinned and manual projects ignore releases they have not taken |
| `missing credentials for project 'x'` | Secret names: `LANGFUSE_PK_X` / `LANGFUSE_SK_X`, or the `LANGFUSE_PROJECT_KEYS` JSON |
| `HTTP 401` | Wrong host (EU `cloud.langfuse.com` vs US `us.cloud.langfuse.com`), or a revoked key |
| `HTTP 400` on rule create/update | Usually a filter column or operator the API rejects. `validate` mirrors the documented contract; if the API changed, update `filters.py` |
| `HTTP 403` creating a trace rule (self-hosted) | The deployment runs `LANGFUSE_MIGRATION_V4_WRITE_MODE=legacy`, which has no trace rules |
| The same change shows up on every plan | Normalization mismatch: see the warning after apply, and extend `normalize.py` |
| A rule exists but no scores appear | Check the filter (environment, `isRootObservation`), sampling, the evaluator status, and *View executions* in Langfuse |

## 6. Local development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -q
```

`tests/fake_langfuse.py` simulates one Langfuse project. It validates every request body against the vendored
OpenAPI schemas in `tests/fixtures/langfuse_openapi_subset.json`. To pick up API changes, refresh the fixture from
`https://cloud.langfuse.com/generated/api/openapi.yml` with `python tests/refresh_openapi_fixture.py`.
