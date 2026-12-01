#!/usr/bin/env bash
# Deploy v2 over v1 while traffic is flowing, then show what users saw.
#
#   ./run_demo.sh recreate     stop v1, then start v2 on the same port
#   ./run_demo.sh blue-green   start v2 next to v1, wait until it is ready,
#                              switch the load balancer pool, then drain v1
#
# Environment: BASE_PORT (default 8080: LB on 8080, blue on 8081, green on 8082),
#              WARMUP seconds v2 needs before it is ready (default 3),
#              DURATION of the traffic in seconds (default 20), DEPLOY_AT second (default 5).
# Exit code: 0 deployed and users saw no errors, 1 users saw errors,
#            2 deploy aborted (load balancer refused to switch to v2), 3 usage or setup problem.
set -euo pipefail
cd "$(dirname "$0")"
APP=../../app/demo_app.py

STRATEGY=${1:-}
BASE_PORT=${BASE_PORT:-8080}
WARMUP=${WARMUP:-3}
DURATION=${DURATION:-20}
DEPLOY_AT=${DEPLOY_AT:-5}
LB_PORT=$BASE_PORT
BLUE_PORT=$((BASE_PORT + 1))
GREEN_PORT=$((BASE_PORT + 2))
LB=http://127.0.0.1:$LB_PORT

case "$STRATEGY" in
    recreate|blue-green) ;;
    *) echo "usage: $0 recreate|blue-green" >&2; exit 3 ;;
esac

pids=()
# shellcheck disable=SC2329  # invoked via trap
cleanup() {
    for p in "${pids[@]}"; do kill "$p" 2>/dev/null || true; done
    wait 2>/dev/null || true
}
trap cleanup EXIT

step() { printf '%s [deploy] %s\n' "$(date +%H:%M:%S)" "$*" >&2; }

wait_for() {  # wait_for <url> <seconds>: until the URL answers 200
    local url=$1 deadline=$((SECONDS + $2))
    until curl -sf -o /dev/null --max-time 1 "$url"; do
        if (( SECONDS >= deadline )); then step "timed out waiting for $url"; exit 3; fi
        sleep 0.2
    done
}

step "strategy: $STRATEGY"
python3 "$APP" --port "$BLUE_PORT" --version v1 --quiet & blue=$!; pids+=("$blue")
wait_for "http://127.0.0.1:$BLUE_PORT/readyz" 10
python3 lb.py --port "$LB_PORT" --backend "http://127.0.0.1:$BLUE_PORT" & pids+=("$!")
wait_for "$LB/" 10

out=$(mktemp)
python3 loadgen.py "$LB/" --duration "$DURATION" > "$out" & loadgen=$!
sleep "$DEPLOY_AT"

if [[ "$STRATEGY" == recreate ]]; then
    step "stopping v1"
    kill -TERM "$blue"; wait "$blue" || true
    step "starting v2 on :$BLUE_PORT (warm-up ${WARMUP}s)"
    python3 "$APP" --port "$BLUE_PORT" --version v2 --startup-delay "$WARMUP" --quiet & pids+=("$!")
else
    step "starting v2 on :$GREEN_PORT (warm-up ${WARMUP}s), v1 keeps serving"
    python3 "$APP" --port "$GREEN_PORT" --version v2 --startup-delay "$WARMUP" --quiet & green=$!; pids+=("$green")
    wait_for "http://127.0.0.1:$GREEN_PORT/readyz" $((WARMUP + 10))
    step "v2 ready, switching pool to :$GREEN_PORT"
    if curl -sf -X PUT --data "http://127.0.0.1:$GREEN_PORT" "$LB/lb/pool" > /dev/null; then
        step "draining v1"
        kill -TERM "$blue"; wait "$blue" || true
    else
        step "switch refused: v2 is not healthy. Deploy aborted, v1 keeps serving; stopping v2"
        kill -TERM "$green"; wait "$green" || true
        aborted=1
    fi
fi
step "deploy step done, waiting for traffic to end"

rc=0
wait "$loadgen" || rc=$?
[[ -n "${aborted:-}" && "$rc" == 0 ]] && rc=2
cleanup; trap - EXIT
echo
cat "$out"
rm -f "$out"
exit "$rc"
