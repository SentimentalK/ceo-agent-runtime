"""Resolve runtime paths for capabilities.

The runtime root is:

1. ``AGENT_RUNTIME_DIR`` when set and not empty.
2. ``<repo_root>/.runtime`` otherwise.

A linked git worktree resolves to the main checkout root. Runtime state stays
in one place that way. Set ``AGENT_RUNTIME_DIR`` to isolate a worktree.

Layout under the runtime root:

- ``browser.run_flow/profiles``: Chrome profiles. ``BROWSER_FLOW_PROFILES``
  overrides it.
- ``temp``: temporary files and run artifacts.

Only the Python standard library is needed.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

RUNTIME_DIRNAME = ".runtime"
BROWSER_FLOW_DIR = "browser.run_flow"
PROFILES_DIRNAME = "profiles"
TEMP_DIRNAME = "temp"


def default_repo_root() -> Path:
    """Return the repository root of this helper."""
    return Path(__file__).resolve().parents[2]


def _git_common_root(repo: Path) -> Path | None:
    """Return the main checkout root when git reports one. Else return None."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    raw = result.stdout.strip()
    if not raw:
        return None
    common = Path(raw).expanduser()
    if not common.is_absolute():
        common = (repo / common).resolve()
    # A normal or linked checkout has a common dir named .git. Its parent is
    # the main checkout root. Other layouts (submodule, separate git dir) do
    # not share a runtime root.
    return common.parent if common.name == ".git" else None


def main_checkout_root(repo=None) -> Path:
    """Return the main checkout root. A linked worktree returns the main root."""
    repo = Path(repo or default_repo_root()).resolve()
    return _git_common_root(repo) or repo


def runtime_root(repo=None) -> Path:
    """Return the runtime root. The environment override wins."""
    configured = os.environ.get("AGENT_RUNTIME_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return main_checkout_root(repo) / RUNTIME_DIRNAME


def runtime_path(name: str, repo=None) -> Path:
    """Return ``name`` under the runtime root. Create nothing."""
    return runtime_root(repo) / name


def browser_profiles_dir(repo=None) -> Path:
    """Return the Chrome profile base directory. The environment override wins."""
    configured = os.environ.get("BROWSER_FLOW_PROFILES", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return runtime_root(repo) / BROWSER_FLOW_DIR / PROFILES_DIRNAME


def temp_dir(repo=None) -> Path:
    """Return the temporary file directory under the runtime root."""
    return runtime_root(repo) / TEMP_DIRNAME
