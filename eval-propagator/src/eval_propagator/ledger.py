"""Append-only deployment ledger (JSON Lines).

Every change the propagator makes is written as one line. Together with Langfuse's own evaluator
version history (``GET /api/public/v2/evaluators/{id}/versions``), it answers:
"which catalog revision of evaluator X was live in project P at time T?"
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Iterable, Optional


def git_revision(root: Path) -> Optional[str]:
    env_sha = os.environ.get("GITHUB_SHA")
    if env_sha:
        return env_sha
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True,
                                       stderr=subprocess.DEVNULL).strip()
    except Exception:
        return None


def actor() -> str:
    return os.environ.get("GITHUB_ACTOR") or os.environ.get("USER") or "unknown"


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Ledger:
    def __init__(self, path: Path, git_sha: Optional[str], run_id: Optional[str] = None):
        self.path = path
        self.git_sha = git_sha
        self.run_id = run_id or os.environ.get("GITHUB_RUN_ID")
        self.entries: list[dict[str, Any]] = []

    def record(self, **fields: Any) -> dict[str, Any]:
        entry = {"ts": now_iso(), "gitSha": self.git_sha, "runId": self.run_id, "actor": actor(), **fields}
        self.entries.append(entry)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry


def read_ledger(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def hash_to_revision(entries: Iterable[dict[str, Any]], project: str) -> dict[str, dict[str, Any]]:
    """Map definition hash -> the ledger entry that first deployed it to the project."""
    out: dict[str, dict[str, Any]] = {}
    for e in entries:
        if e.get("project") == project and e.get("definitionHash") and e.get("action") in (
            "create_evaluator", "update_evaluator"
        ):
            out.setdefault(e["definitionHash"], e)
    return out


def version_to_revision(entries: Iterable[dict[str, Any]], project: str) -> dict[tuple[str, int], dict[str, Any]]:
    """Map (evaluator id, Langfuse version) -> the ledger entry that created that Langfuse version.

    Exact even when an older definition is deployed again (a rollback creates a new Langfuse version with an old hash).
    """
    out: dict[tuple[str, int], dict[str, Any]] = {}
    for e in entries:
        if e.get("project") == project and e.get("evaluatorId") and e.get("langfuseVersion") and e.get("action") in (
            "create_evaluator", "update_evaluator"
        ):
            out[(e["evaluatorId"], int(e["langfuseVersion"]))] = e
    return out
