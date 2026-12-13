#!/usr/bin/env python3
"""Deploy a local image to a k3s node. Do not change the manifest repository.

The Deployment keeps a mutable image tag, for example ``app:arm64``, with
``imagePullPolicy: IfNotPresent``.  This tool builds that tag and an immutable
``app:sha-<shortsha>`` rollback tag.  It imports both tags into the k3s
containerd store, restarts the Deployment, waits for the rollout, checks a
health URL, and removes old rollback tags.  The Deployments of the manifest
repository keep their static tag, so an application deploy adds no git noise.

Only the Python standard library is needed.  The tool uses ``git``, ``docker``,
``ssh``, and ``curl``.  On the target host it uses ``sudo k3s`` and
``sudo systemctl``.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import posixpath
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

BUILD_MODES = ("local-buildx", "remote-native")
ARCH_PATTERN = re.compile(r"^[a-z0-9_-]+$")
DEFAULT_ARCH = "arm64"
DEFAULT_BUILD_MODE = "local-buildx"
DEFAULT_EXPECT_STATUS = "200"
DEFAULT_KEEP_OLD_TAGS = 2
DEFAULT_TIMEOUT = 180
HEALTH_POLL_SECONDS = 2.0
CURL_MAX_SECONDS = 10
DISK_WARN_PERCENT = 80
REVISION_LABEL = "org.opencontainers.image.revision"
SSH_OPTIONS = ("-o", "BatchMode=yes")


class DeployError(RuntimeError):
    """The deploy cannot continue. The message is for the user."""

    exit_code = 1


class LintError(DeployError):
    """The Dockerfile cannot build for the target architecture."""

    exit_code = 2


def log(message: str) -> None:
    """Write one status line to stderr. Keep stdout for JSON and results."""
    print(message, file=sys.stderr, flush=True)


def normalize_arch(value: str) -> str:
    """Return amd64 or arm64 for the common names. Keep other values."""
    aliases = {
        "x86_64": "amd64",
        "x86-64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64v8": "arm64",
        "arm64": "arm64",
        "armv7l": "arm/v7",
        "armv6l": "arm/v6",
    }
    text = value.strip().lower()
    return aliases.get(text, text)


def normalize_repository(name: str) -> str:
    """Return the fully qualified repository name of an image without its tag."""
    text = name.strip()
    first, separator, _ = text.partition("/")
    if not separator:
        return f"docker.io/library/{text}"
    if first != "localhost" and "." not in first and ":" not in first:
        return f"docker.io/{text}"
    return text


def rollback_repositories(image_name: str) -> tuple[str, ...]:
    """Return the repositories that can hold the rollback tags of an image."""
    normalized = normalize_repository(image_name)
    names = {normalized}
    if normalized.startswith("docker.io/library/"):
        names.add(normalized[len("docker.io/library/") :])
    elif normalized.startswith("docker.io/"):
        names.add(normalized[len("docker.io/") :])
    return tuple(sorted(names))


def split_image(image: str) -> tuple[str, str]:
    """Split ``name:tag`` at the last colon. Refuse a digest reference."""
    if "@" in image:
        raise DeployError("Give an image name with a tag, not a digest: <name>:<tag>.")
    slash = image.rfind("/")
    colon = image.rfind(":")
    if colon <= slash or colon == len(image) - 1:
        raise DeployError(f"Image '{image}' has no tag. Use a tag like {image}:{DEFAULT_ARCH}.")
    return image[:colon], image[colon + 1 :]


def parse_statuses(text: str) -> tuple[int, ...]:
    """Parse ``200`` or ``200,503`` into a tuple of codes."""
    codes = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit():
            raise DeployError(f"Bad --expect-status value '{part}'. Use numbers like 200,503.")
        codes.append(int(part))
    if not codes:
        raise DeployError("--expect-status must contain at least one HTTP status code.")
    return tuple(codes)


def remote_relative(path: str, flag: str) -> str:
    """Return a relative path that stays below the remote checkout."""
    raw = path.replace("\\", "/")
    if raw.startswith("/"):
        raise DeployError(f"{flag} must be relative to --repo, not an absolute path: {path}")
    normalized = posixpath.normpath(raw)
    if normalized == ".." or normalized.startswith("../"):
        raise DeployError(f"{flag} must stay inside --repo: {path}")
    return normalized


def dockerfile_stages(text: str) -> list[dict]:
    """Return the FROM stages of a Dockerfile with their line numbers."""
    logical: list[tuple[int, str]] = []
    buffer = ""
    start_line = 0
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if buffer:
            line = buffer + " " + line
        else:
            start_line = number
        if line.endswith("\\"):
            buffer = line[:-1].rstrip()
            continue
        logical.append((start_line, line))
        buffer = ""
    if buffer:
        logical.append((start_line, buffer))

    stages = []
    for line_number, line in logical:
        try:
            tokens = shlex.split(line, comments=False)
        except ValueError:
            continue
        if not tokens or tokens[0].upper() != "FROM":
            continue
        image = ""
        alias = ""
        build_platform = False
        index = 1
        while index < len(tokens):
            token = tokens[index]
            lowered = token.lower()
            if lowered == "as" and index + 1 < len(tokens):
                alias = tokens[index + 1]
                index += 2
                continue
            if token.startswith("--"):
                if lowered.startswith("--platform="):
                    value = token.split("=", 1)[1].lower()
                    if "buildplatform" in value.replace("$", "").replace("{", "").replace("}", ""):
                        build_platform = True
                index += 1
                continue
            if not image:
                image = token
            index += 1
        stages.append(
            {
                "line": line_number,
                "image": image,
                "alias": alias,
                "build_platform": build_platform,
            }
        )
    return stages


def check_build_platform(
    dockerfile_text: str,
    host_arch: str,
    target_arch: str,
    allow_qemu: bool,
) -> Optional[str]:
    """Check a cross-arch Dockerfile for the BUILDPLATFORM builder stage.

    Return a warning string when emulation is accepted.  Raise DeployError
    when a multi-stage build can fail with ``exec format error``.
    """
    host = normalize_arch(host_arch)
    target = normalize_arch(target_arch)
    if host == target:
        return None

    stages = dockerfile_stages(dockerfile_text)
    if len(stages) < 2:
        return (
            f"Cross-architecture build: host {host} builds linux/{target}. The "
            "Dockerfile has one stage, so every RUN step uses QEMU emulation. "
            "This is slow and can fail. Use a native builder host, or add a "
            "builder stage with --platform=$BUILDPLATFORM."
        )

    known_aliases: set[str] = set()
    for index, stage in enumerate(stages):
        is_final = index == len(stages) - 1
        references_local_stage = stage["image"] in known_aliases
        if not is_final and not references_local_stage and not stage["build_platform"]:
            label = stage["alias"] or stage["image"]
            message = (
                f"Cross-architecture build: host {host} builds linux/{target}. "
                f"Builder stage '{label}' (Dockerfile line {stage['line']}) does not "
                "set --platform=$BUILDPLATFORM. Its RUN steps execute the target "
                "image under QEMU and can fail with 'exec format error'. Add "
                f"--platform=$BUILDPLATFORM to that FROM line, for example "
                f"'FROM --platform=$BUILDPLATFORM {stage['image']} AS {label}'. "
                "Or pass --allow-qemu when emulation works on your host."
            )
            if allow_qemu:
                return message
            raise LintError(message)
        if stage["alias"]:
            known_aliases.add(stage["alias"])
    return None


def image_created_at(text: str) -> str:
    """Return the containerd createdAt value from ``ctr images info`` output."""
    match = re.search(r'"createdAt"\s*:\s*"([^"]+)"', text)
    return match.group(1) if match else ""


def usable_rollback_digest(image_id: str, image_name: str) -> str:
    """Turn a pod imageID into an image reference for ``kubectl set image``."""
    value = image_id.strip()
    if not value:
        return ""
    if value.startswith("docker-pullable://"):
        return value[len("docker-pullable://") :]
    if value.startswith("docker://"):
        value = value[len("docker://") :]
    if value.startswith("containerd://sha256:"):
        return f"{image_name}@{value[len('containerd://') :]}"
    if value.startswith("sha256:"):
        return f"{image_name}@{value}"
    if "@sha256:" in value:
        return value
    return ""


@dataclass
class Config:
    """The command line options of one deploy."""

    repo: Path
    dockerfile: str
    context: str
    image: str
    host: str
    namespace: str
    deployment: str
    health_url: str
    arch: str = DEFAULT_ARCH
    build_mode: str = DEFAULT_BUILD_MODE
    expect_status: tuple[int, ...] = (200,)
    keep_old_tags: int = DEFAULT_KEEP_OLD_TAGS
    timeout: int = DEFAULT_TIMEOUT
    dry_run: bool = False
    json_output: bool = False
    allow_qemu: bool = False
    image_name: str = field(init=False)

    def __post_init__(self) -> None:
        self.image_name, _ = split_image(self.image)
        self.arch = normalize_arch(self.arch)


class Deployer:
    """Run the build, import, rollout, health, and prune pipeline."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.git_sha = ""
        self.rollback_tag = ""
        self.label_selector = f"app={cfg.deployment}"
        self.rollback_cmd = (
            f"sudo k3s kubectl -n {cfg.namespace} set image "
            f"deploy/{cfg.deployment} <container>=<previous-image>"
        )
        self.rollback_repos = set(rollback_repositories(cfg.image_name))
        self.result: dict = {
            "ok": False,
            "dry_run": cfg.dry_run,
            "build_mode": cfg.build_mode,
            "git_sha": None,
            "image": cfg.image,
            "rollback_tag": None,
            "arch": cfg.arch,
            "rollout_seconds": None,
            "health_status": None,
            "pruned_tags": [],
            "rollback_cmd": self.rollback_cmd,
        }

    # ---------------------------------------------------------------- process
    def ssh_argv(self, command: str) -> list[str]:
        return ["ssh", *SSH_OPTIONS, self.cfg.host, command]

    def ssh(self, command: str) -> subprocess.CompletedProcess:
        return run_command(self.ssh_argv(command), stdin=subprocess.DEVNULL)

    def kubectl(self, *args: str) -> subprocess.CompletedProcess:
        command = "sudo k3s kubectl " + " ".join(shlex.quote(arg) for arg in args)
        return self.ssh(command)

    def ctr(self, *args: str) -> subprocess.CompletedProcess:
        command = "sudo k3s ctr " + " ".join(shlex.quote(arg) for arg in args)
        return self.ssh(command)

    # -------------------------------------------------------------- preflight
    def preflight(self) -> None:
        cfg = self.cfg
        repo = cfg.repo
        if not repo.is_dir():
            raise DeployError(f"--repo is not a directory: {repo}")

        git_sha = self.git("rev-parse", "--short=12", "HEAD")
        if git_sha.returncode != 0:
            raise DeployError(f"--repo is not a git repository: {repo}")
        self.git_sha = git_sha.stdout.strip()
        self.rollback_tag = f"{cfg.image_name}:sha-{self.git_sha}"
        self.result["git_sha"] = self.git_sha
        self.result["rollback_tag"] = self.rollback_tag

        status = self.git("status", "--porcelain")
        dirty = bool(status.stdout.strip()) if status.returncode == 0 else False
        if dirty:
            log("Warning: the git working tree is dirty.")
            if cfg.build_mode == "remote-native":
                log("Warning: remote-native builds git archive HEAD. Uncommitted changes are not in the image.")

        dockerfile_path = repo / cfg.dockerfile
        if not dockerfile_path.is_file():
            raise DeployError(f"Dockerfile not found: {dockerfile_path}")
        context_path = repo / cfg.context
        if not context_path.is_dir():
            raise DeployError(f"Build context is not a directory: {context_path}")

        if cfg.build_mode == "local-buildx":
            host_arch = platform.machine()
            text = dockerfile_path.read_text(encoding="utf-8")
            warning = check_build_platform(text, host_arch, cfg.arch, cfg.allow_qemu)
            if warning:
                log(f"Warning: {warning}")

        if not cfg.dry_run:
            self.check_disk()

    def git(self, *args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                ["git", "-C", str(self.cfg.repo), *args],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError as exc:
            raise DeployError("git not found in PATH.") from exc

    def check_disk(self) -> None:
        result = self.ssh("df -P /")
        if result.returncode != 0:
            log("Warning: cannot read disk usage on the target host.")
            return
        usage = None
        for line in result.stdout.splitlines()[1:]:
            match = re.search(r"(\d+)%", line)
            if match:
                usage = int(match.group(1))
                break
        if usage is None:
            log("Warning: cannot parse disk usage on the target host.")
        elif usage > DISK_WARN_PERCENT:
            log(f"Warning: target root disk is {usage}% full. Prune the node before the next deploy.")

    # ---------------------------------------------------------------- dry run
    def planned_commands(self) -> list[str]:
        cfg = self.cfg
        sha = f"<{cfg.image_name}:sha-<shortsha>>"
        tag = self.rollback_tag or sha
        if cfg.build_mode == "local-buildx":
            build = (
                f"docker buildx build --platform linux/{cfg.arch} --load "
                f"--label {REVISION_LABEL}=<sha> "
                f"-f {cfg.repo / cfg.dockerfile} -t {cfg.image} -t {tag} "
                f"{cfg.repo / cfg.context}"
            )
            import_line = f"docker save {cfg.image} {tag} | ssh {cfg.host} 'sudo k3s ctr images import -'"
        else:
            build = (
                f"git -C {cfg.repo} archive HEAD | ssh {cfg.host} "
                "'<script: mktemp -d, trap cleanup, docker build, docker save | sudo k3s ctr images import ->'"
            )
            import_line = "Include the import in the remote-native script."
        commands = [
            build,
            import_line,
            f"docker image inspect -f '{{{{.Architecture}}}}' {cfg.image}",
            f"ssh {cfg.host} sudo k3s ctr images ls -q",
            f"ssh {cfg.host} sudo k3s kubectl -n {cfg.namespace} get deploy {cfg.deployment} -o json",
            f"ssh {cfg.host} sudo k3s kubectl -n {cfg.namespace} get pods -l <selector> -o jsonpath='...imageID...'",
            f"ssh {cfg.host} sudo k3s kubectl -n {cfg.namespace} rollout restart deploy/{cfg.deployment}",
            f"ssh {cfg.host} sudo k3s kubectl -n {cfg.namespace} rollout status deploy/{cfg.deployment} --timeout={cfg.timeout}s",
            f"curl -sS -o /dev/null -w '%{{http_code}}' {cfg.health_url}",
            f"ssh {cfg.host} sudo k3s kubectl get pods --all-namespaces -o jsonpath='...'",
            f"Remove {cfg.image_name}:sha-* tags beyond --keep-old-tags {cfg.keep_old_tags}",
        ]
        return commands

    def plan(self) -> None:
        cfg = self.cfg
        log(f"Dry run: no builds and no remote changes. Image {cfg.image} as linux/{cfg.arch}.")
        for command in self.planned_commands():
            if cfg.json_output:
                log(command)
            else:
                print(command, flush=True)
        self.result["ok"] = True

    # ------------------------------------------------------------------ build
    def build(self) -> None:
        if self.cfg.build_mode == "local-buildx":
            self.build_local()
        else:
            self.build_remote()

    def build_local(self) -> None:
        cfg = self.cfg
        command = [
            "docker",
            "buildx",
            "build",
            "--platform",
            f"linux/{cfg.arch}",
            "--load",
            "--label",
            f"{REVISION_LABEL}={self.git_sha}",
            "-f",
            str(cfg.repo / cfg.dockerfile),
            "-t",
            cfg.image,
            "-t",
            self.rollback_tag,
            str(cfg.repo / cfg.context),
        ]
        log(f"Build {cfg.image} for linux/{cfg.arch}.")
        run_command(command, check=True, description="docker buildx build")

    def build_remote(self) -> None:
        cfg = self.cfg
        script = self.remote_build_script()
        log(f"Send git archive HEAD to {cfg.host}. Build natively.")
        producer = subprocess.Popen(
            ["git", "-C", str(cfg.repo), "archive", "HEAD"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert producer.stdout is not None and producer.stderr is not None
        consumer = subprocess.Popen(
            self.ssh_argv(script),
            stdin=producer.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        producer.stdout.close()
        out, err = consumer.communicate()
        producer_err = producer.stderr.read().decode("utf-8", "replace")
        producer.stderr.close()
        producer.wait()
        if out:
            log(out.decode("utf-8", "replace").rstrip())
        if err:
            log(err.decode("utf-8", "replace").rstrip())
        if producer.returncode != 0:
            raise DeployError(f"git archive failed (exit {producer.returncode}). {producer_err.strip()}")
        if consumer.returncode != 0:
            raise DeployError(
                f"Remote native build failed on {cfg.host} (exit {consumer.returncode}). "
                "The remote temp directory was removed by its EXIT trap."
            )

    def remote_build_script(self) -> str:
        cfg = self.cfg
        dockerfile = remote_relative(cfg.dockerfile, "--dockerfile")
        context = remote_relative(cfg.context, "--context")
        quote = shlex.quote
        arch = quote(cfg.arch)
        return f"""set -euo pipefail
D=$(mktemp -d)
docker_started=0
cleanup() {{
  if [ "$docker_started" = "1" ]; then
    sudo systemctl stop docker >/dev/null 2>&1 || true
  fi
  rm -rf "$D"
}}
trap cleanup EXIT INT TERM
tar -xf - -C "$D"
if ! docker info >/dev/null 2>&1; then
  sudo systemctl start docker
  docker_started=1
fi
docker build --label {quote(REVISION_LABEL + "=" + self.git_sha)} -f "$D"/{quote(dockerfile)} -t {quote(cfg.image)} -t {quote(self.rollback_tag)} "$D"/{quote(context)}
BUILT_ARCH=$(docker image inspect -f '{{{{.Architecture}}}}' {quote(cfg.image)})
if [ "$BUILT_ARCH" != {arch} ]; then
  printf 'Built image architecture is %s, but --arch %s. This host cannot build the requested architecture. Use --build-mode local-buildx with buildx, or use a host with the same architecture.\n' "$BUILT_ARCH" {arch} >&2
  exit 4
fi
docker save {quote(cfg.image)} {quote(self.rollback_tag)} | sudo k3s ctr images import -
"""

    def verify_arch(self) -> None:
        cfg = self.cfg
        result = run_command(
            ["docker", "image", "inspect", "-f", "{{.Architecture}}", cfg.image],
            description="docker image inspect",
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise DeployError(f"Cannot inspect the built image. {detail}")
        built = normalize_arch(result.stdout.strip())
        if built != cfg.arch:
            raise DeployError(
                f"Built image architecture is {built}, but --arch {cfg.arch}. "
                "The image was not imported and the cluster was not changed. "
                "Use --build-mode local-buildx with buildx, or a native host."
            )
        log(f"Image architecture verified: {built}.")

    # ----------------------------------------------------------------- import
    def import_image(self) -> None:
        cfg = self.cfg
        log("Import the image into k3s containerd.")
        producer = subprocess.Popen(
            ["docker", "save", cfg.image, self.rollback_tag],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert producer.stdout is not None and producer.stderr is not None
        consumer = subprocess.Popen(
            self.ssh_argv("sudo k3s ctr images import -"),
            stdin=producer.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        producer.stdout.close()
        out, err = consumer.communicate()
        producer_err = producer.stderr.read().decode("utf-8", "replace")
        producer.stderr.close()
        producer.wait()
        if out:
            log(out.decode("utf-8", "replace").rstrip())
        if err:
            log(err.decode("utf-8", "replace").rstrip())
        if producer.returncode != 0:
            raise DeployError(f"docker save failed (exit {producer.returncode}). {producer_err.strip()}")
        if consumer.returncode != 0:
            raise DeployError(f"Image import failed (exit {consumer.returncode}).")

    # ---------------------------------------------------------------- rollout
    def capture_previous(self) -> None:
        cfg = self.cfg
        previous_image = ""
        previous_container = ""
        selector = f"app={cfg.deployment}"
        deployment = self.kubectl(
            "-n", cfg.namespace, "get", "deploy", cfg.deployment, "-o", "json"
        )
        if deployment.returncode == 0:
            try:
                spec = json.loads(deployment.stdout)["spec"]
                containers = spec["template"]["spec"]["containers"]
                previous_image = containers[0].get("image", "")
                previous_container = containers[0].get("name", "")
                labels = spec.get("selector", {}).get("matchLabels", {})
                if labels:
                    selector = ",".join(f"{key}={value}" for key, value in labels.items())
            except (KeyError, IndexError, TypeError, ValueError):
                log("Warning: cannot read the Deployment spec. The rollback target is approximate.")
        else:
            log("Warning: cannot read the Deployment. The rollback target is approximate.")
        self.label_selector = selector

        pods = self.kubectl(
            "-n",
            cfg.namespace,
            "get",
            "pods",
            "-l",
            selector,
            "-o",
            'jsonpath={range .items[*]}{range .status.containerStatuses[*]}{.imageID}{"\\n"}{end}{end}',
        )
        digest = ""
        if pods.returncode == 0:
            for line in pods.stdout.splitlines():
                digest = usable_rollback_digest(line, cfg.image_name)
                if digest:
                    break

        target = digest or previous_image or "<previous-image>"
        self.rollback_cmd = (
            f"sudo k3s kubectl -n {cfg.namespace} set image "
            f"deploy/{cfg.deployment} {previous_container or '<container>'}={target}"
        )
        self.result["rollback_cmd"] = self.rollback_cmd
        log(f"Previous image: {previous_image or 'unknown'}")

    def rollout(self) -> None:
        cfg = self.cfg
        self.capture_previous()
        started = time.monotonic()
        restart = self.kubectl(
            "-n", cfg.namespace, "rollout", "restart", f"deploy/{cfg.deployment}"
        )
        if restart.returncode != 0:
            self.diagnostics()
            raise DeployError(
                f"Rollout restart failed (exit {restart.returncode}). "
                f"Rollback with: {self.rollback_cmd}"
            )
        status = self.kubectl(
            "-n",
            cfg.namespace,
            "rollout",
            "status",
            f"deploy/{cfg.deployment}",
            f"--timeout={cfg.timeout}s",
        )
        elapsed = time.monotonic() - started
        if status.returncode != 0:
            self.diagnostics()
            raise DeployError(
                f"Rollout did not complete in {elapsed:.1f}s. "
                f"Rollback with: {self.rollback_cmd}"
            )
        self.result["rollout_seconds"] = round(elapsed, 3)
        log(f"Rollout complete in {elapsed:.1f}s.")

    def diagnostics(self) -> None:
        cfg = self.cfg
        log("Rollout failed. Collect pod details.")
        describe = self.kubectl(
            "-n", cfg.namespace, "describe", "pods", "-l", self.label_selector
        )
        if describe.stdout.strip():
            log(describe.stdout.rstrip())
        elif describe.stderr.strip():
            log(describe.stderr.rstrip())
        logs = self.kubectl(
            "-n",
            cfg.namespace,
            "logs",
            f"deploy/{cfg.deployment}",
            "--tail=40",
            "--all-containers=true",
        )
        if logs.stdout.strip():
            log("Last 40 log lines:")
            log(logs.stdout.rstrip())
        elif logs.stderr.strip():
            log(logs.stderr.rstrip())
        log(f"Rollback: {self.rollback_cmd}")

    # ----------------------------------------------------------------- health
    def curl_status(self) -> str:
        result = run_command(
            [
                "curl",
                "-sS",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code}",
                "--max-time",
                str(CURL_MAX_SECONDS),
                self.cfg.health_url,
            ],
            description="curl",
        )
        if result.returncode != 0:
            return "000"
        text = result.stdout.strip()
        return text if text.isdigit() else "000"

    def health(self) -> None:
        cfg = self.cfg
        log(f"Check health URL until HTTP {','.join(str(code) for code in cfg.expect_status)}.")
        deadline = time.monotonic() + cfg.timeout
        last = "000"
        while True:
            last = self.curl_status()
            if last.isdigit() and int(last) in cfg.expect_status:
                self.result["health_status"] = int(last)
                log(f"Health check passed: {last}.")
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(HEALTH_POLL_SECONDS, remaining))
        raise DeployError(
            f"Health check failed: {cfg.health_url} returned {last}, expected "
            f"{','.join(str(code) for code in cfg.expect_status)} within {cfg.timeout}s. "
            f"Rollback with: {self.rollback_cmd}"
        )

    # ------------------------------------------------------------------ prune
    def rollback_ref_matches(self, ref: str) -> bool:
        value = ref.split("@", 1)[0]
        slash = value.rfind("/")
        colon = value.rfind(":")
        if colon <= slash:
            return False
        if value[:colon] not in self.rollback_repos:
            return False
        return value[colon + 1 :].startswith("sha-")

    def in_use_text(self) -> str:
        result = self.kubectl(
            "get",
            "pods",
            "--all-namespaces",
            "-o",
            'jsonpath={range .items[*]}{range .status.containerStatuses[*]}{.image}{" "}{.imageID}{"\\n"}{end}{end}',
        )
        return result.stdout if result.returncode == 0 else ""

    def prune(self) -> None:
        cfg = self.cfg
        listing = self.ctr("images", "ls", "-q")
        if listing.returncode != 0:
            log("Warning: cannot list images. Skip old tag pruning.")
            return

        refs = [line.strip() for line in listing.stdout.splitlines() if line.strip()]
        candidates = [ref for ref in refs if self.rollback_ref_matches(ref)]
        current = [ref for ref in candidates if ref.endswith(f":sha-{self.git_sha}")]
        others = [ref for ref in candidates if ref not in current]
        if not others:
            return

        in_use = self.in_use_text()
        scored = []
        for ref in others:
            info = self.ctr("images", "info", ref)
            created = image_created_at(info.stdout) if info.returncode == 0 else ""
            if not created:
                log(f"Warning: cannot read the creation time of {ref}. Keep it.")
                continue
            scored.append((created, ref))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)

        keep_count = cfg.keep_old_tags
        kept = {ref for _, ref in scored[:keep_count]}
        removed = []
        for _, ref in scored:
            if ref in kept:
                continue
            if ref in in_use:
                log(f"Keep {ref}: a running container uses it.")
                continue
            removal = self.ctr("images", "rm", ref)
            if removal.returncode == 0:
                removed.append(ref)
                log(f"Removed old tag {ref}.")
            else:
                log(f"Warning: cannot remove {ref}. Keep it.")
        self.result["pruned_tags"] = removed

    # ------------------------------------------------------------------- main
    def deploy(self) -> dict:
        self.preflight()
        if self.cfg.dry_run:
            self.plan()
            return self.result
        self.build()
        if self.cfg.build_mode == "local-buildx":
            self.verify_arch()
            self.import_image()
        self.rollout()
        self.health()
        self.prune()
        self.result["ok"] = True
        return self.result


def run_command(
    args: Sequence[str],
    *,
    stdin: object = subprocess.DEVNULL,
    check: bool = False,
    description: str = "",
) -> subprocess.CompletedProcess:
    """Run one command. Raise DeployError on failure when ``check`` is true."""
    label = description or args[0]
    try:
        result = subprocess.run(args, capture_output=True, text=True, stdin=stdin)
    except FileNotFoundError as exc:
        raise DeployError(f"{label} failed: command not found in PATH.") from exc
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise DeployError(f"{label} failed (exit {result.returncode}). {detail}")
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run",
        description="Build a local image, import it into k3s containerd, and restart a Deployment.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  run --repo ./app --dockerfile Dockerfile --context . \\\n"
            "      --image app:arm64 --host <host> --namespace <ns> \\\n"
            "      --deployment app --health-url https://example.com/readyz\n"
            "  run ... --dry-run --json\n"
        ),
    )
    parser.add_argument("--repo", required=True, help="Application git repository.")
    parser.add_argument("--dockerfile", default="Dockerfile", help="Dockerfile path, relative to --repo.")
    parser.add_argument("--context", default=".", help="Build context, relative to --repo. Default: .")
    parser.add_argument("--image", required=True, help="Mutable image tag, for example app:arm64.")
    parser.add_argument("--host", required=True, help="SSH host of the k3s node.")
    parser.add_argument("--namespace", required=True, help="Kubernetes namespace.")
    parser.add_argument("--deployment", required=True, help="Deployment name.")
    parser.add_argument("--health-url", required=True, help="URL for the post-deploy health check.")
    parser.add_argument("--arch", default=DEFAULT_ARCH, help=f"Target architecture. Default: {DEFAULT_ARCH}.")
    parser.add_argument(
        "--build-mode",
        choices=BUILD_MODES,
        default=DEFAULT_BUILD_MODE,
        help=f"Build on this host with buildx, or build natively on --host. Default: {DEFAULT_BUILD_MODE}.",
    )
    parser.add_argument(
        "--expect-status",
        default=DEFAULT_EXPECT_STATUS,
        help="Expected health HTTP status. Comma-separated codes are allowed. Default: 200.",
    )
    parser.add_argument(
        "--keep-old-tags",
        type=int,
        default=DEFAULT_KEEP_OLD_TAGS,
        help=f"Old <name>:sha-* tags to keep. Default: {DEFAULT_KEEP_OLD_TAGS}.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help=f"Rollout and health timeout in seconds. Default: {DEFAULT_TIMEOUT}.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print the plan. Change nothing.")
    parser.add_argument("--json", action="store_true", help="Print one JSON object on stdout.")
    parser.add_argument(
        "--allow-qemu",
        action="store_true",
        help="Accept QEMU emulation for a cross-arch multi-stage build.",
    )
    return parser


def parse_args(argv: Optional[Sequence[str]] = None) -> Config:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.keep_old_tags < 0:
        parser.error("--keep-old-tags must be 0 or more.")
    if args.timeout < 1:
        parser.error("--timeout must be 1 second or more.")
    if not ARCH_PATTERN.fullmatch(args.arch):
        parser.error("--arch must contain only lowercase letters, digits, underscores, and hyphens.")
    try:
        statuses = parse_statuses(args.expect_status)
        split_image(args.image)
    except DeployError as exc:
        parser.error(str(exc))
    return Config(
        repo=Path(args.repo).expanduser().resolve(),
        dockerfile=args.dockerfile,
        context=args.context,
        image=args.image,
        host=args.host,
        namespace=args.namespace,
        deployment=args.deployment,
        health_url=args.health_url,
        arch=args.arch,
        build_mode=args.build_mode,
        expect_status=statuses,
        keep_old_tags=args.keep_old_tags,
        timeout=args.timeout,
        dry_run=args.dry_run,
        json_output=args.json,
        allow_qemu=args.allow_qemu,
    )


def human_summary(result: dict) -> None:
    if not result.get("ok"):
        return
    print(f"Deployed {result['image']}.")
    print(f"Git revision: {result['git_sha']}")
    print(f"Architecture: {result['arch']}")
    print(f"Rollback tag: {result['rollback_tag']}")
    if result.get("rollout_seconds") is not None:
        print(f"Rollout seconds: {result['rollout_seconds']}")
    if result.get("health_status") is not None:
        print(f"Health status: {result['health_status']}")
    if result.get("pruned_tags"):
        print("Pruned tags: " + ", ".join(result["pruned_tags"]))
    print(f"Rollback: {result['rollback_cmd']}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    cfg = parse_args(argv)
    deployer = Deployer(cfg)
    code = 0
    try:
        result = deployer.deploy()
    except DeployError as exc:
        result = deployer.result
        result["ok"] = False
        result["rollback_cmd"] = deployer.rollback_cmd
        if cfg.json_output:
            result["error"] = str(exc)
        log(f"Error: {exc}")
        code = exc.exit_code
    if cfg.json_output:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif code == 0 and not cfg.dry_run:
        human_summary(result)
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("Interrupted.")
        sys.exit(130)
