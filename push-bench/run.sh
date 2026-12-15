#!/usr/bin/env bash
set -euo pipefail
umask 077
[[ $EUID != 0 && $ENGINE =~ ^(sqlite|postgres)$ && $LAYOUT =~ ^(isolated|branches)$ ]]
[[ $BUILD =~ ^(codeyard|probe|gitea|workflows)$ ]]
assets=next
if [[ $BUILD == probe ]]; then assets=probe; fi
export out="$PWD/results/$BUILD-$ENGINE"
mkdir -p results
mkdir "$out"
work=$(mktemp -d /tmp/cy-rates.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
ulimit -c 0
ulimit -f 1048576
export RUST_TEST_THREADS=2 RUST_MIN_STACK=33554432
export CY_SERVER CY_CLIENT
CY_SERVER=$(python3 -I -c 'import os; print(",".join(map(str,sorted(os.sched_getaffinity(0)))))')
CY_CLIENT=$CY_SERVER
{
    echo "$GITHUB_SHA $GITHUB_RUN_ID $GITHUB_RUN_ATTEMPT $ENGINE $LAYOUT $BUILD"
    date -u
    lscpu
    taskset -pc $$
    free -h
    df -h /tmp
    "$GITEA_BIN" --version
    google-chrome --version
    git --version
    python3 --version
    cat /proc/pressure/{cpu,io}
    for f in /sys/fs/cgroup/{cpu.max,memory.max}; do
        if [[ -r $f ]]; then echo "$f: $(cat "$f")"; fi
    done
} | tee "$out/host.txt"
[[ $(nproc) == 4 ]]
sha256sum --strict -c inputs.sha256
gzip -dc "$assets/codeyard.gz" > "$work/codeyard"
tar xzf probe/runtime.tar.gz -C "$work"
chmod 0500 "$work/codeyard" "$work/act"
cp "$assets/runtime.sha256" inputs.sha256 "$out/"
(cd "$work"; sha256sum --strict -c "$out/runtime.sha256")
export CI_ACT_BINARY="$work/act" WEBUI_DIST="$work/webui" bin="$work/codeyard"
code=0
if [[ $ENGINE == postgres ]]; then
    [[ $PG_MAJOR == 19 ]]
    PG_BIN="/usr/lib/postgresql/$PG_MAJOR/bin"
    export PG_BIN
    "$PG_BIN/postgres" --version | tee -a "$out/host.txt"
    TMPDIR=/tmp bash scripts/builder-test.sh env TMPDIR="$work" bash sweep.sh || code=$?
else
    TMPDIR="$work" bash sweep.sh || code=$?
fi
(cd "$work"; sha256sum --strict -c "$out/runtime.sha256")
(cd "$out"; sha256sum -- *.json *.txt *.tsv inputs.sha256 runtime.sha256 > receipt.sha256)
exit "$code"
