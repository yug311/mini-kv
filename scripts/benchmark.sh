#!/usr/bin/env bash
# Benchmark mini-kv (fsync always / everysec) against real Redis with the
# equivalent append-only-file settings. Run from anywhere with the venv active.
set -u

for tool in redis-benchmark redis-cli redis-server; do
  command -v "$tool" >/dev/null || { echo "missing $tool (brew install redis)"; exit 1; }
done

cd "$(dirname "$0")/.."
TMP=$(mktemp -d)
PID=""

stop() {
  if [ -n "$PID" ]; then
    kill -9 "$PID" 2>/dev/null
    wait "$PID" 2>/dev/null
    PID=""
  fi
}
trap 'stop; rm -rf "$TMP"' EXIT

wait_ready() {  # port
  for _ in $(seq 1 100); do
    [ "$(redis-cli -p "$1" PING 2>/dev/null)" = "PONG" ] && return 0
    sleep 0.1
  done
  echo "server on port $1 did not start"
  exit 1
}

bench() {  # label port requests
  echo "== $1 (requests: $3, clients: 50) =="
  redis-benchmark -p "$2" -t set,get -n "$3" -c 50 -r 1000 -q
  echo
}

run_minikv() {  # policy requests
  python -m mini_kv.server --port 6401 --log-file "$TMP/kv-$1.wal" --fsync "$1" >/dev/null 2>&1 &
  PID=$!
  wait_ready 6401
  bench "mini-kv, fsync=$1" 6401 "$2"
  stop
}

run_redis() {  # policy requests
  mkdir -p "$TMP/redis-$1"
  redis-server --port 6402 --dir "$TMP/redis-$1" --appendonly yes --appendfsync "$1" --save "" >/dev/null 2>&1 &
  PID=$!
  wait_ready 6402
  bench "real Redis, appendfsync=$1" 6402 "$2"
  stop
}

echo "machine: $(uname -sm) | $(python --version) | $(redis-server --version | cut -d' ' -f1-3)"
echo

run_minikv always 5000
run_redis  always 5000
run_minikv everysec 100000
run_redis  everysec 100000