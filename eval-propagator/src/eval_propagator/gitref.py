"""Read the repository as it was at another git revision (for change detection and immutability checks)."""

from __future__ import annotations

import io
import subprocess
import tarfile
from pathlib import Path

from .errors import PropagatorError

# A ref of all zeros is what GitHub sends as `before` for the first push of a new branch.
NULL_SHA = "0" * 40


def _git(root: Path, *args: str) -> bytes:
    try:
        return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True).stdout
    except FileNotFoundError as e:
        raise PropagatorError("git is not installed") from e
    except subprocess.CalledProcessError as e:
        raise PropagatorError(f"git {' '.join(args)} failed: {e.stderr.decode(errors='replace').strip()}") from e


def resolve(root: Path, ref: str) -> str:
    if not ref or ref == NULL_SHA:
        raise PropagatorError(f"no usable base revision ({ref or 'empty'})")
    return _git(root, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()


def materialize(root: Path, ref: str, dest: Path) -> Path:
    """Extract the tree at `ref` into `dest` and return the path that corresponds to `root` inside it.

    Works when the propagator lives in a subfolder of a larger repository.
    """
    sha = resolve(root, ref)
    prefix = _git(root, "rev-parse", "--show-prefix").decode().strip()
    try:
        data = _git(root, "archive", "--format=tar", sha, *([prefix] if prefix else []))
    except PropagatorError as e:
        raise PropagatorError(f"{root} does not exist at {ref}: {e}") from e
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(dest, filter="data")
    return dest / prefix if prefix else dest


def changed_paths(root: Path, base: str, head: str | None = None) -> list[str]:
    """Paths (relative to `root`) that differ between `base` and `head` (default: the working tree)."""
    args = ["diff", "--name-only", "--relative", resolve(root, base)]
    if head:
        args.append(resolve(root, head))
    return [line for line in _git(root, *args).decode().splitlines() if line]
