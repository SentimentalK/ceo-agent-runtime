"""Unit tests for capabilities/_lib/secrets.py.

Run: python3 -m unittest discover -s capabilities/_lib/tests
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

CAPABILITIES_DIR = Path(__file__).resolve().parents[2]
if str(CAPABILITIES_DIR) not in sys.path:
    sys.path.insert(0, str(CAPABILITIES_DIR))

from _lib.secrets import (  # noqa: E402
    SecretError,
    infisical_available,
    load_dotenv,
    load_secrets,
    parse_dotenv,
)

ENV_SENTINEL = "value-from-environment"
INFISICAL_SENTINEL = "value-from-infisical"
DOTENV_SENTINEL = "value-from-dotenv"


def write_file(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


class SecretsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name)
        self.env_patch = patch.dict(os.environ, {}, clear=True)
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.temp.cleanup()

    def configure_infisical(self, project_id: str = "test-project") -> None:
        write_file(
            self.repo / ".infisical.json",
            json.dumps({"workspaceId": project_id, "defaultEnvironment": "prod"}),
        )

    def run_mock(self, stdout: str = "", returncode: int = 0) -> MagicMock:
        return MagicMock(returncode=returncode, stdout=stdout, stderr="")

    def test_environment_takes_precedence_over_infisical_and_dotenv(self):
        self.configure_infisical()
        write_file(self.repo / ".env", f"TEST_KEY={DOTENV_SENTINEL}\n")
        os.environ["TEST_KEY"] = ENV_SENTINEL

        with patch("_lib.secrets.shutil.which", return_value="/usr/bin/infisical"), \
             patch("_lib.secrets.subprocess.run") as run:
            values = load_secrets(["TEST_KEY"], repo_root=self.repo)

        self.assertEqual({"TEST_KEY": ENV_SENTINEL}, values)
        run.assert_not_called()
        self.assertEqual(ENV_SENTINEL, os.environ["TEST_KEY"])

    def test_infisical_fills_missing_keys_and_exports_them(self):
        self.configure_infisical()
        write_file(self.repo / ".env", f"TEST_KEY={DOTENV_SENTINEL}\n")

        with patch("_lib.secrets.shutil.which", return_value="/usr/bin/infisical"), \
             patch("_lib.secrets.subprocess.run", return_value=self.run_mock(INFISICAL_SENTINEL + "\n")) as run:
            values = load_secrets(["TEST_KEY"], repo_root=self.repo)

        self.assertEqual({"TEST_KEY": INFISICAL_SENTINEL}, values)
        self.assertEqual(INFISICAL_SENTINEL, os.environ["TEST_KEY"])

        cmd = run.call_args.args[0]
        self.assertEqual("infisical", cmd[0])
        self.assertEqual(["secrets", "get", "TEST_KEY"], cmd[1:4])
        self.assertIn("--plain", cmd)
        self.assertIn("--silent", cmd)
        self.assertIn("--projectId", cmd)
        self.assertEqual("test-project", cmd[cmd.index("--projectId") + 1])
        self.assertEqual("prod", cmd[cmd.index("--env") + 1])
        self.assertEqual("/runtime", cmd[cmd.index("--path") + 1])

    def test_infisical_env_and_path_overrides(self):
        self.configure_infisical()
        with patch("_lib.secrets.shutil.which", return_value="/usr/bin/infisical"), \
             patch("_lib.secrets.subprocess.run", return_value=self.run_mock(INFISICAL_SENTINEL)) as run:
            load_secrets(
                ["TEST_KEY"],
                repo_root=self.repo,
                env_name="staging",
                secret_path="/automation/cibc",
            )

        cmd = run.call_args.args[0]
        self.assertEqual("staging", cmd[cmd.index("--env") + 1])
        self.assertEqual("/automation/cibc", cmd[cmd.index("--path") + 1])

    def test_infisical_project_id_env_var_enables_fetch_without_config_file(self):
        os.environ["INFISICAL_PROJECT_ID"] = "env-project"
        with patch("_lib.secrets.shutil.which", return_value="/usr/bin/infisical"), \
             patch("_lib.secrets.subprocess.run", return_value=self.run_mock(INFISICAL_SENTINEL)) as run:
            values = load_secrets(["TEST_KEY"], repo_root=self.repo)

        self.assertEqual(INFISICAL_SENTINEL, values["TEST_KEY"])
        cmd = run.call_args.args[0]
        self.assertEqual("env-project", cmd[cmd.index("--projectId") + 1])

    def test_missing_cli_falls_back_to_dotenv(self):
        self.configure_infisical()
        write_file(self.repo / ".env", f"TEST_KEY={DOTENV_SENTINEL}\n")

        with patch("_lib.secrets.shutil.which", return_value=None), \
             patch("_lib.secrets.subprocess.run") as run:
            values = load_secrets(["TEST_KEY"], repo_root=self.repo)

        self.assertEqual({"TEST_KEY": DOTENV_SENTINEL}, values)
        run.assert_not_called()

    def test_signed_out_cli_falls_back_to_dotenv(self):
        self.configure_infisical()
        write_file(self.repo / ".env", f"TEST_KEY={DOTENV_SENTINEL}\n")

        with patch("_lib.secrets.shutil.which", return_value="/usr/bin/infisical"), \
             patch("_lib.secrets.subprocess.run", return_value=self.run_mock("", returncode=1)):
            values = load_secrets(["TEST_KEY"], repo_root=self.repo)

        self.assertEqual({"TEST_KEY": DOTENV_SENTINEL}, values)
        self.assertEqual(DOTENV_SENTINEL, os.environ["TEST_KEY"])

    def test_signed_out_cli_raises_in_strict_mode_without_leaking_values(self):
        self.configure_infisical()
        write_file(self.repo / ".env", f"TEST_KEY={DOTENV_SENTINEL}\n")

        with patch("_lib.secrets.shutil.which", return_value="/usr/bin/infisical"), \
             patch("_lib.secrets.subprocess.run", return_value=self.run_mock("", returncode=1)):
            with self.assertRaises(SecretError) as caught:
                load_secrets(["TEST_KEY"], repo_root=self.repo, strict=True)

        message = str(caught.exception)
        self.assertIn("TEST_KEY", message)
        self.assertNotIn(DOTENV_SENTINEL, message)
        self.assertNotIn("TEST_KEY=", message)

    def test_empty_infisical_value_raises_in_strict_mode(self):
        self.configure_infisical()
        write_file(self.repo / ".env", f"TEST_KEY={DOTENV_SENTINEL}\n")

        with patch("_lib.secrets.shutil.which", return_value="/usr/bin/infisical"), \
             patch("_lib.secrets.subprocess.run", return_value=self.run_mock("", returncode=0)):
            with self.assertRaises(SecretError) as caught:
                load_secrets(["TEST_KEY"], repo_root=self.repo, strict=True)

        self.assertIn("TEST_KEY", str(caught.exception))
        self.assertNotIn(DOTENV_SENTINEL, str(caught.exception))

    def test_cli_stops_after_a_failure_to_keep_the_timeout_short(self):
        self.configure_infisical()
        write_file(self.repo / ".env", "KEY_A=a-local\nKEY_B=b-local\n")

        with patch("_lib.secrets.shutil.which", return_value="/usr/bin/infisical"), \
             patch("_lib.secrets.subprocess.run", return_value=self.run_mock("", returncode=1)) as run:
            values = load_secrets(["KEY_A", "KEY_B"], repo_root=self.repo)

        self.assertEqual({"KEY_A": "a-local", "KEY_B": "b-local"}, values)
        self.assertEqual(1, run.call_count)

    def test_missing_key_does_not_stop_other_keys(self):
        self.configure_infisical()
        write_file(self.repo / ".env", "KEY_A=a-local\n")

        with patch("_lib.secrets.shutil.which", return_value="/usr/bin/infisical"), \
             patch(
                 "_lib.secrets.subprocess.run",
                 side_effect=[self.run_mock("", returncode=0), self.run_mock(INFISICAL_SENTINEL)],
             ) as run:
            values = load_secrets(["KEY_A", "KEY_B"], repo_root=self.repo)

        self.assertEqual({"KEY_A": "a-local", "KEY_B": INFISICAL_SENTINEL}, values)
        self.assertEqual(2, run.call_count)

    def test_missing_required_keys_are_reported_by_name_only(self):
        with self.assertRaises(SecretError) as caught:
            load_secrets(["ABSENT_KEY"], repo_root=self.repo, required=True)

        message = str(caught.exception)
        self.assertIn("ABSENT_KEY", message)
        self.assertNotIn(ENV_SENTINEL, message)
        self.assertNotIn(INFISICAL_SENTINEL, message)

    def test_missing_keys_without_required_return_empty_mapping(self):
        values = load_secrets(["ABSENT_KEY"], repo_root=self.repo)
        self.assertEqual({}, values)
        self.assertNotIn("ABSENT_KEY", os.environ)

    def test_load_dotenv_does_not_overwrite_the_environment(self):
        write_file(
            self.repo / ".env",
            "# comment\n"
            "KEEP=from-dotenv\n"
            "QUOTED='single'\n"
            "PLAIN=value\n"
            "BROKEN LINE\n",
        )
        os.environ["KEEP"] = ENV_SENTINEL

        added = load_dotenv(self.repo / ".env")

        self.assertEqual({"QUOTED": "single", "PLAIN": "value"}, added)
        self.assertEqual(ENV_SENTINEL, os.environ["KEEP"])
        self.assertEqual("single", os.environ["QUOTED"])

    def test_parse_dotenv_changes_nothing(self):
        write_file(self.repo / ".env", "ONLY_KEY=only-value\n")
        values = parse_dotenv(self.repo / ".env")
        self.assertEqual({"ONLY_KEY": "only-value"}, values)
        self.assertEqual({}, dict(os.environ))

    def test_stdlib_secrets_module_stays_importable(self):
        import secrets as stdlib_secrets

        self.assertTrue(hasattr(stdlib_secrets, "token_hex"))

    def test_infisical_available(self):
        self.assertFalse(infisical_available(self.repo))
        self.configure_infisical()
        with patch("_lib.secrets.shutil.which", return_value="/usr/bin/infisical"):
            self.assertTrue(infisical_available(self.repo))
        with patch("_lib.secrets.shutil.which", return_value=None):
            self.assertFalse(infisical_available(self.repo))


if __name__ == "__main__":
    unittest.main()
