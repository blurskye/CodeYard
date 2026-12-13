#!/usr/bin/env bash
set -euo pipefail
: "${bin:?}" "${out:?}"
args=()
if [[ $ENGINE == postgres ]]; then
    : "${GITSERV_TEST_DATABASE_URL:?}"
    args+=(--postgres-env GITSERV_TEST_DATABASE_URL)
fi
# Two verified pushes per protocol with plan instrumentation enabled.
round=control
export PLAN_MODE=auto WIRE_ORDER="$FIRST-first"
seconds=20
count=1
path="$TMPDIR/$round"
echo "Starting $ENGINE $LAYOUT C$count round $round at $(date -u)"
code=0
timeout -k 125 900 python3 -IBu client/bench.py --binary "$bin" --users 1 \
    --clients "$count" --operations push --transport both --seconds "$seconds" \
    --timeout 45 --topology "$LAYOUT" --verify-push --drain-queue \
    "${args[@]}" --output "$path" > "$TMPDIR/$round.log" 2>&1 || code=$?
probe=not-started
stage=complete
if [[ -s $path/probe ]]; then probe=$(head -c 256 "$path/probe"); fi
if (( code )); then
    stage=unknown
    if [[ -s $path/failure ]]; then stage=$(head -c 256 "$path/failure"); fi
fi
printf '%s\t%d\t%s\t%s\n' "$round" "$code" "$probe" "$stage" | tee -a "$out/status.tsv"
if [[ -f $path/results.json ]]; then
    cp "$path/results.json" "$out/$round.json"
    python3 -IB report.py "$out/$round.json"
fi
[[ $code == 0 && $probe == ready ]]
timeout -k 5 60 python3 -IB plans.py "$GITSERV_TEST_POSTGRES_DATA/log/shape.json" \
    "$out/control.json" "$out/shapes.json"
