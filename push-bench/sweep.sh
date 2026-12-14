#!/usr/bin/env bash
set -euo pipefail
: "${bin:?}" "${out:?}" "${GITEA_BIN:?}"
if [[ $ENGINE == postgres ]]; then
    : "${GITSERV_TEST_DATABASE_URL:?}"
fi
code=0
timeout -k 120 2100 python3 -IBu client/forge.py --binary "$bin" --users 3 \
    --clients 8 --operations push --transport "$FIRST" --timeout 60 --topology isolated \
    --verify-push --drain-queue || code=$?
printf '%s\t%d\n' "$BUILD" "$code" | tee "$out/status.tsv"
exit "$code"
