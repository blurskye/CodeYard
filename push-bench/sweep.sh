#!/usr/bin/env bash
set -euo pipefail
: "${bin:?}" "${out:?}"
export PLAN_MODE=none WIRE_ORDER="$FIRST-first"
args=()
if [[ $ENGINE == postgres ]]; then
    : "${GITSERV_TEST_DATABASE_URL:?}"
    PLAN_MODE=auto
    args=(--postgres-env GITSERV_TEST_DATABASE_URL)
fi
roles=(owner collaborator)
if [[ $ROLE_ORDER == reverse ]]; then roles=(collaborator owner); fi
result=0
for ROLE in "${roles[@]}"; do
    export ROLE
    echo "Measuring $ROLE ($WIRE_ORDER)"
    path="$TMPDIR/$ROLE"
    code=0
    timeout -k 125 950 python3 -IBu client/bench.py --binary "$bin" --users 3 \
        --clients 8 --operations push --transport both --seconds 60 \
        --timeout 60 --topology "$LAYOUT" --verify-push --drain-queue \
        "${args[@]}" --output "$path" > "$TMPDIR/$ROLE.log" 2>&1 || code=$?
    probe=not-started
    stage=complete
    if [[ -s $path/probe ]]; then probe=$(head -c 256 "$path/probe"); fi
    if (( code )); then
        stage=unknown
        if [[ -s $path/failure ]]; then stage=$(head -c 256 "$path/failure"); fi
    fi
    printf '%s\t%d\t%s\t%s\n' "$ROLE" "$code" "$probe" "$stage" | tee -a "$out/status.tsv"
    if [[ -f $path/results.json ]]; then
        cp "$path/results.json" "$out/$ROLE.json"
        python3 -IB report.py "$out/$ROLE.json" || result=1
    else
        result=1
    fi
    [[ $code == 0 && $probe == ready ]] || result=1
done
exit "$result"
