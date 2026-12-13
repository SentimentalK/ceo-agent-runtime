# k3s.deploy_image

Builds an image and deploys it to a k3s node. Imports the image into the k3s containerd store. Restarts the Deployment. Checks a health URL. Removes old rollback tags.

Keep a static image tag in the manifest repository, for example `app:arm64`. Set `imagePullPolicy: IfNotPresent`. This tool builds that tag again. The manifests do not change. An application deploy makes no commits in the manifest repository.

## Requirements

- `git`, `docker` with `buildx`, `ssh`, and `curl` on this host.
- `sudo k3s` and `sudo systemctl` on the target host.
- SSH key login to the target host. The tool uses `BatchMode=yes` and cannot type a password.
- A Deployment that uses the mutable image tag and `imagePullPolicy: IfNotPresent`.

## Run

```bash
capabilities/k3s.deploy_image/run \
  --repo /path/to/app-repo \
  --dockerfile path/to/Dockerfile \
  --context . \
  --image app:arm64 \
  --host <host> \
  --namespace <namespace> \
  --deployment <deployment> \
  --health-url https://example.com/readyz \
  [--arch arm64] \
  [--build-mode local-buildx|remote-native] \
  [--expect-status 200] \
  [--keep-old-tags 2] \
  [--timeout 180] \
  [--allow-qemu] \
  [--dry-run] \
  [--json]
```

## Options

- `--repo`: Git repository of the application. The tool reads the git revision here.
- `--dockerfile`: Dockerfile path. It is relative to `--repo`. Default: `Dockerfile`.
- `--context`: Build context. It is relative to `--repo`. Default: `.`.
- `--image`: Mutable image tag, for example `app:arm64`. Give a tag, not a digest.
- `--host`: SSH host of the k3s node.
- `--namespace`: Kubernetes namespace of the Deployment.
- `--deployment`: Deployment name.
- `--health-url`: URL for the post-deploy health check.
- `--arch`: Target architecture. Default: `arm64`. Use only lowercase letters, digits, underscores, and hyphens, for example `arm64` or `x86_64`.
- `--build-mode`: `local-buildx` or `remote-native`. Default: `local-buildx`.
- `--expect-status`: Expected health HTTP status. Use commas for more codes, for example `200,503`. Default: `200`.
- `--keep-old-tags`: Number of old `<name>:sha-*` tags to keep. Default: `2`.
- `--timeout`: Rollout and health timeout in seconds. Default: `180`.
- `--allow-qemu`: Accept QEMU emulation for a cross-architecture multi-stage build.
- `--dry-run`: Print the planned commands. Do not build. Do not change the host.
- `--json`: Print one JSON object on stdout. Send progress to stderr.

## Steps

1. Preflight. Read the git revision. Warn when the working tree is dirty. Check the Dockerfile and the build context. Warn when the target root disk is more than 80% full.
2. Cross-architecture lint. When `local-buildx` builds for another architecture, check each builder stage. A builder stage must have `--platform=$BUILDPLATFORM`. Without it, the build can fail with `exec format error`. The lint also runs with `--dry-run`, so the dry run predicts the real failure. Only `--allow-qemu` accepts emulation. The lint failure exits with code 2.
3. Build. Tag the mutable image tag and the immutable `<name>:sha-<shortsha>` tag. Add the label `org.opencontainers.image.revision=<sha>`.
4. Verify the architecture. `local-buildx` reads `docker image inspect`. Stop if the architecture is not `--arch`. Do not touch containerd or the cluster.
5. Import. Run `docker save <image> <rollback-tag> | ssh <host> sudo k3s ctr images import -`. Do not write a tarball to disk.
6. Restart. Save the previous image. Run `rollout restart` and `rollout status`. Measure the rollout time.
7. Check health. Poll `--health-url` until the status is in `--expect-status`. Stop with exit code 1 after `--timeout` seconds.
8. Prune. Remove only old `<name>:sha-*` tags beyond `--keep-old-tags`. Keep the current rollback tag. Keep images that a running container uses. Keep a tag when its creation time cannot be read. Never run `ctr images prune -a`. Match the configured repository exactly. An unqualified `--image app:arm64` matches `app` and `docker.io/library/app` only. It never matches another registry that has the same final name.

`remote-native` builds on the target host. The tool sends `git archive HEAD` over SSH. The remote script uses `mktemp -d` and a `trap` to remove the directory. The script starts Docker only when the socket is not active. The script stops Docker only when it started Docker. The script verifies the architecture before the import.

## Output

`--json` prints these keys:

- `ok`: `true` when the deploy completed.
- `dry_run`: `true` for a dry run.
- `build_mode`: `local-buildx` or `remote-native`.
- `git_sha`: Short git revision, 12 characters.
- `image`: Mutable image tag.
- `rollback_tag`: Immutable tag of this build.
- `arch`: Target architecture.
- `rollout_seconds`: Seconds from restart to a complete rollout. `null` in a dry run.
- `health_status`: HTTP status of the health check. `null` in a dry run.
- `pruned_tags`: Tags that the tool removed.
- `rollback_cmd`: Command that sets the previous image on the Deployment.

A failed deploy prints `error` too.

## Rollback

The tool prints `rollback_cmd` on a failure. Run that command on the target host. It sets the previous image on the Deployment.

The immutable tag of the new build stays in containerd. Pin the Deployment to it when you must keep that build:

```bash
sudo k3s kubectl -n <namespace> set image deploy/<deployment> <container>=<name>:sha-<shortsha>
```

## Rules

1. Run with `--dry-run` first. Read the planned commands.
2. Use `--build-mode remote-native` for a native builder. Use `--build-mode local-buildx` for buildx on this host.
3. Pass `--allow-qemu` only when the cross-architecture build works with emulation.
4. Do not change the image tag in the Deployment manifests for an application deploy.
5. Do not run `sudo k3s ctr images prune -a`. This tool removes named tags only.
6. Commit the application changes before a `remote-native` deploy. The build uses `git archive HEAD`. Uncommitted changes are not in the image.

## Limits

- The health check uses `curl`. A self-signed certificate fails the check unless curl trusts it.
- `remote-native` needs `tar`, `docker`, `sudo k3s`, and `sudo systemctl` on the target host.
- The tool does not change the Deployment manifest. It restarts the Deployment and relies on the mutable tag.
- The tool does not roll back automatically. Use the printed rollback command.
