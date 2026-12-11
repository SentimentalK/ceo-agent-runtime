#!/usr/bin/env python3
"""Load secrets from the environment, Infisical, and a local ``.env`` file.

Resolution order for each requested key:

1. ``os.environ``. This makes ``infisical run -- <command>`` work with no
   extra calls.
2. The Infisical CLI. Active only when ``INFISICAL_PROJECT_ID`` is set or
   ``<repo_root>/.infisical.json`` exists, and the CLI is in ``PATH``.
3. ``<repo_root>/.env``. A local fallback and cache. It never replaces a
   value from step 1 or step 2.

Secret values are never printed. Error messages contain key names only.

Only the Python standard library is needed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

DEFAULT_ENV_NAME = "prod"
DEFAULT_SECRET_PATH = "/runtime"
DEFAULT_TIMEOUT = 10.0
ENV_FILE = ".env"
INFISICAL_CONFIG = ".infisical.json"


class SecretError(RuntimeError):
    """A required secret is missing, or Infisical failed in strict mode."""


def default_repo_root() -> Path:
    """Return the repository root for this helper."""
    return Path(__file__).resolve().parents[2]


def parse_dotenv(path) -> dict[str, str]:
    """Read ``KEY=VALUE`` pairs from a dotenv file. Return a dict. Change nothing."""
    values: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or key in values:
            continue
        values[key] = value.strip().strip("'\"")
    return values


def load_dotenv(path, values: dict[str, str] | None = None) -> dict[str, str]:
    """Copy dotenv keys that are missing from ``os.environ`` into it.

    ``values`` is an optional already-parsed mapping. Return the keys that were
    added to ``os.environ``.
    """
    if values is None:
        values = parse_dotenv(path)
    added: dict[str, str] = {}
    for key, value in values.items():
        if key not in os.environ:
            os.environ[key] = value
            added[key] = value
    return added


def infisical_config_file(repo_root=None) -> Path:
    """Return the path of the project Infisical config file."""
    return Path(repo_root or default_repo_root()) / INFISICAL_CONFIG


def infisical_project_id(repo_root=None) -> str:
    """Return the project ID from the environment or the local config file.

    Return an empty string when there is no usable value.
    """
    project_id = os.environ.get("INFISICAL_PROJECT_ID", "").strip()
    if project_id:
        return project_id
    path = infisical_config_file(repo_root)
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    value = str(config.get("workspaceId") or "").strip()
    if not value or value.startswith("REPLACE_WITH"):
        return ""
    return value


def infisical_enabled(repo_root=None) -> bool:
    """Return True when a project is configured for this repository."""
    if os.environ.get("INFISICAL_PROJECT_ID", "").strip():
        return True
    return infisical_config_file(repo_root).is_file()


def infisical_available(repo_root=None) -> bool:
    """Return True when Infisical is configured and its CLI is installed."""
    return infisical_enabled(repo_root) and shutil.which("infisical") is not None


def _infisical_command(key: str, repo_root: Path, env_name: str, secret_path: str) -> list[str]:
    cmd = ["infisical", "secrets", "get", key, "--plain", "--silent"]
    project_id = infisical_project_id(repo_root)
    if project_id:
        cmd += ["--projectId", project_id]
    if env_name:
        cmd += ["--env", env_name]
    if secret_path:
        cmd += ["--path", secret_path]
    return cmd


def _infisical_get(
    key: str,
    repo_root: Path,
    env_name: str,
    secret_path: str,
    timeout: float,
) -> tuple[str | None, bool]:
    """Read one key from the CLI. Return ``(value, cli_ok)``.

    ``cli_ok`` is false when the CLI failed or did not answer. In that case the
    caller stops calling the CLI for the remaining keys.
    """
    cmd = _infisical_command(key, repo_root, env_name, secret_path)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=str(repo_root),
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, False
    if result.returncode != 0:
        return None, False
    return (result.stdout or "").strip() or None, True


def fetch_infisical_secret(
    key: str,
    repo_root=None,
    env_name: str = DEFAULT_ENV_NAME,
    secret_path: str = DEFAULT_SECRET_PATH,
    timeout: float = DEFAULT_TIMEOUT,
    strict: bool = False,
) -> str | None:
    """Read one key from Infisical. Return None when it cannot be read.

    A missing project, a missing CLI, a timeout, a signed-out CLI, and a
    missing key all fall back silently when ``strict`` is false. A strict call
    raises ``SecretError`` and names only the key.
    """
    repo_root = Path(repo_root or default_repo_root())
    if not infisical_enabled(repo_root):
        if strict:
            raise SecretError(f"Infisical is not configured; cannot read {key}")
        return None
    if shutil.which("infisical") is None:
        if strict:
            raise SecretError(f"infisical CLI is not in PATH; cannot read {key}")
        return None
    value, cli_ok = _infisical_get(key, repo_root, env_name, secret_path, timeout)
    if value:
        return value
    if strict:
        if cli_ok:
            raise SecretError(f"Infisical has no value for {key}")
        raise SecretError(f"Infisical CLI failed for {key} (is the CLI signed in?)")
    return None


def load_secrets(
    keys,
    repo_root=None,
    env_name: str | None = None,
    secret_path: str | None = None,
    dotenv_path=None,
    timeout: float = DEFAULT_TIMEOUT,
    strict: bool = False,
    required: bool = False,
    export: bool = True,
) -> dict[str, str]:
    """Resolve ``keys`` and return the values that were found.

    ``env_name`` defaults to ``INFISICAL_ENV``, then ``prod``. ``secret_path``
    defaults to ``INFISICAL_PATH``, then ``/runtime``. ``dotenv_path`` defaults
    to ``<repo_root>/.env``.

    When ``export`` is true, the resolved values are also set in
    ``os.environ``. When ``required`` is true, missing keys raise
    ``SecretError``; the message names keys only, never values.
    """
    keys = list(dict.fromkeys(key for key in keys if key))
    repo_root = Path(repo_root or default_repo_root())
    dotenv_path = Path(dotenv_path) if dotenv_path else repo_root / ENV_FILE
    if env_name is None:
        env_name = os.environ.get("INFISICAL_ENV") or DEFAULT_ENV_NAME
    if secret_path is None:
        secret_path = os.environ.get("INFISICAL_PATH") or DEFAULT_SECRET_PATH

    resolved: dict[str, str] = {}

    # 1. The environment wins. `infisical run --` already put values here.
    for key in keys:
        value = os.environ.get(key)
        if value:
            resolved[key] = value

    # 2. Infisical fills the keys that the environment does not have.
    pending = [key for key in keys if key not in resolved]
    if pending and infisical_enabled(repo_root):
        if shutil.which("infisical") is None:
            if strict:
                raise SecretError("infisical CLI is not in PATH")
        else:
            for key in pending:
                value, cli_ok = _infisical_get(key, repo_root, env_name, secret_path, timeout)
                if value:
                    resolved[key] = value
                elif strict:
                    if cli_ok:
                        raise SecretError(f"Infisical has no value for {key}")
                    raise SecretError(f"Infisical CLI failed for {key} (is the CLI signed in?)")
                elif cli_ok:
                    continue
                else:
                    # The CLI is down or signed out. Do not wait on it again.
                    break

    # 3. `.env` is a fallback and cache. It never overwrites a resolved key.
    dotenv_values = parse_dotenv(dotenv_path)
    for key in keys:
        if key in resolved:
            continue
        value = dotenv_values.get(key)
        if value:
            resolved[key] = value

    if export:
        for key, value in resolved.items():
            os.environ[key] = value

    missing = [key for key in keys if key not in resolved]
    if missing and required:
        raise SecretError("missing required secrets: " + ", ".join(missing))
    return resolved
