#!/usr/bin/env bash
# Record and replay API tests with Keploy.   scripts/keploy.sh seed | build | record | test
#
# Why Docker: the open-source Keploy build intercepts traffic with eBPF, which is Linux-only, so on macOS
# it records an app running inside Docker (Docker Desktop must be running). The recorded cases live in
# keploy/test-set-0/ and are committed. They cover reads and guardrail errors only, so replay is repeatable;
# approve/reject (which change state) are tested in pytest (tests/test_api.py).
set -euo pipefail
cd "$(dirname "$0")/.."

KEPLOY="${KEPLOY:-$HOME/.keploy/bin/keploy}"
PYTHON="${PYTHON:-python}"
KEPLOY_PATH="${KEPLOY_PATH:-.}"          # where keploy/test-set-N is written (record) or read (test)
WORK=".keploy-work"                      # git-ignored: a seed ledger and the copy the container uses
IMAGE="bookkeeping-api"
APP_CMD="docker run -p 8000:8000 --name $IMAGE --network keploy-network -v $PWD/$WORK:/data $IMAGE"

need_docker() { docker info >/dev/null 2>&1 || { echo "Docker is not running. Start Docker Desktop first." >&2; exit 1; }; }
need_keploy() { [ -x "$KEPLOY" ] || { echo "Keploy not found at $KEPLOY (see README, Setup)." >&2; exit 1; }; }

seed() {   # a deterministic ledger, rebuilt from the cached model reads (no API key, no network)
  mkdir -p "$WORK"
  LEDGER_DB="$PWD/$WORK/seed.db" "$PYTHON" -m agent.run --month 2026-11 --no-second-opinion >/dev/null
  cp "$WORK/seed.db" "$WORK/ledger.db"
  echo "seeded $WORK/ledger.db from the cache"
}

reset_db() { [ -f "$WORK/seed.db" ] || seed; cp "$WORK/seed.db" "$WORK/ledger.db"; docker rm -f "$IMAGE" >/dev/null 2>&1 || true; }

build() {
  need_docker
  docker build -q -t "$IMAGE" .
  docker network create keploy-network >/dev/null 2>&1 || true
  docker volume create --driver local --opt type=debugfs --opt device=debugfs debugfs >/dev/null 2>&1 || true
  echo "built image $IMAGE"
}

record() {
  need_docker; need_keploy; reset_db
  "$KEPLOY" record -c "$APP_CMD" --container-name "$IMAGE" --path "$KEPLOY_PATH" --record-timer 75s >/dev/null 2>&1 &
  for _ in $(seq 1 40); do sleep 3; nc -z localhost 8000 2>/dev/null && break; done   # TCP check: not recorded
  sleep 4
  ./scripts/api_traffic.sh http://localhost:8000
  sleep 4
  pkill -f "keploy record" || true
  sleep 4
  docker rm -f "$IMAGE" >/dev/null 2>&1 || true
  echo "recorded into $KEPLOY_PATH/keploy/"
}

run_tests() {
  need_docker; need_keploy; reset_db
  "$KEPLOY" test -c "$APP_CMD" --container-name "$IMAGE" --path "$KEPLOY_PATH" --delay 15 --api-timeout 15 \
    2>&1 | sed 's/\x1b\[[0-9;]*m//g' | grep -E "Total tests|Total test passed|Total test failed|Test Suite Name|^\s+\"test-set-" \
    | sort -u ; exit "${PIPESTATUS[0]}"
}

case "${1:-}" in
  seed) seed ;;
  build) build ;;
  record) record ;;
  test) run_tests ;;
  *) echo "usage: scripts/keploy.sh seed | build | record | test" >&2; exit 2 ;;
esac
