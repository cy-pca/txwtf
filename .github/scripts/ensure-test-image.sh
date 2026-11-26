#!/usr/bin/env bash
# Make sure this host's Docker daemon has the run's test image
# ($TXWTF_TEST_IMAGE), building it at most once per host per run.
#
# Usage: .github/scripts/ensure-test-image.sh   (after run-tests.sh --generate-only)
#
# Every image lane (build-image, integration-postgres, integration-seaweedfs-s3,
# frontend-tests) calls this. build-image runs first and builds on its host; a
# lane on that host finds the image and returns at once. A lane on another host
# builds it there, and a second lane on that host waits on the lock and then
# finds it. On GitHub-hosted runners every job is a fresh VM, so each lane
# builds its own copy. The image used to travel between jobs as a docker-save
# artifact, about 1 GB per run. That counts against Actions storage while the
# repository is private (on the repository this was imported from it used up
# the plan's storage and every upload failed), and on the project's own
# runners the export and upload cost ~8 min and each lane's download and
# load ~5 min.
#
# Builds are serialised per host. Two builds unpacking the same base layer
# into the shared containerd content store at once fail with
# "failed to open writer: ref moby/... locked ... unavailable". A wait that
# times out fails the step; it never builds unserialised.
set -euo pipefail

: "${TXWTF_TEST_IMAGE:?is not set; it names the test image of this run}"
compose_file="${TXWTF_TEST_COMPOSE_FILE:-docker-compose.test-suite.yml}"
log="${CI_SCRATCH:-${RUNNER_TEMP:-/tmp}}/image-build.$$.log"

have_image() { docker image inspect "$TXWTF_TEST_IMAGE" >/dev/null 2>&1; }

if have_image; then
  echo "$TXWTF_TEST_IMAGE is already on this host"
  exit 0
fi

# The lock dir is root:docker 2775 so runner services on one host that run as
# different users share it even where no tmpfiles.d unit made it, and the
# lock file is group-readable so another user's O_RDONLY flock works under
# any umask.
# Making it needs sudo; building unserialised is only the last resort.
lock_dir="${TXWTF_IMAGE_LOCK_DIR:-/run/lock/txwtf}"
sudo -n install -d -m 2775 -g docker "$lock_dir" 2>/dev/null \
  || mkdir -p "$lock_dir" 2>/dev/null || true
lock="$lock_dir/image-build.lock"
[ -e "$lock" ] || ( : > "$lock" ) 2>/dev/null || true
chmod g+rw "$lock" 2>/dev/null || true
if [ -r "$lock" ]; then
  # Up to 20 min for another build on this host (another run's, or this run's
  # other lane) to finish.
  exec 9<"$lock"
  flock -w 1200 9 || { echo "::error::could not acquire $lock within 20m"; exit 1; }
else
  echo "::notice::shared build lock $lock unavailable; building unserialised"
fi

# Another lane of this run may have built it while this one waited.
if have_image; then
  echo "$TXWTF_TEST_IMAGE was built on this host while waiting for the lock"
  exit 0
fi

# backend and test-runner share one image tag, so building backend produces
# the image every service uses. The lock only covers txwtf's builds; other
# repos' runners can share this daemon, and when one of them writes the same
# base layer at the same moment containerd fails ours with "ref ... locked".
# That race is transient, so retry it; any other failure is real.
for attempt in 1 2 3; do
  if docker compose -f "$compose_file" build backend 2>&1 | tee "$log"; then
    have_image || { echo "::error::the build finished but $TXWTF_TEST_IMAGE is not on this host"; exit 1; }
    echo "Built $TXWTF_TEST_IMAGE on this host"
    exit 0
  fi
  if [ "$attempt" = 3 ] || ! grep -q 'failed to open writer: ref .* locked' "$log"; then
    exit 1
  fi
  echo "::warning::containerd content-store race (attempt $attempt); retrying"
  sleep 20
done
