"""Unit tests for profile path resolution in browser.run_flow.

Run: python3 -m unittest discover -s capabilities/browser.run_flow/tests -p 'test_*.py'
No Playwright install is needed. The module is imported with a stub.
"""

import importlib.util
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

CAPABILITIES_DIR = Path(__file__).resolve().parents[2]
RUN_FLOW = Path(__file__).resolve().parents[1] / "run_flow.py"
if str(CAPABILITIES_DIR) not in sys.path:
    sys.path.insert(0, str(CAPABILITIES_DIR))

from _lib import paths  # noqa: E402


def load_run_flow():
    class PlaywrightError(Exception):
        pass

    sync_api = types.ModuleType("playwright.sync_api")
    sync_api.Error = PlaywrightError
    sync_api.TimeoutError = PlaywrightError
    sync_api.Locator = object
    sync_api.Page = object
    sync_api.sync_playwright = lambda: None
    playwright = types.ModuleType("playwright")
    playwright.sync_api = sync_api
    with patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": sync_api}):
        spec = importlib.util.spec_from_file_location("run_flow_under_test", RUN_FLOW)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class RunFlowPathsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.run_flow = load_run_flow()

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.env_patch = patch.dict(os.environ, {}, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def test_default_profile_dir_is_under_runtime(self):
        self.assertEqual(self.run_flow.resolve_profiles_dir(), paths.browser_profiles_dir(self.run_flow.REPO))
        self.assertEqual(self.run_flow.resolve_profiles_dir().name, "profiles")
        self.assertEqual(self.run_flow.resolve_profiles_dir().parent.name, "browser.run_flow")
        self.assertEqual(self.run_flow.resolve_profiles_dir().parent.parent.name, ".runtime")

    def test_agent_runtime_dir_changes_profile_dir(self):
        runtime = self.root / "runtime"
        os.environ["AGENT_RUNTIME_DIR"] = str(runtime)
        self.assertEqual(
            self.run_flow.resolve_profiles_dir(),
            runtime / "browser.run_flow" / "profiles",
        )

    def test_browser_flow_profiles_overrides_agent_runtime_dir(self):
        os.environ["AGENT_RUNTIME_DIR"] = str(self.root / "runtime")
        os.environ["BROWSER_FLOW_PROFILES"] = str(self.root / "profiles")
        self.assertEqual(self.run_flow.resolve_profiles_dir(), self.root / "profiles")

    def test_explicit_profile_dir_wins(self):
        os.environ["BROWSER_FLOW_PROFILES"] = str(self.root / "profiles")
        self.assertEqual(self.run_flow.resolve_profiles_dir(str(self.root / "explicit")), self.root / "explicit")


if __name__ == "__main__":
    unittest.main()
