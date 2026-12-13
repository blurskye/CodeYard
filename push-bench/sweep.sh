#!/usr/bin/env bash
set -euo pipefail
: "${bin:?}" "${out:?}" "${GITSERV_TEST_DATABASE_URL:?}"
failed=0
rounds=(bare sqlite2 auto8 generic8 sqlite8 packed)
if [[ $SWEEP_ORDER == reverse ]]; then rounds=(packed sqlite8 generic8 auto8 sqlite2 bare); fi
for round in "${rounds[@]}"; do
    export PLAN_MODE=auto WIRE_ORDER="$FIRST-first" CACHE_CAP=512
    export REPLAY_WORKERS="${round: -1}"
    path="$TMPDIR/$round"
    echo "Starting isolated C8 round $round at $(date -u)"
    code=0
    if [[ $round == bare || $round == packed ]]; then
        timeout -k 125 900 python3 -IBu client/bare.py "$round" "$path" || code=$?
    else
        args=()
        case "$round" in
            sqlite*) PLAN_MODE=none; CACHE_CAP=0;;
            auto8|generic8)
                args=(--postgres-env GITSERV_TEST_DATABASE_URL --postgres-pool 20)
                if [[ $round == generic8 ]]; then PLAN_MODE=generic; fi;;
            *) exit 2;;
        esac
        timeout -k 125 900 python3 -IBu client/bench.py --binary "$bin" --users 1 \
            --clients 8 --replay-workers "$REPLAY_WORKERS" --operations push --transport both --seconds 60 \
            --timeout 45 --topology "$LAYOUT" --verify-push --drain-queue \
            "${args[@]}" --output "$path" > "$TMPDIR/$round.log" 2>&1 || code=$?
    fi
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
        if [[ $round != bare && $round != packed ]]; then
            python3 -IB report.py "$out/$round.json" || failed=1
        fi
    else
        failed=1
    fi
    if [[ $code != 0 || $probe != ready ]]; then failed=1; fi
done
exit "$failed"
