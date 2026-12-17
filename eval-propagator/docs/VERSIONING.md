# Versioning and score attribution

Online evaluators always run their latest version. When a platform team edits a shared judge, the scores it
produces can shift, and a team may read that shift as a change in its own application. This document explains how
the propagator keeps score series interpretable.

## 1. Version tags

Every released evaluator version is an immutable file, `catalog/evaluators/<key>/v<major>.<minor>.yaml`. Its
tag is `<major>.<minor>`, e.g. `2.1`. Released files are never edited (CI enforces it with
`validate --base`), so any project can stay on any released tag for as long as it needs.

| Change | Examples | How to ship it | What happens in Langfuse |
|---|---|---|---|
| **Minor**: same meaning and scale | typo, clearer wording, an extra example, a model upgrade you have checked does not move the distribution | Copy the latest file to the next minor (`v2.1.yaml` → `v2.2.yaml`), change the copy, write a `changelog` | In projects that take it: same evaluator id, name and score series. Langfuse records a **new evaluator version** (or only a metadata update when the definition is unchanged). The marker and banner show the catalog tag. |
| **Major**: the meaning or scale of the score changes | new rubric, different categories, numeric → categorical, different inputs, judge ↔ code | Add `v<N+1>.0.yaml`, add the major to `family.yaml`, mark `v<N>` `deprecated` with a `retireAfter` date | A **new evaluator and a new score series** (`platform.<key>.v<N+1>`). It runs side by side with `v<N>` until `v<N>` is retired. |

Rule of thumb: if a dashboard or alert threshold built on the old score would need a different meaning after the
change, the change is a major.

## 2. When a project takes a new version

Each team decides in its own `projects/<name>.yaml`. The full rules are in
[CATALOG_REFERENCE.md §3.3](CATALOG_REFERENCE.md#33-update-policy-and-version-tags).

| Project configuration | A new minor (2.2) | A new major (3.0) |
|---|---|---|
| `updates: auto`, no tag (default) | deployed on merge | deployed on merge, side by side |
| `version: "2"` | deployed on merge | plan notice "new major available" |
| `version: "2.1"` | plan notice "update available 2.1 -> 2.2" | plan notice |
| `updates: manual`, no tag | held as deployed, plan notice "deferred" | held, plan notice |

To accept a deferred version, a team changes the tag in its file (`"2.1"` → `"2.2"`) and opens a PR. Before that,
`eval-propagator diff <key> 2.1 2.2` shows what changed. The PR's plan comment lists exactly the evaluator update
for that project, and the merge deploys only that project. Different projects can therefore run different minors
of the same major at the same time. They share the score name and meaning, and `history` tells them apart.

Retirement is the exception: when the platform team retires a major, it stops in every project, pins included.

## 3. Major rollout, step by step

1. **Pull request.** Add `catalog/evaluators/<key>/v2.0.yaml`. In `family.yaml`, add `2: {lifecycle: active}`
   and set major 1 to `deprecated` with a `retireAfter` date. The PR comment lists
   `+ create evaluator platform.<key>.v2` and `+ create rule ...` for every `auto` project. Pinned and manual
   projects get a "new major available" notice instead.
2. **Merge.** v2 runs next to v1 in every `auto` project. Scores from the two series accumulate on the same traces.
3. **Compare.** Teams compare `platform.<key>.v1` with `platform.<key>.v2` on the same traces. Use Score Analytics,
   or a dashboard broken down by score name. Teams move their alerts and dashboards to v2 at their own pace.
4. **Hold back or opt in.** A team that is not ready pins `version: "1"`: only v1 keeps running, minors
   included. A manual team that wants both series lists both tags: `version: ["1.0", "2.0"]`.
5. **Retire.** Set major 1 to `lifecycle: retired` in `family.yaml`. Its rules are disabled everywhere, pins
   included, with a warning. Its evaluator and all historical scores stay.
6. **Clean up** (optional). Run `apply --prune`, or the workflow with `prune: true`, to delete retired evaluators and
   rules. Langfuse keeps the scores they produced. Version files of retired majors can be deleted once no project
   pins them; `validate` reports any pin that would break.

To run v2 on less traffic during the overlap, give its `defaultRule` a lower sampling rate, then raise it in a
later minor once v1 is retired.

## 4. Which version produced this score?

Langfuse does not stamp the evaluator version on LLM-as-a-judge scores. The propagator answers the question in three
layers.

### 4.1 Major version: in the name

Every managed evaluator is `platform.<key>.v<major>`, so the major is visible in the evaluator list. The design
assumes LLM-judge scores are written under the evaluator name; confirm this in the first-run checklist. Scores from
different majors never mix in one series.

### 4.2 Minor version: Langfuse version timestamps and the ledger

Each definition change creates a Langfuse evaluator version with a `createdAt` timestamp. `history` maps each
Langfuse version to the catalog tag it came from (by definition hash), and to the git commit that deployed it
(through the ledger):

```bash
$ eval-propagator history --project search-assistant --key answer-helpfulness --major 2
  platform.answer-helpfulness.v2     v1    catalog 2.0   2026-12-18T13:02:11Z  hash 4aaf6a1bc2c0  git 7c1e9a02d4  by alice
  platform.answer-helpfulness.v2     v2    catalog 2.1   2027-01-09T16:40:57Z  hash 91d03bb2e7f4  git e02b44c1aa  by bob

$ eval-propagator history --project search-assistant --key answer-helpfulness --major 2 --at 2027-01-05T10:00:00Z
Live at 2027-01-05T10:00:00+00:00:
  platform.answer-helpfulness.v2     v1    catalog 2.0   2026-12-18T13:02:11Z  hash 4aaf6a1bc2c0  git 7c1e9a02d4  by alice
```

For a given score, take its timestamp. The version that produced it is the latest version with `createdAt` at or
before that timestamp. `--json` gives you the same in machine-readable form, for joining with a score export.

**Caveat.** Evaluations that were queued just before a deploy can execute just after it. Treat a few minutes around
each deploy as ambiguous. The `ts` field in the ledger gives you the exact deploy times.

### 4.3 Code evaluators: on every score

Code evaluators can write score metadata. The shipped `pii-leak` evaluator stamps every score with `platform_evaluator`,
`platform_major` and `platform_source_hash`, using the placeholders described in
[CATALOG_REFERENCE.md §1.5](CATALOG_REFERENCE.md#15-code-evaluator-placeholders). That attribution is exact per score,
with no timestamp join.

## 5. The deployment ledger

`ledger/<project>.jsonl` holds one JSON object per change made to that project. Each deploy job writes its new
entries, and a final CI job appends them to the project's file on `main` with `[skip ci]`. One file per project
means parallel deploys never conflict.

```json
{"ts": "2026-12-18T13:02:11Z", "gitSha": "7c1e9a02d4...", "runId": "1234567890", "actor": "alice",
 "project": "search-assistant", "action": "create_evaluator", "name": "platform.answer-helpfulness.v2",
 "key": "answer-helpfulness", "major": 2, "version": "2.0", "reason": "not deployed yet", "changes": [],
 "evaluatorId": "cm...", "langfuseVersion": 1, "langfuseVersionId": "cm...", "definitionHash": "4aaf6a1bc2c0"}
```

Rule actions record `ruleId`. Replacements also record `replacedRuleId`. Langfuse's own version history is the
authority on *what* changed and *when*. The ledger adds *why* (git SHA, PR author, run id).
