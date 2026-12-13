#!/usr/bin/env bash
# Run inside the pinned test environment with an owned, disposable PostgreSQL.
set -euo pipefail
[[ $# -gt 0 ]] || { echo 'Supply a test command.' >&2; exit 2; }
[[ -z ${PG_BIN:-} ]] || export PATH="$PG_BIN:$PATH"
scripts=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
role=${PG_ROLE:-builder}
# libtest runs one test per CPU when neither variable is set.
threads=${RUST_TEST_THREADS:-${CARGO_BUILD_JOBS:-$(nproc)}}
[[ $role =~ ^[a-zA-Z_][a-zA-Z0-9_-]*$ && $threads =~ ^[1-9][0-9]*$ && ${#threads} -le 5 ]] || { echo 'Invalid PostgreSQL role or test concurrency.' >&2; exit 2; }
# Each concurrent fixture may own several pools; reserve 32 connections per test plus maintenance.
connections=$((10#$threads * 32 + 100))
pg=$(mktemp -d)
pg=$(realpath -e -- "$pg")
start_attempted=0
cleanup() {
    local status=$? stopped=0 state=0
    trap - EXIT
    trap '' INT TERM HUP
    if ((start_attempted)); then
        timeout --kill-after=5 35 pg_ctl -D "$pg/data" -m fast -w -t 30 stop >"$pg/stop.log" 2>&1 ||
            stopped=$?
        timeout --kill-after=2 5 pg_ctl -D "$pg/data" status >>"$pg/stop.log" 2>&1 || state=$?
        # pg_ctl status=3 specifically means no postmaster is running.
        if ((stopped != 0 || state != 3)); then
            echo "Could not confirm PostgreSQL stopped; keeping fixture at $pg" >&2
            tail -c 4000 "$pg/stop.log" >&2 || true
            ((status != 0)) || status=1
            exit "$status"
        fi
    fi
    rm -rf -- "$pg" || { ((status != 0)) || status=1; }
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP
export PGPASSWORD
PGPASSWORD=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
(umask 077; printf '%s\n' "$PGPASSWORD" >"$pg/password")
initdb -D "$pg/data" -U "$role" --auth=scram-sha-256 --pwfile="$pg/password" --no-locale -E UTF8 >/dev/null
rm -- "$pg/password"
# Pick a free loopback port immediately before starting PostgreSQL. Each builder
# job also has its own private /tmp, so sockets and temporary data cannot collide.
port=${PG_PORT:-$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')}
[[ $port =~ ^[1-9][0-9]*$ && ${#port} -le 5 && $port -le 65535 ]] || { echo 'Invalid PostgreSQL port.' >&2; exit 2; }
export GITSERV_TEST_POSTGRES_DATA="$pg/data"
[[ $ARM == default || $ARM == off ]]
jit_option=
if [[ $ARM == off ]]; then jit_option=" -c jit=off"; fi
export GITSERV_TEST_POSTGRES_OPTIONS="-h 127.0.0.1 -p $port -k $pg -c max_connections=$connections -c max_locks_per_transaction=512 -c shared_preload_libraries=pg_stat_statements,auto_explain -c logging_collector=on -c log_destination=jsonlog -c log_filename=shape.log -c log_rotation_size=0 -c log_rotation_age=0 -c log_parameter_max_length=0 -c auto_explain.log_min_duration=0 -c auto_explain.log_analyze=on -c auto_explain.log_timing=off -c auto_explain.log_format=text -c pg_stat_statements.track_planning=on -c pg_stat_statements.track=top -c pg_stat_statements.save=off$jit_option"
start_attempted=1
timeout --kill-after=5 65 pg_ctl -D "$pg/data" -l "${CODEYARD_STOCK_POSTGRES_LOG:-$pg/log}" -w -t 60 \
    -o "$GITSERV_TEST_POSTGRES_OPTIONS" start >/dev/null
# Create via the private socket before publishing or using the TCP URL.
(
    for variable in ${!PG@}; do
        [[ $variable == PGPASSWORD ]] || unset "$variable"
    done
    PGCONNECT_TIMEOUT=5 timeout --kill-after=2 20 createdb -w -h "$pg" -p "$port" -U "$role" \
        --maintenance-db=postgres gitserv_test
)
export GITSERV_TEST_DATABASE_URL="postgres://$role:$PGPASSWORD@127.0.0.1:$port/gitserv_test"
GITSERV_TEST_POSTGRES_MARKER=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
export GITSERV_TEST_POSTGRES_MARKER
(umask 077; OWNED_PG_URL=$GITSERV_TEST_DATABASE_URL python3 -I "$scripts/owned-postgres.py" register "$(command -v psql)")
"$@"
