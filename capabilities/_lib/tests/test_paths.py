"""Unit tests for capabilities/_lib/paths.py.

Run: python3 -m unittest discover -s capabilities/_lib/tests
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

CAPABILITIES_DIR = Path(__file__).resolve().parents[2]
if str(CAPABILITIES_DIR) not in sys.path:
    sys.path.insert(0, str(CAPABILITIES_DIR))

from _lib import paths  # noqa: E402


class PathsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name).resolve()
        self.path_env = os.environ.get("PATH", "")
        self.env_patch = patch.dict(os.environ, {"PATH": self.path_env}, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def git(self, cwd: Path, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(cwd), "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def test_default_runtime_root_is_dot_runtime(self):
        self.assertEqual(paths.runtime_root(self.repo), self.repo / ".runtime")

    def test_agent_runtime_dir_overrides_default(self):
        target = self.repo / "custom-runtime"
        os.environ["AGENT_RUNTIME_DIR"] = str(target)
        self.assertEqual(paths.runtime_root(self.repo), target)

    def test_empty_agent_runtime_dir_is_ignored(self):
        os.environ["AGENT_RUNTIME_DIR"] = "  "
        self.assertEqual(paths.runtime_root(self.repo), self.repo / ".runtime")

    def test_runtime_path_is_under_runtime_root(self):
        self.assertEqual(paths.runtime_path("temp", self.repo), self.repo / ".runtime" / "temp")

    def test_browser_profiles_default_to_runtime_browser_flow_profiles(self):
        self.assertEqual(
            paths.browser_profiles_dir(self.repo),
            self.repo / ".runtime" / "browser.run_flow" / "profiles",
        )

    def test_browser_profiles_follow_agent_runtime_dir(self):
        target = self.repo / "custom-runtime"
        os.environ["AGENT_RUNTIME_DIR"] = str(target)
        self.assertEqual(
            paths.browser_profiles_dir(self.repo),
            target / "browser.run_flow" / "profiles",
        )

    def test_browser_flow_profiles_overrides_agent_runtime_dir(self):
        os.environ["AGENT_RUNTIME_DIR"] = str(self.repo / "custom-runtime")
        target = self.repo / "profiles"
        os.environ["BROWSER_FLOW_PROFILES"] = str(target)
        self.assertEqual(paths.browser_profiles_dir(self.repo), target)

    def test_temp_dir_is_under_runtime_root(self):
        self.assertEqual(paths.temp_dir(self.repo), self.repo / ".runtime" / "temp")
        os.environ["AGENT_RUNTIME_DIR"] = str(self.repo / "custom-runtime")
        self.assertEqual(paths.temp_dir(self.repo), self.repo / "custom-runtime" / "temp")

    def test_linked_worktree_uses_main_checkout_runtime_root(self):
        main = self.repo / "main"
        main.mkdir()
        self.git(main, "init", "-q")
        self.git(main, "commit", "-q", "--allow-empty", "-m", "init")
        worktree = self.repo / "linked"
        self.git(main, "worktree", "add", "-q", "-b", "linked", str(worktree))

        self.assertEqual(paths.main_checkout_root(worktree), main)
        self.assertEqual(paths.runtime_root(worktree), main / ".runtime")

    def test_agent_runtime_dir_isolates_a_linked_worktree(self):
        main = self.repo / "main"
        main.mkdir()
        self.git(main, "init", "-q")
        self.git(main, "commit", "-q", "--allow-empty", "-m", "init")
        worktree = self.repo / "linked"
        self.git(main, "worktree", "add", "-q", "-b", "linked", str(worktree))
        isolated = self.repo / "isolated"
        os.environ["AGENT_RUNTIME_DIR"] = str(isolated)

        self.assertEqual(paths.runtime_root(worktree), isolated)


if __name__ == "__main__":
    unittest.main()
