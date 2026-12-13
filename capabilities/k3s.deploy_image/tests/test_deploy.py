"""Unit tests for capabilities/k3s.deploy_image/deploy.py.

Run: python3 -m unittest discover -s capabilities/k3s.deploy_image/tests -v

The tests use fake docker, ssh, and curl binaries on PATH.  They never build
an image, never connect to a host, and never change a cluster.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

CAPABILITY_DIR = Path(__file__).resolve().parents[1]
DEPLOY = CAPABILITY_DIR / "deploy.py"
FAKE_SSH = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_LOG"
while [[ $# -gt 0 && "$1" == -* ]]; do
    case "$1" in
        -o) shift 2 ;;
        *) shift ;;
    esac
done
host="${1:-}"
shift || true
cmd="$*"
case "$cmd" in
    *"mktemp -d"*)
        cat >/dev/null
        printf '%s' "$cmd" > "$FAKE_REMOTE_SCRIPT"
        if [ "${FAKE_REMOTE_BUILD_FAIL:-0}" = "1" ]; then
            echo "error: remote docker build failed" >&2
            exit 1
        fi
        echo "remote build complete"
        exit 0
        ;;
    *"images import"*)
        cat >/dev/null
        echo "imported"
        exit 0
        ;;
esac
case "$cmd" in
    *"df -P /"*)
        printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n'
        printf '/dev/root 100000 50000 50000 %s%% /\n' "${FAKE_DISK_PERCENT:-50}"
        exit 0
        ;;
    *"images ls -q"*)
        cat "$FAKE_IMAGES" 2>/dev/null
        exit 0
        ;;
    *"images info"*)
        ref="${cmd##* }"
        if [ -n "${FAKE_INFO_FAIL_TAG:-}" ] && [ "$ref" = "$FAKE_INFO_FAIL_TAG" ]; then
            echo "error: cannot read image info" >&2
            exit 1
        fi
        last="${ref: -1}"
        case "$last" in
            a) day=01 ;;
            b) day=02 ;;
            c) day=03 ;;
            d) day=04 ;;
            *) day=09 ;;
        esac
        printf '{"createdAt":"2024-01-%sT00:00:00Z"}\n' "$day"
        exit 0
        ;;
    *"images rm"*)
        echo "removed"
        exit 0
        ;;
    *"rollout status"*)
        if [ "${FAKE_ROLLOUT_FAIL:-0}" = "1" ]; then
            echo "error: rollout timed out" >&2
            exit 1
        fi
        echo "deployment rolled out"
        exit 0
        ;;
    *"rollout restart"*)
        echo "restarted"
        exit 0
        ;;
    *"get deploy"*)
        if [[ "$cmd" == *"-o json"* ]]; then
            printf '{"spec":{"selector":{"matchLabels":{"app":"app"}},"template":{"spec":{"containers":[{"name":"app","image":"%s"}]}}}}' "${FAKE_PREVIOUS_IMAGE:-app:arm64}"
        elif [[ "$cmd" == *"containers[0].name"* ]]; then
            printf 'app'
        else
            printf '%s' "${FAKE_PREVIOUS_IMAGE:-app:arm64}"
        fi
        exit 0
        ;;
    *"get pods"*)
        if [[ "$cmd" == *"containerStatuses"* ]]; then
            printf 'docker-pullable://docker.io/library/app@sha256:1111111111111111111111111111111111111111111111111111111111111111\n'
        fi
        exit 0
        ;;
    *"describe pods"*)
        echo "fake pod describe"
        exit 0
        ;;
    *" logs "*)
        printf 'first log line\nlast log line\n'
        exit 0
        ;;
esac
exit 0
"""
FAKE_DOCKER = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_LOG"
if [ -n "${FAKE_DOCKER_LOG:-}" ]; then
    printf '%s\n' "$*" >> "$FAKE_DOCKER_LOG"
fi
case "$1" in
    buildx)
        exit 0
        ;;
    image)
        if [ "$2" = "inspect" ]; then
            printf '%s\n' "${FAKE_ARCH:-arm64}"
        fi
        exit 0
        ;;
    save)
        printf 'fake-tar-bytes'
        exit 0
        ;;
esac
exit 0
"""
FAKE_CURL = r"""#!/usr/bin/env bash
printf 'curl %s\n' "$*" >> "$FAKE_LOG"
printf '%s\n' "${FAKE_HTTP_STATUS:-200}"
exit "${FAKE_CURL_EXIT:-0}"
"""


def load_deploy():
    spec = importlib.util.spec_from_file_location("deploy_under_test", DEPLOY)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class DeployTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.app = self.root / "app"
        self.app.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.fake_log = self.root / "commands.log"
        self.fake_log.write_text("", encoding="utf-8")
        self.docker_log = self.root / "docker.log"
        self.docker_log.write_text("", encoding="utf-8")
        self.images_file = self.root / "images.txt"
        self.images_file.write_text("", encoding="utf-8")
        self.remote_script = self.root / "remote-script.sh"
        self.write_executable(self.bin / "ssh", FAKE_SSH)
        self.write_executable(self.bin / "docker", FAKE_DOCKER)
        self.write_executable(self.bin / "curl", FAKE_CURL)
        self.write_executable(self.bin / "kubectl", "#!/usr/bin/env bash\nexit 0\n")

        self.git("init", "-q")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")
        self.write_dockerfile("FROM alpine:3.20\nRUN true\n")
        self.git("add", ".")
        self.git("commit", "-qm", "init")

        self.env = os.environ.copy()
        self.env["PATH"] = f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}"
        self.env["FAKE_LOG"] = str(self.fake_log)
        self.env["FAKE_DOCKER_LOG"] = str(self.docker_log)
        self.env["FAKE_IMAGES"] = str(self.images_file)
        self.env["FAKE_REMOTE_SCRIPT"] = str(self.remote_script)

    def write_executable(self, path: Path, text: str) -> None:
        path.write_text(textwrap.dedent(text), encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.app), *args],
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout

    def short_sha(self) -> str:
        return self.git("rev-parse", "--short=12", "HEAD").strip()

    def write_dockerfile(self, text: str) -> None:
        (self.app / "Dockerfile").write_text(text, encoding="utf-8")

    def commands(self) -> str:
        return self.fake_log.read_text(encoding="utf-8")

    def run_cli(self, *extra: str, env: dict | None = None) -> subprocess.CompletedProcess:
        args = [
            sys.executable,
            str(DEPLOY),
            "--repo",
            str(self.app),
            "--image",
            "app:arm64",
            "--host",
            "host.example.com",
            "--namespace",
            "demo",
            "--deployment",
            "app",
            "--health-url",
            "https://example.com/readyz",
            *extra,
        ]
        merged = self.env.copy()
        if env:
            merged.update(env)
        return subprocess.run(args, capture_output=True, text=True, env=merged)

    def run_json(self, *extra: str, env: dict | None = None) -> tuple[int, dict, str]:
        result = self.run_cli("--json", *extra, env=env)
        if not result.stdout.strip():
            self.fail(f"no JSON on stdout. rc={result.returncode} stderr={result.stderr}")
        return result.returncode, json.loads(result.stdout), result.stderr


class DryRunTest(DeployTestBase):
    def test_dry_run_changes_nothing_and_prints_json(self):
        code, payload, _ = self.run_json("--dry-run")
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["image"], "app:arm64")
        self.assertEqual(payload["build_mode"], "local-buildx")
        self.assertEqual(payload["arch"], "arm64")
        self.assertEqual(payload["rollback_tag"], f"app:sha-{self.short_sha()}")
        self.assertIsNone(payload["rollout_seconds"])
        self.assertIsNone(payload["health_status"])
        self.assertEqual(payload["pruned_tags"], [])
        self.assertIn("set image", payload["rollback_cmd"])
        self.assertEqual(self.commands(), "", "dry run must not run docker, ssh, or curl")

    def test_dry_run_remote_native_also_changes_nothing(self):
        code, payload, _ = self.run_json("--dry-run", "--build-mode", "remote-native")
        self.assertEqual(code, 0)
        self.assertEqual(payload["build_mode"], "remote-native")
        self.assertEqual(self.commands(), "")
        self.assertFalse(self.remote_script.exists())


class BuildPlatformTest(DeployTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.deploy = load_deploy()

    def test_multi_stage_without_buildplatform_is_rejected(self):
        text = (
            "FROM golang:1.22 AS build\n"
            "RUN go build -o /out/app ./cmd/app\n"
            "FROM alpine:3.20\n"
            "COPY --from=build /out/app /usr/local/bin/app\n"
        )
        with self.assertRaises(self.deploy.DeployError) as caught:
            self.deploy.check_build_platform(text, "x86_64", "arm64", False)
        message = str(caught.exception)
        self.assertIn("--platform=$BUILDPLATFORM", message)
        self.assertIn("exec format error", message)
        self.assertIn("line 1", message)

    def test_multi_stage_with_buildplatform_passes(self):
        text = (
            "FROM --platform=$BUILDPLATFORM golang:1.22 AS build\n"
            "RUN go build -o /out/app ./cmd/app\n"
            "FROM alpine:3.20\n"
            "COPY --from=build /out/app /usr/local/bin/app\n"
        )
        self.assertIsNone(self.deploy.check_build_platform(text, "x86_64", "arm64", False))

    def test_allow_qemu_turns_the_error_into_a_warning(self):
        text = "FROM golang:1.22 AS build\nRUN true\nFROM alpine:3.20\nCOPY --from=build /x /x\n"
        warning = self.deploy.check_build_platform(text, "x86_64", "arm64", True)
        self.assertIsNotNone(warning)
        self.assertIn("--platform=$BUILDPLATFORM", warning)

    def test_cross_arch_cli_fails_before_any_build(self):
        self.write_dockerfile(
            "FROM golang:1.22 AS build\n"
            "RUN true\n"
            "FROM alpine:3.20\n"
            "COPY --from=build /x /x\n"
        )
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"PATH": self.env["PATH"], "FAKE_LOG": str(self.fake_log)}):
            with patch("platform.machine", return_value="x86_64"):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = self.deploy.main(
                        [
                            "--repo",
                            str(self.app),
                            "--image",
                            "app:arm64",
                            "--host",
                            "host.example.com",
                            "--namespace",
                            "demo",
                            "--deployment",
                            "app",
                            "--health-url",
                            "https://example.com/readyz",
                            "--json",
                        ]
                    )
        self.assertEqual(code, 2)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertIn("--platform=$BUILDPLATFORM", payload["error"])
        self.assertEqual(self.commands(), "", "preflight must stop before docker runs")

    def test_dry_run_fails_without_buildplatform(self):
        self.write_dockerfile(
            "FROM golang:1.22 AS build\n"
            "RUN true\n"
            "FROM alpine:3.20\n"
            "COPY --from=build /x /x\n"
        )
        out, err = io.StringIO(), io.StringIO()
        with patch("platform.machine", return_value="x86_64"):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = self.deploy.main(
                    [
                        "--repo",
                        str(self.app),
                        "--image",
                        "app:arm64",
                        "--host",
                        "host.example.com",
                        "--namespace",
                        "demo",
                        "--deployment",
                        "app",
                        "--health-url",
                        "https://example.com/readyz",
                        "--dry-run",
                        "--json",
                    ]
                )
        self.assertEqual(code, 2)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertIn("--platform=$BUILDPLATFORM", payload["error"])
        self.assertEqual(self.commands(), "", "the dry-run lint must stop before docker runs")

    def test_dry_run_with_allow_qemu_prints_the_plan(self):
        self.write_dockerfile(
            "FROM golang:1.22 AS build\n"
            "RUN true\n"
            "FROM alpine:3.20\n"
            "COPY --from=build /x /x\n"
        )
        out, err = io.StringIO(), io.StringIO()
        with patch("platform.machine", return_value="x86_64"):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = self.deploy.main(
                    [
                        "--repo",
                        str(self.app),
                        "--image",
                        "app:arm64",
                        "--host",
                        "host.example.com",
                        "--namespace",
                        "demo",
                        "--deployment",
                        "app",
                        "--health-url",
                        "https://example.com/readyz",
                        "--dry-run",
                        "--allow-qemu",
                        "--json",
                    ]
                )
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out.getvalue())["ok"])
        self.assertIn("--platform=$BUILDPLATFORM", err.getvalue())
        self.assertEqual(self.commands(), "")


class ArchValidationTest(DeployTestBase):
    def test_shell_injection_in_arch_is_rejected_before_any_command(self):
        result = self.run_cli("--arch", "arm64; touch /tmp/pwned", "--dry-run")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--arch", result.stderr)
        self.assertEqual(self.commands(), "")


class ArchVerificationTest(DeployTestBase):
    def test_wrong_image_arch_aborts_before_import_and_rollout(self):
        code, payload, _ = self.run_json(env={"FAKE_ARCH": "amd64"})
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("architecture", payload["error"].lower())
        commands = self.commands()
        self.assertIn("buildx build", commands)
        self.assertNotIn("images import", commands)
        self.assertNotIn("rollout", commands)
        self.assertNotIn("curl ", commands)


class LocalBuildxHappyPathTest(DeployTestBase):
    def test_full_pipeline_and_safe_pruning(self):
        sha = self.short_sha()
        self.images_file.write_text(
            "\n".join(
                [
                    "docker.io/library/app:sha-aaaa",
                    "docker.io/library/app:sha-bbbb",
                    "app:sha-cccc",
                    f"app:sha-{sha}",
                    "docker.io/library/other:sha-dddd",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        code, payload, _ = self.run_json("--keep-old-tags", "1")
        self.assertEqual(code, 0, msg=payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["rollback_tag"], f"app:sha-{sha}")
        self.assertEqual(payload["health_status"], 200)
        self.assertIsNotNone(payload["rollout_seconds"])
        self.assertGreaterEqual(payload["rollout_seconds"], 0)
        self.assertEqual(
            sorted(payload["pruned_tags"]),
            ["docker.io/library/app:sha-aaaa", "docker.io/library/app:sha-bbbb"],
        )
        self.assertIn("set image", payload["rollback_cmd"])

        commands = self.commands()
        self.assertIn("buildx build", commands)
        self.assertIn(f"-t app:arm64", commands)
        self.assertIn(f"-t app:sha-{sha}", commands)
        self.assertIn(f"revision={sha}", commands)
        self.assertIn("images import", commands)
        self.assertIn("rollout restart", commands)
        self.assertIn("rollout status", commands)
        self.assertIn("images rm", commands)
        self.assertNotIn("prune", commands, "must never run images prune")

    def test_old_tag_in_use_is_kept(self):
        sha = self.short_sha()
        self.images_file.write_text(
            "\n".join(
                [
                    "app:sha-aaaa",
                    "app:sha-bbbb",
                    f"app:sha-{sha}",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        # The fake get pods output mentions only a digest. Add the old tag to
        # the in-use output through a small wrapper on the fake ssh script.
        wrapper = self.bin / "ssh"
        wrapper.write_text(
            (self.bin / "ssh").read_text(encoding="utf-8").replace(
                'if [[ "$cmd" == *"containerStatuses"* ]]; then',
                'if [[ "$cmd" == *"containerStatuses"* ]]; then\n            echo "app:sha-aaaa"',
            ),
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        code, payload, _ = self.run_json("--keep-old-tags", "0")
        self.assertEqual(code, 0, msg=payload)
        self.assertEqual(payload["pruned_tags"], ["app:sha-bbbb"])

    def test_other_registry_with_same_name_is_never_pruned(self):
        sha = self.short_sha()
        foreign = "registry.example.com/team/app:sha-1"
        self.images_file.write_text(
            "\n".join([foreign, "app:sha-aaaa", "app:sha-bbbb", f"app:sha-{sha}"]) + "\n",
            encoding="utf-8",
        )
        code, payload, _ = self.run_json("--keep-old-tags", "0")
        self.assertEqual(code, 0, msg=payload)
        self.assertEqual(sorted(payload["pruned_tags"]), ["app:sha-aaaa", "app:sha-bbbb"])
        self.assertNotIn(foreign, payload["pruned_tags"])
        commands = self.commands()
        self.assertNotIn(f"images info {foreign}", commands)
        self.assertNotIn(f"images rm {foreign}", commands)

    def test_failed_timestamp_query_protects_the_tag(self):
        sha = self.short_sha()
        failed = "app:sha-aaaa"
        self.images_file.write_text(
            "\n".join([failed, "app:sha-bbbb", "app:sha-cccc", f"app:sha-{sha}"]) + "\n",
            encoding="utf-8",
        )
        code, payload, err = self.run_json(
            "--keep-old-tags", "0", env={"FAKE_INFO_FAIL_TAG": failed}
        )
        self.assertEqual(code, 0, msg=payload)
        self.assertEqual(sorted(payload["pruned_tags"]), ["app:sha-bbbb", "app:sha-cccc"])
        self.assertNotIn(failed, payload["pruned_tags"])
        self.assertIn(f"cannot read the creation time of {failed}", err)
        self.assertNotIn(f"images rm {failed}", self.commands())


class RemoteNativeHappyPathTest(DeployTestBase):
    def test_streams_archive_builds_imports_and_cleans_temp(self):
        sha = self.short_sha()
        self.images_file.write_text(
            "\n".join(["app:sha-aaaa", "app:sha-bbbb", f"app:sha-{sha}"]) + "\n",
            encoding="utf-8",
        )
        code, payload, _ = self.run_json("--build-mode", "remote-native", "--keep-old-tags", "1")
        self.assertEqual(code, 0, msg=payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["build_mode"], "remote-native")
        self.assertEqual(payload["health_status"], 200)

        script = self.remote_script.read_text(encoding="utf-8")
        self.assertIn("mktemp -d", script)
        self.assertIn("trap cleanup EXIT INT TERM", script)
        self.assertIn('rm -rf "$D"', script)
        self.assertIn("docker build", script)
        self.assertIn("docker save", script)
        self.assertIn("images import -", script)
        self.assertIn("systemctl start docker", script)
        self.assertIn("systemctl stop docker", script)
        self.assertIn("docker image inspect", script)
        self.assertIn("exit 4", script)

        commands = self.commands()
        self.assertEqual(self.docker_log.read_text(encoding="utf-8"), "", "remote-native must not run docker on this host")
        self.assertIn("rollout restart", commands)
        self.assertIn("rollout status", commands)
        self.assertIn("images rm", commands)


class FailureTest(DeployTestBase):
    def test_rollout_failure_prints_rollback_and_diagnostics(self):
        code, payload, _ = self.run_json(
            "--build-mode",
            "remote-native",
            env={"FAKE_ROLLOUT_FAIL": "1"},
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("Rollout", payload["error"])
        self.assertIn("set image", payload["rollback_cmd"])
        self.assertIn("docker.io/library/app@sha256:", payload["rollback_cmd"])
        self.assertEqual(payload["pruned_tags"], [])

        commands = self.commands()
        self.assertIn("describe pods", commands)
        self.assertIn("-l app=app", commands)
        self.assertIn("--tail=40", commands)
        self.assertNotIn("images rm", commands)

        script = self.remote_script.read_text(encoding="utf-8")
        self.assertIn("trap cleanup EXIT INT TERM", script)
        self.assertIn('rm -rf "$D"', script)

    def test_remote_build_failure_stops_before_rollout(self):
        code, payload, _ = self.run_json(
            "--build-mode", "remote-native", env={"FAKE_REMOTE_BUILD_FAIL": "1"}
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("Remote native build failed", payload["error"])
        self.assertEqual(payload["pruned_tags"], [])
        self.assertNotIn("images rm", self.commands())
        self.assertNotIn("rollout", self.commands())
        script = self.remote_script.read_text(encoding="utf-8")
        self.assertIn("trap cleanup EXIT INT TERM", script)
        self.assertIn('rm -rf "$D"', script)

    def test_health_failure_exits_nonzero(self):
        code, payload, _ = self.run_json(
            "--timeout", "1", env={"FAKE_HTTP_STATUS": "503"}
        )
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("Health check failed", payload["error"])
        self.assertNotIn("images rm", self.commands())


if __name__ == "__main__":
    unittest.main()
