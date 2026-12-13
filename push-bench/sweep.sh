#!/usr/bin/env bash
set -euo pipefail
: "${bin:?}" "${out:?}"
args=()
if [[ $ENGINE == postgres ]]; then
    : "${GITSERV_TEST_DATABASE_URL:?}"
    args+=(--postgres-env GITSERV_TEST_DATABASE_URL)
fi
# A fresh server and database for each round. The protocols run serially.
rounds=(default wide small smallwide widegeneric)
if [[ $SWEEP_ORDER == reverse ]]; then rounds=(widegeneric smallwide small wide default); fi
for round in "${rounds[@]}"; do
    export PLAN_MODE=auto WIRE_ORDER="$FIRST-first" CACHE_CAP=100
    seconds=60
    count=8
    pool=20
    case "$round" in wide|smallwide|widegeneric) CACHE_CAP=512;; esac
    case "$round" in small|smallwide) pool=8;; esac
    if [[ $round == widegeneric ]]; then PLAN_MODE=generic; fi
    path="$TMPDIR/$round"
    echo "Starting $ENGINE $LAYOUT C$count round $round at $(date -u)"
    code=0
    timeout -k 125 900 python3 -IBu client/bench.py --binary "$bin" --users 1 \
        --clients "$count" --postgres-pool "$pool" --operations push --transport both --seconds "$seconds" \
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
done
