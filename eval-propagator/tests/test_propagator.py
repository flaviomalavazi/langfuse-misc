import contextlib
import io
import json
import re

import pytest
import yaml

from eval_propagator.catalog import load_catalog
from eval_propagator.cli import main
from eval_propagator.desired import build_desired
from eval_propagator.errors import ConfigError
from eval_propagator.ledger import read_ledger
from eval_propagator.normalize import parse_marker

from .fake_langfuse import FakeLangfuse


def run(repo, factory, *args):
    return main(["--root", str(repo), *args], api_factory=factory)


def plan_json(repo, factory, *extra):
    out = repo / "plan.json"
    rc = run(repo, factory, "plan", "--json-out", str(out), *extra)
    return rc, {p["project"]: p for p in json.loads(out.read_text())}


def edit_yaml(path, fn):
    data = yaml.safe_load(path.read_text())
    fn(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))


EV = lambda repo, key, version: repo / "catalog" / "evaluators" / key / f"v{version}.yaml"  # noqa: E731
FAMILY = lambda repo, key: repo / "catalog" / "evaluators" / key / "family.yaml"  # noqa: E731
PROJECT = lambda repo, name: repo / "projects" / f"{name}.yaml"  # noqa: E731


def release(repo, key, old, new, fn):
    """Publish a new catalog version the supported way: copy the released file, then change the copy."""
    data = yaml.safe_load(EV(repo, key, old).read_text())
    data["changelog"] = f"test release {new}"
    fn(data)
    EV(repo, key, new).write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))


# ----------------------------------------------------------------------------- basics


def test_shipped_catalog_validates(repo, factory):
    assert run(repo, factory, "validate") == 0


def test_first_apply_creates_everything_and_second_run_is_a_noop(repo, factory, fakes):
    assert run(repo, factory, "apply", "--yes") == 0
    sa = fakes["search-assistant"]
    names = sorted(e["name"] for e in sa.evaluators.values())
    assert names == [
        "platform.answer-helpfulness.v1",
        "platform.answer-helpfulness.v2",
        "platform.groundedness.v1",
        "platform.language-consistency.v1",
        "platform.pii-leak.v1",
    ]
    assert len(sa.rules) == 5
    for ev in sa.evaluators.values():
        assert parse_marker(ev["description"])["hash"]
        assert "managed by ai-platform" in ev["description"]

    before = {k: len(f.writes()) for k, f in fakes.items()}
    rc, plans = plan_json(repo, factory, "--detailed-exitcode")
    assert rc == 0, plans
    assert all(not p["actions"] for p in plans.values())
    assert run(repo, factory, "apply", "--yes") == 0
    assert {k: len(f.writes()) for k, f in fakes.items()} == before


def test_project_model_config_applies_to_every_judge(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    for ev in fakes["search-assistant"].evaluators.values():
        if ev["type"] == "llm_as_judge":
            assert ev["modelConfig"] == {"provider": "litellm", "model": "gpt-4.1-mini"}
    for ev in fakes["customer-support-bot"].evaluators.values():
        if ev["type"] == "llm_as_judge":
            assert ev["modelConfig"] is None


# ----------------------------------------------------------------------------- catalog changes


def test_new_minor_updates_auto_projects_in_place(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    sa = fakes["search-assistant"]
    before = dict(sa.by_name("platform.language-consistency.v1"))
    rule_before = sa.rule_by_name("platform.language-consistency.v1")

    release(repo, "language-consistency", "1.0", "1.1", lambda d: d.update(prompt=d["prompt"] + "\nBe strict.\n"))
    rc, plans = plan_json(repo, factory)
    acts = plans["search-assistant"]["actions"]
    assert [a["kind"] for a in acts] == ["update_evaluator"]
    assert acts[0]["reason"] == "catalog version 1.0 -> 1.1" and acts[0]["version"] == "1.1"
    assert run(repo, factory, "apply", "--yes") == 0

    after = sa.by_name("platform.language-consistency.v1")
    assert after["id"] == before["id"]
    assert after["version"] == before["version"] + 1
    assert parse_marker(after["description"])["hash"] != parse_marker(before["description"])["hash"]
    assert parse_marker(after["description"])["version"] == "1.1"
    assert "catalog version 1.1" in after["description"]
    assert sa.rule_by_name("platform.language-consistency.v1")["id"] == rule_before["id"]
    # idempotent afterwards
    _, plans = plan_json(repo, factory)
    assert not plans["search-assistant"]["actions"]


def test_description_only_release_is_metadata_only(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    sa = fakes["search-assistant"]
    v = sa.by_name("platform.groundedness.v1")["version"]
    release(repo, "groundedness", "1.0", "1.1", lambda d: d.update(description="Better wording."))
    _, plans = plan_json(repo, factory)
    acts = plans["search-assistant"]["actions"]
    assert [a["kind"] for a in acts] == ["update_evaluator_metadata"]
    assert "1.0 -> 1.1" in acts[0]["reason"] and "no new Langfuse version" in acts[0]["reason"]
    run(repo, factory, "apply", "--yes")
    ev = sa.by_name("platform.groundedness.v1")
    assert ev["version"] == v
    assert ev["description"].startswith("Better wording.")


def test_major_bump_runs_side_by_side_then_retires(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    vc = fakes["vendor-copilot"]
    assert vc.rule_by_name("platform.answer-helpfulness.v1")["enabled"]
    assert vc.rule_by_name("platform.answer-helpfulness.v2")["enabled"]

    edit_yaml(FAMILY(repo, "answer-helpfulness"), lambda d: d["majors"][1].update(lifecycle="retired"))
    _, plans = plan_json(repo, factory)
    vcp = plans["vendor-copilot"]
    assert [a["kind"] for a in vcp["actions"]] == ["disable_rule"]  # retirement wins over the "1.0" pin
    assert any("retired" in w and "ignored" in w for w in vcp["warnings"])
    run(repo, factory, "apply", "--yes")
    assert not vc.rule_by_name("platform.answer-helpfulness.v1")["enabled"]
    assert vc.by_name("platform.answer-helpfulness.v1")  # kept by default

    run(repo, factory, "apply", "--yes", "--prune")
    assert all(e["name"] != "platform.answer-helpfulness.v1" for e in vc.evaluators.values())
    assert all(r["name"] != "platform.answer-helpfulness.v1" for r in vc.rules.values())


def test_pinned_major(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    names = {e["name"] for e in fakes["customer-support-bot"].evaluators.values()}
    assert "platform.answer-helpfulness.v1" in names
    assert "platform.answer-helpfulness.v2" not in names


def test_unsubscribe_disables_rules(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    edit_yaml(PROJECT(repo, "search-assistant"), lambda d: d.update(bundles=["baseline"]))
    _, plans = plan_json(repo, factory)
    acts = plans["search-assistant"]["actions"]
    assert [(a["kind"], a["name"]) for a in acts] == [("disable_rule", "platform.groundedness.v1")]


def test_target_change_replaces_rule(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")

    def to_trace(d):
        d["defaultRule"]["target"] = "trace"
        d["defaultRule"]["filter"] = [{"type": "stringOptions", "column": "environment", "operator": "any of",
                                       "value": ["production"]}]
    release(repo, "pii-leak", "1.0", "1.1", to_trace)
    _, plans = plan_json(repo, factory)
    assert [a["kind"] for a in plans["customer-support-bot"]["actions"]] == [
        "update_evaluator_metadata", "replace_rule"]
    assert not plans["vendor-copilot"]["actions"]  # pinned to "1.0": deferred
    assert run(repo, factory, "apply", "--yes") == 0
    assert fakes["customer-support-bot"].rule_by_name("platform.pii-leak.v1")["target"] == "trace"


# ----------------------------------------------------------------------------- per-project overrides


def test_overrides_shape_rules(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    sa = fakes["search-assistant"]
    g = sa.rule_by_name("platform.groundedness.v1")
    assert g["sampling"] == 0.5
    assert {"variable": "context", "source": "metadata", "jsonPath": "$.rag.chunks"} in \
        g["evaluatorAssignments"][0]["variableMapping"]
    h = sa.rule_by_name("platform.answer-helpfulness.v2")
    assert any(f.get("column") == "traceName" for f in h["filter"])
    assert any(f.get("column") == "isRootObservation" for f in h["filter"])

    vc = fakes["vendor-copilot"]
    assert vc.rule_by_name("platform.task-completion.v1#payouts-agent")["sampling"] == 0.5
    assert vc.rule_by_name("platform.task-completion.v1#listing-agent")["sampling"] == 0.1
    assert all(e["name"] != "platform.language-consistency.v1" for e in vc.evaluators.values())


def test_removing_a_rule_suffix_disables_that_rule(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    edit_yaml(PROJECT(repo, "vendor-copilot"), lambda d: d["overrides"]["task-completion"]["rules"].pop())
    _, plans = plan_json(repo, factory)
    assert [(a["kind"], a["name"]) for a in plans["vendor-copilot"]["actions"]] == [
        ("disable_rule", "platform.task-completion.v1#payouts-agent")]


# ----------------------------------------------------------------------------- ownership & drift


def test_team_evaluators_are_never_touched(repo, factory, fakes):
    sa = fakes.setdefault("search-assistant", FakeLangfuse())
    team = sa.create_evaluator({"name": "team.search-relevance", "type": "llm_as_judge", "prompt": "{{input}}",
                                "variableMapping": [{"variable": "input", "source": "input"}],
                                "outputDefinition": {"dataType": "BOOLEAN"}})
    sa.create_rule({"name": "team rule", "enabled": True, "evaluatorAssignments": [{"evaluatorId": team["id"]}]})
    run(repo, factory, "apply", "--yes", "--prune")
    assert sa.evaluators[team["id"]]["name"] == "team.search-relevance"
    assert sa.rule_by_name("team rule")["enabled"]


def test_name_collision_is_blocked_unless_adopted(repo, factory, fakes):
    sa = fakes.setdefault("search-assistant", FakeLangfuse())
    sa.create_evaluator({"name": "platform.pii-leak.v1", "type": "code", "sourceCode": "x",
                         "sourceCodeLanguage": "PYTHON"})
    rc, plans = plan_json(repo, factory)
    assert rc == 1
    blocked = [a for a in plans["search-assistant"]["actions"] if a["blocked"]]
    assert blocked and "--adopt" in blocked[0]["blocked"]
    assert run(repo, factory, "apply", "--yes", "--adopt") == 0
    ev = sa.by_name("platform.pii-leak.v1")
    assert parse_marker(ev["description"])["key"] == "pii-leak"
    assert "__PROPAGATOR" not in ev["sourceCode"]


def test_ui_drift_is_detected_and_policy_applied(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    sa = fakes["search-assistant"]
    ev = sa.by_name("platform.language-consistency.v1")
    ev["prompt"] = [{"role": "user", "content": "someone edited this in the UI {{input}} {{output}}"}]

    rc, plans = plan_json(repo, factory, "--on-drift", "fail")
    assert rc == 1
    assert "drift" in plans["search-assistant"]["actions"][0]["blocked"]

    _, plans = plan_json(repo, factory, "--on-drift", "skip")
    assert not plans["search-assistant"]["actions"]
    assert any("drift" in w for w in plans["search-assistant"]["warnings"])

    assert run(repo, factory, "apply", "--yes") == 0  # default: overwrite
    assert "someone edited" not in json.dumps(sa.by_name("platform.language-consistency.v1")["prompt"])


def test_rule_edited_in_ui_is_reverted(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    sa = fakes["search-assistant"]
    sa.rule_by_name("platform.pii-leak.v1")["sampling"] = 0.01
    _, plans = plan_json(repo, factory)
    a = plans["search-assistant"]["actions"]
    assert [x["kind"] for x in a] == ["update_rule"]
    assert "sampling: 0.01 -> 1.0" in a[0]["changes"]


# ----------------------------------------------------------------------------- preflight & failures


def test_missing_llm_connection_blocks_only_that_project(repo, factory, fakes):
    fakes["search-assistant"] = FakeLangfuse(providers=("openai",))  # no 'litellm' connection
    rc = run(repo, factory, "apply", "--yes")
    assert rc == 1
    sa = fakes["search-assistant"]
    assert {e["name"] for e in sa.evaluators.values()} == {"platform.pii-leak.v1"}  # code evaluator still deployed
    assert len(fakes["vendor-copilot"].evaluators) == 4


def test_api_failure_skips_dependent_rules_and_continues(repo, factory, fakes):
    vc = fakes.setdefault("vendor-copilot", FakeLangfuse())
    vc.fail_on.add(("POST", "platform.task-completion.v1"))
    rc = run(repo, factory, "apply", "--yes")
    assert rc == 1
    assert not any(r["name"].startswith("platform.task-completion") for r in vc.rules.values())
    assert vc.by_name("platform.pii-leak.v1")
    # next run recovers
    vc.fail_on.clear()
    assert run(repo, factory, "apply", "--yes") == 0
    assert vc.rule_by_name("platform.task-completion.v1#listing-agent")


# ----------------------------------------------------------------------------- code evaluator & versioning


def test_code_evaluator_placeholders_are_rendered(repo):
    cat = load_catalog(repo)
    d = build_desired(cat, cat.project("customer-support-bot"))
    pii = next(e for e in d.evaluators if e.key == "pii-leak")
    src = pii.body["sourceCode"]
    assert "__PROPAGATOR" not in src
    assert 'SCORE_NAME = "platform.pii-leak.v1"' in src
    assert re.search(r'"platform_source_hash": "[0-9a-f]{12}"', src)
    ns: dict = {}
    exec(compile(src, "pii_leak.py", "exec"), ns)
    assert ns["find_pii"]("card 4111 1111 1111 1111, email a@b.com") == {"card": 1, "email": 1}
    assert ns["find_pii"]("refund to GB82 WEST 1234 5698 7654 32") == {"iban": 1}
    assert ns["find_pii"]("call +44 20 7946 0958 or (415) 555-0132") == {"phone": 2}
    assert ns["find_pii"]("order 4111 1111 1111 1112 shipped on 2026-12-17") == {}  # fails the Luhn check


def test_ledger_and_history(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    release(repo, "language-consistency", "1.0", "1.1", lambda d: d.update(prompt=d["prompt"] + "\nv2 of prompt\n"))
    run(repo, factory, "apply", "--yes")
    assert {p.name for p in (repo / "ledger").iterdir()} == {
        "search-assistant.jsonl", "vendor-copilot.jsonl", "customer-support-bot.jsonl"}
    entries = read_ledger(repo / "ledger" / "search-assistant.jsonl")
    ups = [e for e in entries if e["action"] == "update_evaluator" and e["project"] == "search-assistant"]
    assert ups and ups[0]["langfuseVersion"] == 2 and ups[0]["definitionHash"] and ups[0]["version"] == "1.1"

    sa = fakes["search-assistant"]
    versions = sa.list_evaluator_versions(sa.by_name("platform.language-consistency.v1")["id"])
    v1_time = versions[-1]["createdAt"]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert run(repo, factory, "history", "--project", "search-assistant", "--key", "language-consistency",
                   "--at", v1_time, "--json") == 0
    rows = json.loads(buf.getvalue().split("\n", 1)[1])
    assert len(rows) == 1 and rows[0]["langfuseVersion"] == 1 and rows[0]["catalogVersion"] == "1.0"
    created = next(e for e in entries if e["action"] == "create_evaluator" and e["project"] == "search-assistant"
                   and e["name"] == "platform.language-consistency.v1")
    assert rows[0]["definitionHash"] == created["definitionHash"]  # ledger links the Langfuse version to git


# ----------------------------------------------------------------------------- validation


@pytest.mark.parametrize(
    "mutate,message",
    [
        (lambda d: d["variableMapping"].pop(), "no variableMapping"),
        (lambda d: d["defaultRule"]["filter"].append(
            {"type": "number", "column": "toolCalls", "operator": ">", "value": 1}), "not supported on trace"),
        (lambda d: d.update(outputDefinition={"dataType": "CATEGORICAL", "categories": ["a"]}), "two unique"),
        (lambda d: d["variableMapping"][0].update(source="input"), "only map from 'threads'"),
        (lambda d: d["variableMapping"][0].update(jsonPath="$[-1].messages"), "negative indices"),
    ],
)
def test_invalid_catalog_fails_validation(repo, factory, mutate, message):
    edit_yaml(EV(repo, "task-completion", "1.0"), mutate)
    with pytest.raises(ConfigError, match=message):
        cat = load_catalog(repo)
        for p in cat.projects:
            build_desired(cat, p)


def test_project_override_mapping_is_validated(repo):
    edit_yaml(PROJECT(repo, "search-assistant"), lambda d: d["overrides"]["groundedness"].update(
        variableMapping=[{"variable": "input", "source": "input"}]))
    cat = load_catalog(repo)
    with pytest.raises(ConfigError, match="not mapped"):
        build_desired(cat, cat.project("search-assistant"))


def test_unknown_references_fail(repo):
    edit_yaml(PROJECT(repo, "search-assistant"), lambda d: d.update(bundles=["baseline", "nope"]))
    with pytest.raises(ConfigError, match="unknown bundle 'nope'"):
        load_catalog(repo)


def test_credential_resolution(repo, monkeypatch):
    from eval_propagator.cli import resolve_credentials
    from eval_propagator.errors import PropagatorError

    cat = load_catalog(repo)
    p = cat.project("vendor-copilot")
    with pytest.raises(PropagatorError, match="LANGFUSE_PK_VENDOR_COPILOT"):
        resolve_credentials(p)
    monkeypatch.setenv("LANGFUSE_PROJECT_KEYS", json.dumps({"vendor-copilot": {"publicKey": "pk", "secretKey": "sk"}}))
    assert resolve_credentials(p) == ("pk", "sk")
    monkeypatch.setenv("LANGFUSE_PK_VENDOR_COPILOT", "pk2")
    monkeypatch.setenv("LANGFUSE_SK_VENDOR_COPILOT", "sk2")
    assert resolve_credentials(p) == ("pk2", "sk2")
