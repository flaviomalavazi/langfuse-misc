"""Update policies (auto / manual / version pins), per-project files, change detection and immutability."""

import contextlib
import io
import json
import subprocess

import pytest
import yaml

from eval_propagator.catalog import load_catalog
from eval_propagator.desired import build_desired
from eval_propagator.errors import ConfigError
from eval_propagator.normalize import build_description, parse_marker

from .test_propagator import EV, PROJECT, edit_yaml, plan_json, release, run


def capture(repo, factory, *args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = run(repo, factory, *args)
    return rc, out.getvalue(), err.getvalue()


def git(repo, *args):
    subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args], cwd=repo, check=True,
                   capture_output=True)


@pytest.fixture
def gitrepo(repo):
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    return repo


def affected(repo, factory, base="HEAD"):
    rc, out, err = capture(repo, factory, "affected", "--base", base, "--format", "json")
    assert rc == 0, err
    return json.loads(out), err


# ----------------------------------------------------------------------------- update policies


def test_pin_defers_new_minor_until_the_tag_changes(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    sa, vc = fakes["search-assistant"], fakes["vendor-copilot"]
    assert parse_marker(sa.by_name("platform.answer-helpfulness.v2")["description"])["version"] == "2.1"
    pinned = dict(vc.by_name("platform.answer-helpfulness.v2"))
    assert parse_marker(pinned["description"])["version"] == "2.0"
    assert "clarifying question" not in json.dumps(pinned["prompt"])

    _, plans = plan_json(repo, factory)
    assert not plans["vendor-copilot"]["actions"]
    assert any("update available 2.0 -> 2.1" in w for w in plans["vendor-copilot"]["warnings"])

    edit_yaml(PROJECT(repo, "vendor-copilot"),
              lambda d: d["overrides"]["answer-helpfulness"].update(version=["1.0", "2.1"]))
    _, plans = plan_json(repo, factory)
    acts = plans["vendor-copilot"]["actions"]
    assert [(a["kind"], a["reason"]) for a in acts] == [("update_evaluator", "catalog version 2.0 -> 2.1")]
    assert run(repo, factory, "apply", "--yes") == 0
    after = vc.by_name("platform.answer-helpfulness.v2")
    assert after["id"] == pinned["id"] and after["version"] == pinned["version"] + 1
    assert "clarifying question" in json.dumps(after["prompt"])


def test_major_only_pin_takes_new_minors_but_not_new_majors(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    release(repo, "answer-helpfulness", "1.0", "1.1", lambda d: d.update(prompt=d["prompt"][:1] + [
        {"role": "user", "content": d["prompt"][1]["content"] + "\nIgnore greetings.\n"}]))
    _, plans = plan_json(repo, factory)
    support = plans["customer-support-bot"]  # version: "1"
    assert [(a["kind"], a["name"], a["version"]) for a in support["actions"]] == [
        ("update_evaluator", "platform.answer-helpfulness.v1", "1.1")]
    assert any("new major available: 2.1" in w for w in support["warnings"])
    assert not plans["vendor-copilot"]["actions"]  # exact pin "1.0"
    assert "platform.answer-helpfulness.v1" in [a["name"] for a in plans["search-assistant"]["actions"]]  # auto


def test_manual_without_pin_holds_what_is_deployed(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    vc = fakes["vendor-copilot"]
    pii_before = dict(vc.by_name("platform.pii-leak.v1"))
    # the team removes its pii-leak pin (manual policy) and stops excluding language-consistency
    edit_yaml(PROJECT(repo, "vendor-copilot"), lambda d: (d["overrides"]["pii-leak"].pop("version"),
                                                           d.update(exclude=[])))
    release(repo, "pii-leak", "1.0", "1.1", lambda d: d.update(description="Reworded."))

    rc, plans = plan_json(repo, factory, "--prune")
    p = plans["vendor-copilot"]
    assert rc == 0 and not p["actions"], p["actions"]  # nothing created, updated, disabled or deleted
    deferred = [w for w in p["warnings"] if "deferred" in w]
    assert any(w.startswith("pii-leak: deferred") for w in deferred)
    assert any(w.startswith("language-consistency: deferred") for w in deferred)
    assert any("held at catalog 1.0" in x for x in p["inSync"])

    assert run(repo, factory, "apply", "--yes", "--prune") == 0
    assert vc.by_name("platform.pii-leak.v1")["description"] == pii_before["description"]
    assert vc.rule_by_name("platform.pii-leak.v1")["enabled"]


def test_override_level_auto_inside_a_manual_project(repo, factory, fakes):
    run(repo, factory, "apply", "--yes")
    edit_yaml(PROJECT(repo, "vendor-copilot"), lambda d: (d["overrides"]["pii-leak"].pop("version"),
                                                           d["overrides"]["pii-leak"].update(updates="auto")))
    release(repo, "pii-leak", "1.0", "1.1", lambda d: d.update(description="Reworded."))
    _, plans = plan_json(repo, factory)
    assert [(a["kind"], a["version"]) for a in plans["vendor-copilot"]["actions"]] == [
        ("update_evaluator_metadata", "1.1")]


# ----------------------------------------------------------------------------- validation messages


@pytest.mark.parametrize(
    "mutate,message",
    [
        (lambda d: d["overrides"]["pii-leak"].update(version=1.0), 'quoted strings, e.g. version: "1.0"'),
        (lambda d: d["overrides"]["pii-leak"].update(version="1.7"), "'1.7' is not in the catalog (available: 1.0)"),
        (lambda d: d["overrides"]["answer-helpfulness"].update(version=["2.0", "2.1"]), "major 2 twice"),
        (lambda d: d["overrides"]["pii-leak"].update(updates="auto"), "contradicts"),
        (lambda d: d.update(name="other-name"), "must match the file name"),
        (lambda d: d.update(updates="sometimes"), "updates"),
    ],
)
def test_project_file_validation(repo, mutate, message):
    edit_yaml(PROJECT(repo, "vendor-copilot"), mutate)
    with pytest.raises(ConfigError, match=message.replace("(", r"\(").replace(")", r"\)").replace(".", r"\.")):
        load_catalog(repo)


def test_layout_validation(repo):
    (repo / "projects" / "_template.yaml").write_text("bundles: [nope]\n")  # ignored: starts with "_"
    load_catalog(repo)
    EV(repo, "groundedness", "1.0").rename(repo / "catalog" / "evaluators" / "groundedness" / "v1.yaml")
    with pytest.raises(ConfigError, match="rename it to v1.0.yaml"):
        load_catalog(repo)


def test_legacy_projects_yaml_is_rejected_with_a_pointer(repo):
    (repo / "projects.yaml").write_text("projects: []\n")
    with pytest.raises(ConfigError, match="projects/<name>.yaml"):
        load_catalog(repo)


def test_old_markers_without_version_still_parse():
    old = build_description("x", "ai-platform", "pii-leak", 1, "0123456789ab", None)
    assert parse_marker(old) == {"key": "pii-leak", "major": 1, "hash": "0123456789ab", "version": None}
    new = build_description("x", "ai-platform", "pii-leak", 1, "0123456789ab", None, "1.3")
    assert parse_marker(new)["version"] == "1.3"


# ----------------------------------------------------------------------------- change detection


def test_affected_only_lists_projects_whose_desired_state_changed(gitrepo, factory):
    names, _ = affected(gitrepo, factory)
    assert names == []

    # a new minor of a v2 evaluator: only the auto project that runs v2 is affected
    release(gitrepo, "answer-helpfulness", "2.1", "2.2", lambda d: d.update(description="Clearer."))
    names, err = affected(gitrepo, factory)
    assert names == ["search-assistant"], err

    # a change in one project file affects only that project
    git(gitrepo, "add", "-A")
    git(gitrepo, "commit", "-q", "-m", "2.2")
    edit_yaml(PROJECT(gitrepo, "customer-support-bot"), lambda d: d["overrides"]["answer-helpfulness"].update(
        sampling=0.5))
    names, err = affected(gitrepo, factory)
    assert names == ["customer-support-bot"] and "projects/customer-support-bot.yaml" in err

    # a new project file is affected; a bundle change reaches every subscriber that is not pinned
    (gitrepo / "projects" / "new-team.yaml").write_text("bundles: [rag]\n")
    edit_yaml(gitrepo / "catalog" / "bundles.yaml", lambda d: d["bundles"]["baseline"].append("groundedness"))
    names, err = affected(gitrepo, factory)
    assert set(names) == {"customer-support-bot", "vendor-copilot", "new-team"}, err
    assert "new-team: new project file" in err


def test_affected_falls_back_to_all_projects(gitrepo, factory):
    names, err = affected(gitrepo, factory, base="0" * 40)
    assert set(names) == {"search-assistant", "vendor-copilot", "customer-support-bot"}
    assert "cannot compare" in err


def test_released_versions_are_immutable(gitrepo, factory):
    assert run(gitrepo, factory, "validate", "--base", "HEAD") == 0
    release(gitrepo, "answer-helpfulness", "2.1", "2.2", lambda d: None)  # adding a version is fine
    assert run(gitrepo, factory, "validate", "--base", "HEAD") == 0

    EV(gitrepo, "answer-helpfulness", "2.0").write_text(
        EV(gitrepo, "answer-helpfulness", "2.0").read_text().replace("Do not reward length.", "Reward length."))
    rc, _, err = capture(gitrepo, factory, "validate", "--base", "HEAD")
    assert rc == 1 and "v2.0.yaml: released versions are immutable" in err

    git(gitrepo, "checkout", "--", ".")
    src = gitrepo / "catalog" / "evaluators" / "pii-leak" / "pii_leak.py"
    src.write_text(src.read_text() + "\n# tweak\n")
    rc, _, err = capture(gitrepo, factory, "validate", "--base", "HEAD")
    assert rc == 1 and "pii_leak.py: used by released version v1.0.yaml" in err


# ----------------------------------------------------------------------------- discovery


def test_catalog_json_describes_versions_and_usage(repo, factory):
    rc, out, _ = capture(repo, factory, "catalog", "--json")
    assert rc == 0
    data = json.loads(out)
    ah = next(e for e in data["evaluators"] if e["key"] == "answer-helpfulness")
    v2 = next(m for m in ah["majors"] if m["major"] == 2)
    assert v2["latest"] == "2.1" and [v["version"] for v in v2["versions"]] == ["2.0", "2.1"]
    assert v2["promptVariables"] == ["input", "output"]
    assert ah["usedBy"]["vendor-copilot"] == "1.0 (pinned), 2.0 (pinned)"
    assert ah["usedBy"]["search-assistant"] == "1.0, 2.1"


def test_diff_between_versions(repo, factory):
    rc, out, _ = capture(repo, factory, "diff", "answer-helpfulness", "2.0", "2.1")
    assert rc == 0 and "+      If the request is ambiguous" in out


def test_render_shows_versions_and_held(repo):
    edit_yaml(PROJECT(repo, "vendor-copilot"), lambda d: d["overrides"]["pii-leak"].pop("version"))
    cat = load_catalog(repo)
    d = build_desired(cat, cat.project("vendor-copilot"))
    assert d.held == ["pii-leak"]
    assert sorted((e.key, e.version) for e in d.evaluators) == [
        ("answer-helpfulness", "1.0"), ("answer-helpfulness", "2.0"), ("task-completion", "1.0")]


def test_copied_template_is_a_valid_project(repo):
    import shutil

    from .conftest import REPO

    shutil.copy(REPO / "projects" / "_template.yaml", repo / "projects" / "new-team.yaml")
    cat = load_catalog(repo)
    d = build_desired(cat, cat.project("new-team"))
    assert {e.key for e in d.evaluators} == {"answer-helpfulness", "language-consistency", "pii-leak"}


def test_rollback_is_attributed_to_the_commit_that_deployed_it(repo, factory, fakes, monkeypatch):
    def deploy(sha, tags):
        monkeypatch.setenv("GITHUB_SHA", sha)
        edit_yaml(PROJECT(repo, "vendor-copilot"), lambda d: d["overrides"]["answer-helpfulness"].update(version=tags))
        assert run(repo, factory, "apply", "--yes", "--project", "vendor-copilot") == 0

    deploy("sha-create", ["1.0", "2.0"])
    deploy("sha-upgrade", ["1.0", "2.1"])
    deploy("sha-rollback", ["1.0", "2.0"])
    rc, out, _ = capture(repo, factory, "history", "--project", "vendor-copilot", "--key", "answer-helpfulness",
                         "--major", "2", "--json")
    rows = json.loads(out)
    assert [(r["langfuseVersion"], r["catalogVersion"], r["gitSha"]) for r in rows] == [
        (1, "2.0", "sha-create"), (2, "2.1", "sha-upgrade"), (3, "2.0", "sha-rollback")]


def test_update_notice_shows_the_first_changelog_sentence(repo):
    cat = load_catalog(repo)
    d = build_desired(cat, cat.project("vendor-copilot"))
    notice = next(w for w in d.warnings if "update available 2.0 -> 2.1" in w)
    assert "is ambiguous." in notice and "Same scale and meaning" not in notice


def test_duplicate_yaml_keys_are_rejected(repo):
    path = PROJECT(repo, "customer-support-bot")
    path.write_text(path.read_text() + "overrides:\n  pii-leak: {sampling: 0.5}\n")
    with pytest.raises(ConfigError, match="duplicate key 'overrides'"):
        load_catalog(repo)
