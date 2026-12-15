#!/usr/bin/env python3
"""Measure real pushes and concurrent API traffic on a disposable Codeyard fixture."""

import argparse
import http.client
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from http.cookiejar import CookieJar
import itertools
import json
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import struct
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


# -I excludes the script directory; add only this checkout's fixture modules.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
from fixture_clients import NoRedirect, git_environment, local_opener
from fixture_postgres import (IDENTITY_SQL, Postgres, PostgresFixtureError, disposable_database,
                              owned_postgres)
from fixture_process import command


class BenchError(Exception):
    pass


AUTHOR = ("Benchmark", "bench@example.test")
GIT_ENV = dict(git_environment(AUTHOR), LC_ALL="C")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
PAGE_MODEL = "application/vnd.codeyard.page+json"


def classify(code, output):
    if code is None:
        return "timeout"
    if code == 0:
        return "ok"
    match = re.search(r"(?:returned error: |HTTP/[0-9.]+ )([1-5][0-9]{2})\b", output)
    if match:
        return "HTTP " + match[1]
    if "[rejected]" in output and ("non-fast-forward" in output or "fetch first" in output):
        return "non-fast-forward"
    if "cannot lock ref" in output or "stale info" in output:
        return "ref conflict"
    if "Post-receive queue is full" in output:
        return "post-receive queue full"
    if "Repository publication busy" in output:
        return "repository publication busy"
    if re.search(r"(sessions? busy|too many|retry later|queue is full|capacity)", output, re.I):
        return "busy"
    if "Authentication failed" in output or "could not read Username" in output:
        return "HTTP authentication"
    if "Permission denied" in output or "Host key verification failed" in output:
        return "SSH authentication/host key"
    if re.search(r"(?:Connection (?:closed|reset) by|kex_exchange_identification:)", output):
        return "connection closed/reset"
    if "[remote rejected]" in output or "pre-receive hook declined" in output:
        return "remote rejected"
    return f"git exit {code}"


def git(*args, env=GIT_ENV, timeout=40):
    code, output = command(["git", *args], env=env, timeout=timeout)
    return classify(code, output)


def require(status, operation):
    if status != "ok":
        raise BenchError(f"{operation}: {status}")


def request(opener, base, path, *, method="GET", data=None, headers=None, expected=(200,)):
    req = urllib.request.Request(base + path, data=data, headers=headers or {}, method=method)
    try:
        response = opener.open(req, timeout=30)
    except urllib.error.HTTPError as error:
        response = error
    except urllib.error.URLError as error:
        raise BenchError(f"{method} {path}: {type(error.reason).__name__}") from None
    with response:
        if response.code not in expected:
            raise BenchError(f"{method} {path}: HTTP {response.code}; expected {expected}")
        body = response.read(2**21 + 1)
        if len(body) > 2**21:
            raise BenchError(f"{method} {path}: response too large")
        return response.code, body.decode("utf-8", errors="replace")


def form(opener, base, page, action, fields, status):
    # The page model supplies the same CSRF token as SSR without a browser bundle.
    _, body = request(opener, base, page, headers={"Accept": PAGE_MODEL})
    try:
        csrf = json.loads(body)["chrome"]["csrf_token"]
    except (ValueError, KeyError, TypeError):
        raise BenchError(f"{page}: invalid Codeyard page model") from None
    if not isinstance(csrf, str) or not re.fullmatch(r"[0-9a-f]{64}", csrf):
        raise BenchError(f"{page}: no CSRF token in the page model")
    return request(opener, base, action, method="POST", expected=(status,),
                   data=urllib.parse.urlencode(dict(fields, csrf_token=csrf)).encode(),
                   headers={"Content-Type": "application/x-www-form-urlencoded",
                            "Accept": PAGE_MODEL, "Origin": base})[1]


@dataclass
class Account:
    name: str
    token: str
    key: Path | None
    local: bool = False

    def rest(self, base, method, path, data=None, expected=(200,)):
        opener = local_opener() if self.local else urllib.request.build_opener(NoRedirect())
        status, body = request(
            opener, base, "/api/v3" + path, method=method, expected=expected,
            data=json.dumps(data).encode() if data is not None else None,
            headers={"Authorization": "Bearer " + self.token, "Accept": "application/json",
                     "Content-Type": "application/json"},
        )
        return status, json.loads(body) if body else None

    def git_env(self, transport, known_hosts):
        auth = (self.name, self.token) if transport == "http" else None
        env = dict(git_environment(AUTHOR, authorization=auth, local=self.local), LC_ALL="C")
        if transport != "http":
            env["GIT_SSH_COMMAND"] = shlex.join([
                "ssh", "-F", os.devnull, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                "-o", "IdentityAgent=none", "-o", "ConnectTimeout=10", "-o",
                "StrictHostKeyChecking=yes" if known_hosts[1] else "StrictHostKeyChecking=accept-new",
                "-o", f"UserKnownHostsFile={known_hosts[0]}", "-i", str(self.key),
            ])
        return env


def local_account(base, name, first, key, *, admin_secret=None):
    jar = CookieJar()
    opener = local_opener(urllib.request.HTTPCookieProcessor(jar))
    password = secrets.token_hex(24)
    fields = dict(username=name, email=f"{name}@example.test", password=password,
                  confirm_password=password)
    page = "/setup" if first else "/register"
    if first:
        fields["node_mode"] = "public"
        if admin_secret:
            fields["admin_secret"] = admin_secret
    form(opener, base, page, page, fields, 303)
    body = form(opener, base, "/settings?tab=tokens", "/settings/tokens",
                dict(name="push throughput benchmark", scope="write", expiry="never"), 200)
    try:
        token = json.loads(body)["page"]["model"]["Settings"]["model"]["new_token"]
    except (ValueError, KeyError, TypeError):
        raise BenchError("invalid settings page model from token creation") from None
    if not isinstance(token, str) or not re.fullmatch(r"cy_pat_(?:[0-9]{1,5}_)?[0-9a-f]{64}", token):
        raise BenchError("token form did not return a write token")
    if key:
        code, _ = command(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key])
        require(classify(code, ""), "create benchmark SSH key")
        form(opener, base, "/settings?tab=keys", "/settings/keys",
             dict(name="push throughput benchmark", public_key=key.with_suffix(".pub").read_text().strip()), 303)
    user = Account(name, token, key, local=True)
    user.cookies = list(jar)
    return user


def ports():
    with socket.socket() as http, socket.socket() as ssh:
        http.bind(("127.0.0.1", 0))
        ssh.bind(("127.0.0.1", 0))
        return http.getsockname()[1], ssh.getsockname()[1]


def trace_wrapper(work, wall, process_profile, git_usage_library, sampler_env, *,
                  shell=None, real_git=None, trace_dir=None):
    """Forward diagnostics after the hardened Git launcher has cleared the environment."""
    wrapper = work / "git"
    shell = shell or shutil.which("sh")
    real_git = real_git or shutil.which("git")
    trace_dir = trace_dir or work
    if not shell or not real_git:
        raise BenchError("profiling needs sh and git on PATH")
    # Wall stages share Git's timeline; the sweep does not enable Git Trace2.
    if wall:
        trace = shlex.quote(str(trace_dir / "git-trace.jsonl"))
        profile = f"GIT_TRACE2_EVENT={trace} GIT_TRACE2_EVENT_BRIEF=0"
    else:
        cpu = work / "hook-cpu.jsonl"
        cpu.touch(mode=0o600)
        profile = f"CODEYARD_HOOK_CPU={shlex.quote(str(cpu))}"
    process_env = ""
    if process_profile:
        trace = shlex.quote(str(trace_dir / "git-trace.jsonl"))
        process_env += f"export GIT_TRACE2_EVENT={trace} GIT_TRACE2_EVENT_BRIEF=1\n"
    child_env = dict(sampler_env)
    if git_usage_library:
        preload = [child_env["LD_PRELOAD"]] if "LD_PRELOAD" in child_env else []
        preload.append(str(git_usage_library.resolve()))
        child_env.update(LD_PRELOAD=":".join(preload), CODEYARD_BENCH_GIT_USAGE=str(work / "git-usage.txt"))
    for key, value in child_env.items():
        process_env += f"export {key}={shlex.quote(value)}\n"
    wrapper.write_text(f"#!{shell}\n{process_env}receive=\nfor arg do\n"
                       '    case "$arg" in\n'
                       f"        --advertise-refs) exec {shlex.quote(real_git)} \"$@\" ;;\n"
                       "        receive-pack) receive=1 ;;\n"
                       "    esac\ndone\n"
                       'if [ "$receive" ]; then\n'
                       f"    export {profile} CODEYARD_HOOK_PROFILE={'1' if wall else 'cpu'}\n"
                       f"fi\nexec {shlex.quote(real_git)} \"$@\"\n")
    wrapper.chmod(0o700)


@contextmanager
def serving(args, work, url, output, *, read_wait_ms=None):
    if not args.binary:
        yield args.url.rstrip("/"), args.ssh_base, None
        return
    http_port, ssh_port = ports()
    base, ssh = f"http://127.0.0.1:{http_port}", f"ssh://git@127.0.0.1:{ssh_port}"
    env = {k: os.environ[k] for k in ("PATH", "LANG", "TZ") if k in os.environ}
    # The server runs in a fresh directory, outside the checkout or release.
    webui = args.binary.resolve().parent / "webui"
    if not webui.is_dir():
        webui = Path(__file__).resolve().parents[1] / "dist/webui"
    env["WEBUI_DIST"] = str(Path(os.environ.get("WEBUI_DIST", webui)).resolve())
    if not Path(env["WEBUI_DIST"]).is_dir():
        raise BenchError("set WEBUI_DIST to the browser bundle matching --binary")
    env.update(HOME=str(work), GITSERV_STATE_DIR=str(work / "state"), REPOS_PATH=str(work / "repos"),
               GITSERV_NODE_ROLES="server", HTTP_ADDR=f"127.0.0.1:{http_port}",
               SSH_ADDR=f"127.0.0.1:{ssh_port}", HOST_KEY_PATH=str(work / "host-key"),
               SSH_MODE="builtin", PUBLIC_URL=base, PUBLIC_HTTP_CLONE_BASE=base,
               PUBLIC_SSH_CLONE_BASE=ssh, COOKIE_SECURE="false", CI_EXECUTION_MODE="local",
               CI_TRUSTED_ACTOR_IDS="1,2,3,4", CI_LOCAL_RUNNER="false",
               SECRETS_MASTER_KEY=secrets.token_hex(32), RUST_LOG="warn,codeyard_git_storage::repositories::post_receive::worker=info,codeyard_git_storage::repositories::post_receive::settings=debug", NO_COLOR="1")
    if url:
        if "?" in url:
            raise BenchError("fixture URL already contains options")
        env["DATABASE_URL"] = url
    for key, value in (("GIT_RECEIVE_LIMIT", args.receive_slots),
                       ("POST_RECEIVE_WORKERS", args.replay_workers),
                       ("DATABASE_POOL_SIZE", args.postgres_pool)):
        if value is not None:
            env[key] = str(value)
    if read_wait_ms is not None:
        assert type(read_wait_ms) is int and read_wait_ms in (0, 500)
        env["POST_RECEIVE_READ_WAIT_MS"] = str(read_wait_ms)
    if not url and os.environ.get("BUILD") == "writer-diagnostics":
        env["RUST_LOG"] += ",sqlite_writer_wait=debug"
    if os.environ.get("SUITE") == "profile":
        env["RUST_LOG"] += ",receive_perf=debug"
    if args.count_db_io and not url:
        counter = work / "db-io.bin"
        counter.write_bytes(bytes(24))
        env.update(LD_PRELOAD=str(args.sqlite_io_library.resolve()),
                   CODEYARD_BENCH_IO_COUNTERS=str(counter),
                   RUST_LOG="warn,sqlite_writer_wait=debug")
    env["RUST_LOG"] += ",browse_outcome=info"
    if args.count_statements:
        env["RUST_LOG"] += ",sqlx::query=debug"
    sampler_env = {}
    if args.cpu_sampler:
        sampler_env = dict(LD_PRELOAD=str(args.cpu_sampler.resolve()),
                           CODEYARD_BENCH_CPU_SAMPLES=str(work / "cpu-samples.bin"),
                           CODEYARD_BENCH_CPU_IMAGES=str(work / "cpu-images.txt"))
        env.update(sampler_env)
    if args.profile or args.cpu_breakdown or args.process_profile:
        trace_wrapper(work, args.profile, args.process_profile, args.git_usage_library, sampler_env)
        env["PATH"] = f"{work}:{env['PATH']}"
    if args.profile:
        env.update(CODEYARD_TRACE_SPANS="1",
                   RUST_LOG=env["RUST_LOG"]
                   + ",receive_perf=debug,codeyard_git_storage::repositories::git_sessions::hooks=debug")
    (work / ".env").touch()
    state = work / "state"
    tools = state / "bin"
    tools.mkdir(mode=0o700, parents=True)
    (state / "repos").mkdir(mode=0o700)
    for name, source in (("codeyard", args.binary), ("git", Path(shutil.which("git")).resolve()),
                         ("act", Path(os.environ["CI_ACT_BINARY"]))):
        dest = tools / name
        shutil.copyfile(source, dest)
        dest.chmod(0o500)
        subprocess.run(["cmp", "-s", source, dest], check=True, timeout=30)
    env.update(WEBUI_DIST=os.environ["WEBUI_DIST"], CI_ACT_BINARY=str(tools / "act"),
               PATH=f"{tools}:{env['PATH']}", REPOS_PATH=str(state / "repos"),
               HOST_KEY_PATH=str(state / "host-key"))
    command_line = [tools / "codeyard", "serve"]
    pidfile = work / "server.pid"
    if args.perf_event:
        # Run under perf rather than attaching across the builder's process
        # boundary. Keep the real server PID for tree accounting and shutdown.
        command_line = [
            "perf", "record", "-e", args.perf_event, "-F", "199", "--call-graph", "dwarf,4096",
            "--clockid", "monotonic", "-o", output / "server-perf.data", "--",
            shutil.which("sh"), "-c", 'echo "$$" >"$1"; shift; exec "$@"',
            "sh", pidfile, *command_line,
        ]
    with (work / "server.log").open("wb") as log:
        server = subprocess.Popen(command_line, cwd=work, env=env,
                                  stdout=log, stderr=log, start_new_session=True)
        try:
            opener = local_opener()
            ready_by = time.monotonic() + 90
            last = "no-response"
            status = 0
            reasons = {"browser bundle unavailable", "database unavailable",
                       "node is draining or unavailable", "readiness deadline exceeded",
                       "repository storage unavailable", "repository storage not writable",
                       "repository storage check busy", "storage free space unavailable",
                       "storage free space below minimum"}
            while time.monotonic() < ready_by and server.poll() is None:
                try:
                    try:
                        response = opener.open(base + "/ready", timeout=5)
                    except urllib.error.HTTPError as error:
                        response = error
                    with response:
                        status = response.code
                        body = json.loads(response.read(512))
                        label = body.get("status") if isinstance(body, dict) else None
                        if status == 200 and label == "ready":
                            (output / "probe").write_text("ready\n")
                            break
                        last = label if isinstance(label, str) and label in reasons else "unknown-status"
                except (OSError, urllib.error.URLError, ValueError, http.client.HTTPException, RecursionError):
                    pass
                time.sleep(0.25)
            else:
                hint = "unknown"
                try:
                    with (work / "server.log").open("rb") as source:
                        source.seek(max(0, os.fstat(source.fileno()).st_size - 8192))
                        tail = source.read(8192).lower()
                    for needle, category in ((b"hydration bundle", "webui"), (b"address already in use", "bind"),
                                             (b"permission denied", "permission"), (b"no space left", "space"),
                                             (b"host key", "host-key"), (b"state directory", "state"),
                                             (b"database", "database"), (b"panicked", "panic")):
                        if needle in tail:
                            hint = category
                            break
                except OSError:
                    pass
                (output / "probe").write_text(
                    f"not-ready http={status} reason={last} exit={server.poll()} hint={hint}\n")
                raise BenchError("local server did not become ready")
            pid = int(pidfile.read_text()) if args.perf_event else server.pid
            yield base, ssh, pid
        finally:
            if server.poll() is None:
                try:
                    if args.perf_event and pidfile.is_file():
                        os.kill(int(pidfile.read_text()), signal.SIGTERM)
                    else:
                        server.terminate()
                except ProcessLookupError:
                    pass
                try:
                    server.wait(timeout=90)
                except subprocess.TimeoutExpired:
                    os.killpg(server.pid, signal.SIGKILL)
                    server.wait()


PENDING_PUSH = "state IN ('prepared','ready','staged','profiles')"


def queue_query(age_ms):
    return (
        """WITH local_state AS MATERIALIZED (
    SELECT d.repo_id IS NOT NULL AS dirty,
           s.repo_id IS NULL OR s.branch<>r.default_branch
             OR s.contribution_version<>r.contribution_version
             OR s.write_version<>r.write_version
             OR t.sha IS NULL OR t.branch<>r.default_branch
             OR s.tip IS DISTINCT FROM t.sha AS stale
    FROM repositories r
    LEFT JOIN repository_default_tips t ON t.repo_id=r.id
    LEFT JOIN search_snapshots s ON s.repo_id=r.id
    LEFT JOIN search_dirty d ON d.repo_id=r.id
    WHERE NOT r.is_stub AND NOT r.is_gist
    LIMIT 2049
) """
        f"SELECT count(*) FILTER (WHERE {PENDING_PUSH}), COALESCE({age_ms},0), "
        "count(*) FILTER (WHERE state='dead'), "
        "(SELECT count(*) FROM repository_writes WHERE finished=0), "
        "(SELECT count(*) FROM local_state), "
        "(SELECT count(*) FROM local_state WHERE dirty), "
        "(SELECT count(*) FROM local_state WHERE stale), "
        "(SELECT count(*) FROM notification_fanout WHERE state='pending' AND event_kind='dependency_tip'), "
        "(SELECT count(*) FROM notification_fanout WHERE state='pending' AND event_kind IS DISTINCT FROM 'dependency_tip'), "
        "(SELECT count(*) FROM notification_fanout WHERE state='dead') FROM post_receive_pushes "
        f"WHERE {PENDING_PUSH} OR state='dead'"
    )


OLDEST_PENDING = f"(min(created_at) FILTER (WHERE {PENDING_PUSH}))"
POSTGRES_QUEUE = queue_query(f"(EXTRACT(EPOCH FROM clock_timestamp()-{OLDEST_PENDING})*1000)::bigint")
# Capture the exact stage split in the same snapshot as the queue length.
# The final three counters are overlapping subsets of pending work.
QUEUE_BREAKDOWN = [
    "state='prepared'", "state='staged'",
    "state='ready' AND substr(id,1,13)<>'search-index:'",
    "state='ready' AND substr(id,1,13)='search-index:'", "state='profiles'",
    "lease_until > statement_timestamp()", "next_attempt_at > statement_timestamp()",
    "attempts > 1",
]
POSTGRES_QUEUE = POSTGRES_QUEUE.replace(
    " FROM post_receive_pushes",
    "".join(f", count(*) FILTER (WHERE {PENDING_PUSH} AND ({condition}))"
            for condition in QUEUE_BREAKDOWN) + " FROM post_receive_pushes",
)
SQLITE_QUEUE = queue_query(f"CAST((julianday('now')-julianday({OLDEST_PENDING}))*86400000 AS INTEGER)")


def queue_sample(query):
    """Use integral milliseconds on both engines and retry short-lived sampler failures."""
    failure = None
    for attempt in range(3):
        try:
            code, output = query()
        except subprocess.TimeoutExpired:
            code, output = None, ""
        match = re.fullmatch(r"(\d+)\|(-?\d+)\|(\d+)", output.strip()) if code == 0 else None
        if match:
            return int(match[1]), max(0, int(match[2])) / 1000, int(match[3])
        failure = ("timeout" if code is None else f"exit {code}" if code
                   else "invalid result")
        if attempt < 2:
            time.sleep(0.25 * (attempt + 1))
    raise BenchError(f"could not sample push queue: {failure} after 3 attempts")


def plan_query(pg,*sql):
    status, value=pg.query("SET statement_timeout='10s'",*sql,timeout=20)
    if status != 0:
        raise BenchError("plan counter error")
    return value.strip()


def storage_counts(io, pid):
    # Each server is a fresh owned process. Linux accounts reaped children
    # here too, so these bytes include Git, not just database traffic.
    proc = {}
    for line in Path(f"/proc/{pid}/io").read_text().splitlines():
        key, value = line.split(": ")
        if key in ("read_bytes", "write_bytes", "wchar", "cancelled_write_bytes"):
            proc[key] = int(value)
    stats = {"service_io": proc}
    if io.url:
        stats["postgres"] = json.loads(plan_query(io.pg, """
          SELECT json_build_object(
              'wal', pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'0/0'),
              'blocks_read', blks_read, 'blocks_hit', blks_hit, 'temp_bytes', temp_bytes,
              'commits', xact_commit, 'rollbacks', xact_rollback,
              'changes', (SELECT json_object_agg(relname, json_build_array(
                 n_tup_ins, n_tup_upd, n_tup_hot_upd, n_tup_del, n_dead_tup))
                FROM pg_stat_user_tables WHERE n_tup_ins+n_tup_upd+n_tup_del>0))
            FROM pg_stat_database WHERE datname=current_database()"""))
    else:
        db = io.counter.parent / "state" / "gitserv.db"
        stats["sqlite"] = {}
        for suffix in ("", "-wal", "-shm"):
            try:
                stats["sqlite"][suffix or "main"] = Path(str(db)+suffix).stat().st_size
            except FileNotFoundError:
                stats["sqlite"][suffix] = 0
    return stats


def footprints(io):
    # Outside all timed windows: avoid warming relation pages before the run.
    if io.url:
        return json.loads(plan_query(io.pg, """
          SELECT json_object_agg(relname,json_build_array(
            pg_table_size(relid),pg_indexes_size(relid),n_live_tup,n_dead_tup))
          FROM pg_stat_user_tables"""))
    uri = (io.counter.parent / "state" / "gitserv.db").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
        if not conn.execute("SELECT sqlite_compileoption_used('ENABLE_DBSTAT_VTAB')").fetchone()[0]:
            return {"dbstat": "unavailable"}
        return {name: [tables, indexes] for name, tables, indexes in conn.execute("""
            SELECT s.tbl_name, sum(CASE WHEN s.type='table' THEN d.pgsize ELSE 0 END),
                   sum(CASE WHEN s.type='index' THEN d.pgsize ELSE 0 END)
            FROM dbstat d JOIN sqlite_schema s ON s.name=d.name GROUP BY s.tbl_name""")}


class DatabaseIo:
    def __init__(self, work, url):
        self.counter = work / "db-io.bin"
        self.server_log = work / "server.log"
        self.url = url
        if url:
            self.pg = Postgres(url)
            self.pgdata, self.postmaster, self.identity = owned_postgres(self.pg, url)

    def snapshot(self):
        if not self.url:
            return (*struct.unpack("=QQQ", self.counter.read_bytes()),
                    self.server_log.stat().st_size)
        status, output = self.pg.query(
            IDENTITY_SQL,
            "SELECT pg_current_wal_flush_lsn(), COALESCE(sum(fsyncs),0) FROM pg_stat_io",
        )
        identity, _, result = output.strip().partition("\n")
        if (status != 0 or tuple(identity.split("|")) != self.identity
                or not re.fullmatch(r"[0-9A-F]+/[0-9A-F]+\|[0-9]+", result)):
            raise BenchError("could not sample PostgreSQL I/O on the verified cluster")
        lsn, syncs = result.split("|")
        return lsn, int(syncs), None, None

    def pending(self, *, sqlite_snapshot=None):
        if not self.url:
            uri = (self.counter.parent / "state" / "gitserv.db").as_uri() + "?mode=ro"
            def query():
                with closing(sqlite3.connect(uri, uri=True, timeout=1)) as connection:
                    try:
                        if sqlite_snapshot is not None:
                            connection.execute("BEGIN")
                        count, age, dead, *inventory = connection.execute(SQLITE_QUEUE).fetchone()
                        self.index, self.fanout = inventory[:4], inventory[4:]
                        if sqlite_snapshot is not None:
                            sqlite_snapshot(connection, count + dead)
                    except sqlite3.OperationalError:
                        return 1, ""
                    return 0, f"{count}|{age}|{dead}"
        else:
            def query():
                code, output = self.pg.query(POSTGRES_QUEUE, timeout=10)
                fields = output.strip().split("|")
                if code or len(fields) != 10 + len(QUEUE_BREAKDOWN):
                    return 1, ""
                if not all(re.fullmatch(r"[0-9]+", value) for value in fields[3:]):
                    return 1, ""
                self.index = list(map(int, fields[3:7]))
                self.fanout = list(map(int, fields[7:10]))
                self.queue_counts = list(map(int, fields[10:]))
                if str(sum(self.queue_counts[:5])) != fields[0]:
                    return 1, ""
                return 0, "|".join(fields[:3])
        result = queue_sample(query)
        if self.index[1] != 9 or not all(type(v) is int and 0 <= v <= 9 for v in self.index):
            raise BenchError("unexpected repository inventory")
        tips, ordinary, failed = self.fanout
        if not (0 <= tips <= 9 and 0 <= ordinary <= 10000 and failed >= 0):
            raise BenchError("invalid notification inventory")
        return result

    def unfinished(self):
        return self.index != [0, 9, 0, 0] or any(self.fanout[:2])

    def difference(self, before, after):
        start, old_syncs, old_wait, log_start = before
        end, new_syncs, new_wait, log_end = after
        admission = None
        if not self.url:
            commits = end - start
            with self.server_log.open("rb") as log:
                log.seek(log_start)
                messages = log.read(log_end - log_start)
            waits = re.findall(rb"sqlite_writer_wait: .*?\bus=(\d+)\b", messages)
            admission = sum(map(int, waits)) if waits else None
        elif start == end:
            commits = 0
        else:
            status, output = command(["pg_waldump", "-p", self.pgdata, "-s", start, "-e", end,
                                      "-r", "Transaction", "--stats=record"])
            if status:
                raise BenchError("could not count PostgreSQL write commits in WAL")
            commits = sum(map(int, re.findall(r"(?m)^\s*Transaction/COMMIT(?:_PREPARED)?\s+(\d+)\b",
                                               output)))
            if commits == 0:
                raise BenchError("no PostgreSQL write commits found in WAL")
        busy = new_wait - old_wait if self.url is None else None
        return commits, new_syncs - old_syncs, busy, admission


def proc_tree(root):
    """Root + current descendants: own and waited-child CPU ticks, resident pages."""
    todo = [root]
    visited = set()
    ticks = pages = own = 0
    while todo:
        pid = todo.pop()
        if pid in visited:
            continue
        visited.add(pid)
        folder = Path(f"/proc/{pid}")
        try:
            stat = (folder / "stat").read_text().rsplit(")", 1)[1].split()
            process = int(stat[11]) + int(stat[12])
            if pid == root:
                own = process
            ticks += process + int(stat[13]) + int(stat[14])
            pages += max(0, int(stat[21]))
            for task in (folder / "task").iterdir():
                try:
                    todo.extend(map(int, (task / "children").read_text().split()))
                except FileNotFoundError:
                    pass
        except (FileNotFoundError, ProcessLookupError):
            continue
    return ticks, pages, own


def hook_cpu(path, offset, after):
    if not path.is_file():
        return None
    micros = Counter()
    with path.open() as f:
        f.seek(offset)
        for line in f:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("event") == "codeyard_hook_cpu" and event["start_us"] <= after:
                micros[event["stage"]] += event["cpu_us"]
    return {stage: value / 1e6 for stage, value in micros.items()} if micros else None


def seed_project(path):
    # A small project with several hundred tracked files and path-filtered CI.
    import hashlib
    for folder in ("docs", "src"):
        (path / folder).mkdir()
        for i in range(128):
            (path / folder / f"part{i}.txt").write_text("".join(
                hashlib.sha256(f"{folder}/{i}/{n}".encode()).hexdigest() + "\n" for n in range(64)))
    seed_workflow(path)


def seed_workflow(path):
    workflows = path / ".github/workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / "ci.yml").write_text("""name: Build
on:
  push:
    paths: ['src/**']
jobs:
  build:
    runs-on: [self-hosted, linux, team-build]
    steps:
      - run: echo "Building $GITHUB_SHA"
""")


def edit_project(path, row, index, serial):
    # Repeated code and documentation edits. One in four pushes should dispatch CI.
    import hashlib
    folder = "src" if serial % 4 == 0 else "docs"
    for offset in range((1, 3, 8, 2)[serial % 4]):
        file = path / folder / f"part{(serial + index * 17 + offset) % 128}.txt"
        data = hashlib.shake_256(f"{row}:{index}:{serial}:{offset}".encode()).hexdigest(2048)
        file.write_text("\n".join(data[i:i+64] for i in range(0, len(data), 64)) + "\n")


def writer_events(messages, cuts):
    # Only timing aggregates. Shared label covers direct queue writers and
    # batched unit admission. BEGIN and COMMIT timings cover group writes only.
    assert 0 <= cuts[0] <= cuts[1] <= cuts[2] <= len(messages)
    phases = ("active", "tail", "drain")
    keys = ("admission", "begin", "commit")
    groups = {phase: {key: [] for key in keys} for phase in phases}
    duration = re.compile(rb"SQLite (BEGIN IMMEDIATE|COMMIT) elapsed=(\d{1,12}(?:\.\d{1,12})?)(ns|us|\xc2\xb5s|ms|s)")
    scale = {b"ns": 1, b"us": 1000, b"\xc2\xb5s": 1000, b"ms": 1000000, b"s": 1000000000}
    events = 0
    for line in re.finditer(rb"(?m)^.*?sqlite_writer_wait: ([^\n]{1,192})$", messages):
        end = line.end()
        if end <= cuts[0]:
            continue
        phase = "active" if end <= cuts[1] else "tail" if end <= cuts[2] else "drain"
        value = line[1].strip()
        wait = re.fullmatch(rb"us=(\d{1,12})", value)
        if wait:
            key, ns = "admission", int(wait[1]) * 1000
        else:
            elapsed = duration.fullmatch(value)
            if not elapsed:
                raise BenchError("unrecognized writer event")
            key = "begin" if elapsed[1] == b"BEGIN IMMEDIATE" else "commit"
            ns = round(float(elapsed[2]) * scale[elapsed[3]])
        events += 1
        assert events <= 250000 and 0 <= ns <= 120_000_000_000
        groups[phase][key].append(ns)
    assert events == messages[cuts[0]:].count(b"sqlite_writer_wait:")
    assert groups["active"]["admission"]
    def summarize(ns):
        ns.sort()
        return dict(n=len(ns), total_ns=sum(ns), ge50ms=sum(x >= 50_000_000 for x in ns),
                    quantiles_ns=[ns[math.ceil(len(ns)*q)-1] if ns else None for q in (.5, .95, .99, 1.)])
    return {k: {event: summarize(ns) for event, ns in data.items()} for k, data in groups.items()}


REPLAY_STAGES = frozenset("Drain Storage Receipts Slots Objects Commit Scan Accepted Webhooks Activity Registry PullRefresh Dispatch Languages CacheWrite Profiles Creation Other".split())
REPLAY_HEADS = frozenset("none head_lease settings_marker ref_publication_marker head_fences_query settings_pending ref_publication_pending head_reservation_timeout head_reservation_query head_reserved".split())
REPLAY_CAUSES = frozenset("deadlock serialization lock cancel database pool sql store other".split())

def replay_label(tail):
    match = re.fullmatch(
        rb'\s+stage=("?)([A-Za-z]{1,32})\1\s+head=("?)([a-z_]{1,48})\3\s+cause=("?)([a-z_]{1,24})\5\s*',
        tail)
    if match:
        stage, head, cause = (match[k].decode("ascii") for k in (2, 4, 6))
        if stage in REPLAY_STAGES and head in REPLAY_HEADS and cause in REPLAY_CAUSES:
            return f"replay:{stage}:{head}:{cause}"
    return "warn_unclassified"


def refusal_counts(messages):
    # A closed vocabulary only. No log lines, exception text, paths or identifiers.
    counts = Counter()
    kinds = {
        "storage": b"storage node unavailable", "sessions": b"Git sessions busy",
        "large": b"repository response exceeds its limit", "pool": b"PoolTimedOut",
        "locked": b"database is locked", "readonly": b"readonly database",
        "interrupted": b"interrupted", "timeout": b"timed out",
        "elapsed": b"Elapsed(", "statement": b"statement timeout",
        "snapshot": b"snapshot", "deadline": b"deadline",
        "connection": b"connection closed", "busy": b"busy",
    }
    events = {
        "fallback": b"push changed paths unavailable; running ref-matched workflows",
        "api": b"GitHub API dependency unavailable",
        "discussion": b"Discussion write failed",
        "replay": b"post-receive replay failed",
        "search": b"search snapshot replay failed",
        "claim": b"post-receive claim failed",
        "settlement": b"post-receive settlement deferred or dead-lettered",
        "retry": b"post-receive work deferred or dead-lettered",
        "head": b"head_read_refusal",
    }
    reasons = ("head_lease", "settings_marker", "ref_publication_marker", "settings_query",
               "ref_publication_query", "head_fences_query", "settings_pending",
               "ref_publication_pending", "head_reservation_timeout", "head_reservation_query",
               "head_reserved")
    for line in messages.splitlines():
        if b"receive admission wait" in line:
            clean = re.sub(rb"\x1b\[[0-9;]*m", b"", line)
            match = re.search(
                rb"\bDEBUG\s+(?:[a-z_]+:\s+){0,4}receive_perf: receive admission wait"
                rb"\s+us=(\d{1,12})\s+total_us=\d{1,20}\s+total=\d{1,20}\s*$", clean)
            if match:
                counts["wait_samples"] += 1
                counts["wait_us"] += int(match[1])
            else:
                counts["wait_unclassified"] += 1
        event = next((k for k, marker in events.items() if marker in line), None)
        if event is None:
            continue
        if event == "replay":
            clean = re.sub(rb"\x1b\[[0-9;]*m", b"", line)
            # receive_perf=debug enters the worker's #[instrument] span.
            # Keep the module, event and field vocabulary exact in both modes.
            match = re.search(
                rb"\bWARN\s+(?:(replay):\s+)?codeyard_git_storage::repositories::"
                rb"post_receive::worker: post-receive replay failed\b", clean)
            if not match:
                counts["warn_envelope"] += 1
                counts["warn_unclassified"] += 1
                continue
            counts["worker_span" if match[1] else "worker_plain"] += 1
            counts[replay_label(clean[match.end():])] += 1
            continue
        if event == "discussion":
            labels = ("commit_uncertain", "write_deadline", "elapsed", "pool_timeout",
                      "pool_closed", "sqlite_busy", "sqlite_locked", "sqlite_interrupt",
                      "sqlite_other", "pg_lock", "pg_cancel", "pg_conflict", "database_other",
                      "driver_other", "other")
            match = re.search(rb'\breason="?([a-z_]{1,32})"?(?:\s|$)', line)
            reason = next((k for k in labels if match and k.encode() == match[1]), "other")
        elif event == "head":
            reason = next((r for r in reasons if r.encode() in line), "other")
        else:
            reason = next((k for k, marker in kinds.items() if marker in line), "other")
        if event == "api":
            group = next((name for name in ("github_auth", "issues", "repositories", "issue_documents",
                                             "identity", "middleware", "auth", "rate_limit")
                          if name.encode() in line), "other")
            reason += ":" + group
        counts[event + ":" + reason] += 1
    return dict(counts)


def failed_request(exc, index, start):
    # Fixture slot, HTTP status (or fixed exception category) and elapsed ms.
    status = re.search(r"HTTP (\d{3})", str(exc)) if isinstance(exc, BenchError) else None
    return [index, int(status[1]) if status else 0, round(1000 * (time.monotonic() - start), 3)]


def read_traffic(fixture, count, barrier, end):
    samples, errors, failures = [], Counter(), []
    barrier.wait(timeout=30)
    stop = end()
    for i in range(120):
        remaining = stop - time.monotonic()
        if remaining <= 0:
            break
        repo = fixture.repos[i % count] if fixture.args.topology == "isolated" else fixture.repos[0]
        reader = i % count if fixture.args.topology == "isolated" else i
        account = fixture.accounts[reader % len(fixture.accounts)]
        begin = time.monotonic()
        try:
            _, body = account.rest(fixture.base, "GET", f"/repos/{repo}")
            if body["full_name"] != repo or body["private"] is not True:
                errors["wrong repository"] += 1
            else:
                samples.append(time.monotonic() - begin)
        except (BenchError, KeyError, ValueError, OSError, http.client.HTTPException) as exc:
            failures.append(failed_request(exc, reader, begin))
            errors["failed read"] += 1
        time.sleep(max(0, min(stop, begin + .5) - time.monotonic()))
    return dict(ok=len(samples), errors=dict(errors), failures=failures, ms=latency(samples),
                under50=sum(t < .05 for t in samples))


def issue_traffic(fixture, barrier=None, end=None):
    # Under load retain closed-loop writes and independent-user readback.
    # Interleave all three operations before the concurrent workload.
    serial = barrier is None
    steps = ("repository", "create", "detail") if serial else ("create", "detail")
    timings = {k: [] for k in steps}
    errors, issues, seen, failures = Counter(), {}, set(), []
    attempted = {}
    if not serial:
        barrier.wait(timeout=30)
    stop = end() if end else None

    def request(i, step):
        n = i % len(fixture.repos)
        repo = fixture.repos[n]
        account = fixture.accounts[n % len(fixture.accounts)]
        other = fixture.accounts[(n + 1) % len(fixture.accounts)]
        path = f"/repos/{repo}/issues"
        title = f"Review change {i} {secrets.token_hex(8)}"
        data = {"title": title, "body": "Check release notes and the migration guide."}
        try:
            before = time.monotonic()
            if step == "repository":
                _, doc = account.rest(fixture.base, "GET", f"/repos/{repo}")
                elapsed = time.monotonic() - before
                if doc["full_name"] != repo or doc["private"] is not True:
                    raise ValueError("wrong repository")
            elif step == "create":
                attempted[title] = False
                _, issue = account.rest(fixture.base, "POST", path, data, (201,))
                elapsed = time.monotonic() - before
                number = issue["number"]
                if (type(number) is not int or number <= 0 or (repo, number) in seen
                        or issue["user"]["login"] != account.name or issue["title"] != title):
                    raise ValueError("wrong issue")
                attempted[title] = True
                seen.add((repo, number))
                issues[i] = (number, issue["id"], title, data["body"])
            else:
                if i not in issues:
                    errors["detail:skipped_after_create_failure"] += 1
                    return
                number, issue_id, title, body = issues[i]
                _, saved = other.rest(fixture.base, "GET", f"{path}/{number}")
                elapsed = time.monotonic() - before
                if (saved["number"] != number or saved["id"] != issue_id or saved["title"] != title
                        or saved["body"] != body or saved["user"]["login"] != account.name):
                    raise ValueError("issue readback")
            timings[step].append(elapsed)
        except (BenchError, KeyError, ValueError, TypeError, OSError, http.client.HTTPException) as exc:
            status = re.search(r"HTTP (\d{3})", str(exc))
            failures.append([step, *failed_request(exc, n, before)])
            errors[step + ":" + (status[1] if status else type(exc).__name__)] += 1

    for i in range(48 if serial else 60):
        start = time.monotonic()
        if not serial and start >= stop:
            break
        for step in steps:
            request(i, step)
        if not serial:
            time.sleep(max(0, min(stop, start + 1) - time.monotonic()))
    return dict(errors=dict(errors), failures=failures, attempted=attempted, samples={
        k: dict(n=len(v), ms=latency(v), under50=sum(t < .05 for t in v)) for k, v in timings.items()
    })


def run_rows(io, after=None):
    # Database inspection happens outside the timed section. Count jobs admitted
    # to a self-hosted pool, not workflow completions: this fixture has no runner.
    if after is None:
        sql = "SELECT COALESCE(MAX(id),0) FROM ci_runs"
    else:
        assert isinstance(after, int) and after >= 0
        sql = f"""SELECT r.name,u.username,c.head_sha,c.event,c.workflow_path,c.status
                  FROM ci_runs c JOIN repositories r ON r.id=c.repo_id
                  JOIN users u ON u.id=c.triggered_by_id WHERE c.id>{after}
                  ORDER BY c.id LIMIT 501"""
    rows = fixture_rows(io, sql)
    if after is None:
        return int(rows[0][0])
    return rows


def fixture_rows(io, sql):
    if io.url:
        text = plan_query(io.pg, sql)
        rows = [tuple(line.split("|")) for line in text.splitlines()]
    else:
        uri = (io.counter.parent / "state" / "gitserv.db").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
            rows = conn.execute(sql).fetchall()
    assert len(rows) <= 500
    return rows


def reconcile_issues(io, api):
    # Inspect only the fresh disposable database, after timing and queue drain.
    # A 503 is ambiguous: record whether the exact write committed. Never retry it.
    attempts = api.pop("attempted")
    assert len(attempts) <= 60 and sum(attempts.values()) == api["samples"]["create"]["n"]
    assert all(re.fullmatch(r"Review change [0-9]+ [0-9a-f]{16}", k) for k in attempts)
    saved = Counter(r[0] for r in fixture_rows(io, "SELECT title FROM issues ORDER BY id LIMIT 501"))
    counts = Counter()
    for title, success in attempts.items():
        result = "absent" if not saved[title] else "once" if saved[title] == 1 else "duplicate"
        counts[("ack:" if success else "failed:") + result] += 1
    api["writes"] = dict(counts)


class Fixture:
    def __init__(self, args, work, base, ssh, postmaster, account_factory=local_account, workflow=True):
        self.args = args
        self.work = work
        self.base = base
        self.ssh = ssh
        self.postmaster = postmaster
        self.known_hosts = (args.known_hosts or work / "known_hosts", bool(args.known_hosts))
        self.prefix = args.prefix or f"bench-{secrets.token_hex(5)}"
        if args.binary:
            # Keep site administration out of both measurements.
            account_factory(base, "setupbench", True, None)
            self.accounts = [account_factory(base, f"bench{i}", False,
                                           work / f"key-{i}" if "ssh" in args.transport else None)
                             for i in range(args.users)]
        else:
            self.accounts = []
            split_keys = args.ssh_key or [None] * len(args.account)
            for env_name, key in zip(args.account, split_keys):
                account = Account("", read_env(env_name), key)
                _, user = account.rest(base, "GET", "/user")
                account.name = user["login"]
                self.accounts.append(account)
            if len({a.name for a in self.accounts}) != len(self.accounts):
                raise BenchError("supply only one token per benchmark user")
        for user in self.accounts:
            _, info = user.rest(base, "GET", "/user")
            if info["login"] != user.name or info.get("is_admin") or info["id"] not in (2, 3, 4):
                raise BenchError("unexpected disposable actor")
        self.source = work / "seed"
        self.source.mkdir()
        require(git("-C", self.source, "init", "-q", "-b", "main"), "init seed")
        (self.source / "payload").write_text("seed\n")
        seed_project(self.source)
        if not workflow:
            shutil.rmtree(self.source / ".github")
        require(git("-C", self.source, "add", "."), "stage seed")
        require(git("-C", self.source, "commit", "-qm", "Seed"), "commit seed")
        self.read_repo = self.create("read", self.accounts[0])
        # Keep the read fixture at two commits regardless of the number of pushes.
        read_source = work / "read-tip"
        require(git("clone", "-q", self.source, read_source), "clone read seed")
        (read_source / "payload").write_text("next\n")
        require(git("-C", read_source, "commit", "-qam", "Read tip"), "commit read tip")
        require(git("-C", read_source, "push", "--porcelain", self.remote(self.read_repo, "http"),
                    "HEAD:refs/heads/main", env=self.env(self.accounts[0], "http")), "seed read fixture")
        self.repos = [self.create(f"push-{i}", self.accounts[(i + i % 2) % len(self.accounts)])
                      for i in range(args.repositories)]
        if args.topology == "branches":
            repo, account = self.repos[0], self.accounts[0]
            branches = [f"HEAD:refs/heads/client-{i}" for i in range(max(args.clients))]
            for i in range(0, len(branches), 32):
                require(git("-C", self.source, "push", "--porcelain", self.remote(repo, "http"),
                            *branches[i:i+32], env=self.env(account, "http")), "seed client branches")

    def env(self, account, transport):
        return account.git_env(transport, self.known_hosts)

    def remote(self, repo, transport):
        return (self.base if transport == "http" else self.ssh.rstrip("/")) + f"/{repo}.git"

    def create(self, suffix, owner):
        name = f"{self.prefix}-{suffix}"
        owner.rest(self.base, "POST", "/user/repos", {"name": name, "private": True}, (201,))
        repo = f"{owner.name}/{name}"
        for account in self.accounts:
            if account == owner:
                continue
            status, invitation = owner.rest(self.base, "PUT", f"/repos/{repo}/collaborators/{account.name}",
                                            {"permission": "push"}, (201, 204))
            if status == 201:
                account.rest(self.base, "PATCH", f"/user/repository_invitations/{invitation['id']}",
                             expected=(204,))
        require(git("-C", self.source, "push", "--porcelain", self.remote(repo, "http"),
                    "HEAD:refs/heads/main", env=self.env(owner, "http")), f"seed {repo}")
        return repo

    def client(self, folder, index, operation, transport):
        args = self.args
        account = self.accounts[index % len(self.accounts)]
        env = self.env(account, transport)
        branch = f"client-{index}" if args.topology == "branches" else "main"
        repo = self.repos[index if args.topology == "isolated" else 0]
        remote = self.remote(repo if operation == "push" else self.read_repo, transport)
        ref = f"refs/heads/{branch}"
        copies = folder / f"client-{index}"
        if operation == "push":
            status = git("clone", "-q", "--single-branch", "-b", branch, remote, copies,
                         env=env, timeout=args.timeout)
            if status != "ok":
                return None, f"prepare clone: {status}"
        return (copies, remote, ref, env), None


def latency(samples):
    if not samples:
        return [None] * 4
    samples.sort()
    return [samples[math.ceil(len(samples) * p) - 1] * 1000 for p in (0.5, 0.95, 0.99, 1)]


def read_limited(name):
    with open(name, 'rb') as stream:
        text=stream.read(262145)
        if len(text)>262144:
            raise BenchError('oversize accounting input')
        return text.decode('ascii')

def group_dir():
    try:
        line=next(s for s in read_limited('/proc/self/cgroup').splitlines() if s.startswith('0::'))
        parts=Path(line[3:]).parts
        if '..' not in parts and parts[:1]==('/',):
            group=Path('/sys/fs/cgroup',*parts[1:])
            if (group/'cpu.stat').is_file():
                return group
    except (OSError, StopIteration):
        pass

def cg_sample():
    try:
        if (group:=group_dir()) is not None:
            cap=read_limited(group/'cpu.max').split()
            stats=dict(line.split() for line in read_limited(group/'cpu.stat').splitlines())
            return [None if cap[0]=='max' else int(cap[0])/int(cap[1]),
                    int(stats['nr_throttled']),int(stats['throttled_usec'])]
    except (OSError, KeyError):
        pass

def cpu_mask(name):
    return sorted(set(map(int,os.environ[name].split(','))))

def topology():
    try:
        return [[int(read_limited(f'/sys/devices/system/cpu/cpu{i}/topology/{file}'))
                 for file in ('physical_package_id','core_id')] for i in range(os.cpu_count())]
    except OSError:
        return None

def psi(kind):
    # Host-wide pressure is retained for comparison with the cgroup view.
    return [int(line.split('total=')[1]) for line in read_limited('/proc/pressure/'+kind).splitlines()]

def cgroup_psi(kind):
    try:
        group=group_dir()
        if group is None:
            return None
        path=group/(kind+'.pressure')
        if not path.is_file():
            return None
        return [int(line.split('total=')[1]) for line in read_limited(path).splitlines()]
    except OSError:
        return None

def pg_clock(root, servers):
    """Procfs estimate. A process reaped during the walk can disappear from
    both totals. Require a stable, direct-child postmaster tree and waited
    counter. Record even failed brackets; never repair a negative delta."""
    def stat(pid):
        s = read_limited(f"/proc/{pid}/stat").rsplit(")", 1)[1].split()
        return int(s[1]), int(s[19]), int(s[11])+int(s[12]), int(s[13])+int(s[14])

    def members(pid):
        children = read_limited(f"/proc/{pid}/task/{pid}/children").split()
        if len(children) > 1024:
            raise BenchError("too many postmaster children")
        return tuple(sorted(map(int, children)))

    started = time.monotonic()
    attempts = []
    for _ in range(2):
        begin = time.monotonic()
        parent, birth, own, waited = stat(root)
        first = members(root)
        valid = len(first) == len(set(first))
        ticks = own + waited
        outcome = "changed"
        try:
            for pid in first:
                ppid, _, self_ticks, child_ticks = stat(pid)
                if ppid != root or members(pid):
                    valid = False
                    break
                if sorted(os.sched_getaffinity(pid)) != servers:
                    raise BenchError("database descendant placement changed")
                ticks += self_ticks + child_ticks
            last = members(root)
            p2, b2, _, w2 = stat(root)
            if valid and first == last and (parent, birth, waited) == (p2, b2, w2):
                outcome = "stable"
        except (FileNotFoundError, ProcessLookupError):
            outcome = "vanished"
        end = time.monotonic()
        attempts.append([begin, end, outcome])
        if outcome == "stable" or end - started >= .025:
            break
    if outcome != "stable":
        # Retain an unqualified estimate for diagnostics only.
        ticks = proc_tree(root)[0]
    return ticks, dict(source="procfs_estimate", unit="ticks", pid=root,
                       start=birth, attempts=attempts)



def boundary(s):
    return s["app_ticks"], s["pages"], s["own"], s["pg_ticks"]


def observe(pid, pg):
    t=time.monotonic()
    servers=cpu_mask('CY_SERVER')
    clients=cpu_mask('CY_CLIENT')
    if sorted(os.sched_getaffinity(0))!=clients:
        raise BenchError('client placement changed')
    for root in (pid,pg):
        if not root:
            continue
        for entry in Path(f'/proc/{root}/task').iterdir():
            try:
                if sorted(os.sched_getaffinity(int(entry.name)))!=servers:
                    raise BenchError('service placement changed')
            except ProcessLookupError:
                pass
    cpus={}
    for line in read_limited('/proc/stat').splitlines():
        name,*v=line.split()
        if re.fullmatch('cpu[0-9]+',name):
            # guest and guest_nice are already included in user/nice.
            cpus[int(name[3:])]=list(map(int,v[:8]))
    if set(cpus)!=set(range(os.cpu_count())):
        raise BenchError('incomplete CPU clock')
    app,pages,own=proc_tree(pid)
    pg_ticks,clock=pg_clock(pg,servers) if pg else (None,None)
    service=app+(pg_ticks or 0)
    usage=os.times()
    return dict(t=t,cpu=cpus,service=service,app_ticks=app,own=own,
                pages=pages,pg_ticks=pg_ticks,pg_clock=clock,
                client=usage.user+usage.system+usage.children_user+usage.children_system,
                io=psi('io'),run=psi('cpu'),
                io_cgroup=cgroup_psi('io'),run_cgroup=cgroup_psi('cpu'),
                cg=cg_sample(),cost=time.monotonic()-t)


def exact_history(name, accepted, seed, timeout):
    # Compare every parent, down to the pre-window anchor. Stay under command()'s 64 KiB tail.
    expected = [seed, *(oid for oid, _, _ in accepted)]
    tip = "FETCH_HEAD"
    while len(expected) > 1:
        n = min(256, len(expected)-1)
        code, out = command(["git", "-C", name, "rev-list", "--parents",
                             f"--max-count={n}", tip], env=GIT_ENV, timeout=timeout)
        lines = out.splitlines()
        if code != 0 or len(lines) != n:
            return False
        for line in lines:
            oid = expected.pop()
            if line.split() != [oid, *expected[-1:]]:
                return False
        if expected:
            tip = expected[-1]
    return True


def workload(fixture, operation, transport, count, pid, folder, io=None):
    args = fixture.args
    prepared = [fixture.client(folder, i, operation, transport) for i in range(count)]
    clients = [(index, client) for index, (client, _) in enumerate(prepared) if client is not None]
    prepare_errors = Counter(error for _, error in prepared if error is not None)
    histories = [None] * count
    log_cuts = []
    for i, (path, _, _, _) in clients:
        code, anchor = command(["git", "-C", path, "rev-parse", "HEAD"], env=GIT_ENV, timeout=args.timeout)
        assert not code and re.fullmatch("[0-9a-f]{40}", anchor.strip())
        histories[i] = dict(anchor=anchor.strip(), exact=False, tip=None)
    # Every row may start from a commit made by an earlier row. Its first
    # candidate must still change the tree even when both serials are zero.
    row_id = secrets.token_hex(8)
    started = deadline = 0
    baseline_ticks, baseline_pages, baseline_own = (0, 0, 0)
    baseline_pg = None
    samples = []
    rss_peak = 0

    def open_window():
        nonlocal started, deadline, baseline_ticks, baseline_pages, baseline_own, baseline_pg, rss_peak
        baseline = observe(pid, fixture.postmaster)
        baseline_ticks, baseline_pages, baseline_own, baseline_pg = boundary(baseline)
        samples.append(baseline)
        rss_peak = max(rss_peak, baseline_pages * page_size)
        log_cuts.append(traces[0].stat().st_size - offsets[0])
        started = time.monotonic()
        deadline = started + args.seconds

    barrier = threading.Barrier(len(clients) + 3, action=open_window)
    traces = [fixture.work / name for name in ("server.log", "git-trace.jsonl", "git-usage.txt")]
    offsets = [p.stat().st_size if p.is_file() else 0 for p in traces]
    hook_trace = traces[1] if args.profile else fixture.work / "hook-cpu.jsonl"
    hook_offset = hook_trace.stat().st_size if hook_trace.is_file() else 0
    tick_hz, page_size = os.sysconf("SC_CLK_TCK"), os.sysconf("SC_PAGE_SIZE")
    sample_stop = threading.Event()

    def sample():
        nonlocal rss_peak
        while not sample_stop.is_set():
            rss_peak = max(rss_peak, proc_tree(pid)[1] * page_size)
            sample_stop.wait(0.2)

    def client(index, state):
        path, remote, ref, env = state
        values, errors, drained, accepted, late = [], Counter(), Counter(), [], []
        assert sorted(os.sched_getaffinity(0))==cpu_mask("CY_CLIENT")
        barrier.wait()
        for serial in itertools.count():
            if time.monotonic() >= deadline:
                break
            if operation == "push":
                edit_project(path, row_id, index, serial)
                status = git("-C", path, "commit", "-qam", f"Change {serial}", timeout=args.timeout)
                if status != "ok":
                    errors[f"prepare commit: {status}"] += 1
                    break
                argv = ["-C", path, "push", "--porcelain", remote, f"HEAD:{ref}"]
            elif operation == "clone":
                argv = ["clone", "-q", "--bare", remote, path]
            else:
                status = git("clone", "-q", "--bare", "--shared", fixture.source, path, timeout=args.timeout)
                if status != "ok":
                    errors[f"prepare fetch seed: {status}"] += 1
                    break
                argv = ["-C", path, "fetch", "-q", "--no-tags", "--no-write-fetch-head",
                        remote, "refs/heads/main"]
            begin = time.monotonic()
            if begin >= deadline:
                break
            status = git(*argv, env=env, timeout=args.timeout)
            end = time.monotonic()
            if end > deadline:
                drained[status] += 1
                if status == "ok":
                    late.append(end - begin)
            elif status == "ok":
                values.append(end - begin)
            else:
                errors[status] += 1
            if status == "ok" and args.verify_push:
                code, oid = command(["git", "-C", path, "rev-parse", "HEAD"],
                                    env=GIT_ENV, timeout=args.timeout)
                if code or not re.fullmatch(r"[0-9a-f]{40,64}", oid.strip()):
                    raise BenchError("cannot identify an acknowledged revision")
                accepted.append((oid.strip(), end <= deadline, serial % 4 == 0))
            if operation != "push":
                if path.exists():
                    shutil.rmtree(path)
            elif status != "ok" and time.monotonic() < deadline:
                # Never force an update. The next attempt is again one commit on
                # the observed tip, including after a report lost in transit.
                repair = git("-C", path, "fetch", "-q", "--no-tags", remote, ref,
                             env=env, timeout=args.timeout)
                if repair == "ok":
                    repair = git("-C", path, "reset", "-q", "--hard", "FETCH_HEAD", timeout=args.timeout)
                if repair != "ok":
                    errors[f"recovery: {repair}"] += 1
                    break
        return values, errors, drained, accepted, late

    sampler = threading.Thread(target=sample) if pid else None
    load = os.getloadavg()
    if args.count_db_io:
        time.sleep(1.1)  # Let setup work and periodic PostgreSQL stats settle.
        before_io = io.snapshot()
    initial_limit = time.monotonic() + args.timeout
    initial = io.pending()
    while (initial[0] or io.unfinished()) and not initial[2] and time.monotonic() < initial_limit:
        time.sleep(0.25)
        initial = io.pending()
    if initial != (0, 0, 0) or io.unfinished():
        raise BenchError("fixture queue not empty")
    at_seed = [time.monotonic(), *io.index, *initial]
    dead_before = initial[2]
    queue_series = []
    stages = []
    index_states = []
    def sample_stages(values):
        assert len(index_states) < 260
        index_states.append([time.monotonic(), *io.index, *values])
        if io.url:
            stages.append([time.monotonic() - started, *io.queue_counts])
    def queue_point():
        begin = time.monotonic()
        values = io.pending()
        sample_stages(values)
        queue_series.append([begin-started, time.monotonic()-begin, *values])
    def wait_until(target):
        remaining = target - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
    watermark = run_rows(io)
    storage_before = storage_counts(io, pid)
    with ThreadPoolExecutor(max_workers=count + 2) as pool:
        try:
            api = pool.submit(issue_traffic, fixture, barrier, lambda: deadline)
            reads = pool.submit(read_traffic, fixture, count, barrier, lambda: deadline)
            pending = [pool.submit(client, index, state) for index, state in clients]
            if sampler:
                sampler.start()
            barrier.wait(timeout=30)
            ticks, pages, own = baseline_ticks, baseline_pages, baseline_own
            pg_ticks = baseline_pg
            rss_peak = max(rss_peak, pages * page_size)
            if args.seconds == 60:
                for mark in range(5, 60, 5):
                    wait_until(started + mark)
                    samples.append(observe(pid,fixture.postmaster))
                    queue_point()
            wait_until(deadline)
            boundary_lag = time.monotonic() - deadline
            samples.append(observe(pid, fixture.postmaster))
            log_cuts.append(traces[0].stat().st_size - offsets[0])
            window, _, window_own, window_pg = boundary(samples[-1])
            queue_point()
            results = [p.result() for p in pending]
            read_result = reads.result()
            api_result = api.result()
        finally:
            barrier.abort()
            sample_stop.set()
            if sampler and sampler.ident is not None:
                sampler.join()
        after = time.monotonic()
        pre_drain = observe(pid, fixture.postmaster)
        log_cuts.append(traces[0].stat().st_size - offsets[0])
        active, _, active_own, active_pg = boundary(pre_drain)
        drain_elapsed = 0
        queue_at_end = queue_final = None
        if args.drain_queue:
            queue_at_end = queue_final = io.pending()
            sample_stages(queue_final)
            drain_deadline = after + args.timeout
            while (queue_final[0] or io.unfinished()) and time.monotonic() < drain_deadline:
                time.sleep(0.25)
                queue_final = io.pending()
                sample_stages(queue_final)
            drain_elapsed = index_states[-1][0] - after
        samples.append(observe(pid,fixture.postmaster))
        end_us = time.time_ns() // 1000
        ends = [p.stat().st_size if p.is_file() else 0 for p in traces]
        final_ticks, pages, final_own, pg_end = boundary(samples[-1])
        pg_cpu = (pg_end - pg_ticks) / tick_hz if pg_ticks is not None else None
    storage_after = storage_counts(io, pid)
    admissions = run_rows(io, watermark)
    reconcile_issues(io, api_result)
    expected_runs = Counter()
    receipts = []
    # Never export raw server logs. Count the exact conservative path fallback.
    log_length = ends[0] - offsets[0]
    assert 0 <= log_length <= 64 * 1024 * 1024
    with traces[0].open("rb") as source:
        source.seek(offsets[0])
        messages = source.read(log_length)
        assert len(messages) == log_length
        refusals = refusal_counts(messages)
        warnings = messages.count(b"push changed paths unavailable; running ref-matched workflows")
        assert warnings == sum(v for k, v in refusals.items() if k.startswith("fallback:"))
    server_own = (final_own - own) / tick_hz if pid else None
    cpu = (final_ticks - ticks) / tick_hz if pid else None
    values = list(itertools.chain.from_iterable(row[0] for row in results))
    errors, drained = prepare_errors, Counter()
    verified = verified_late = missing = 0
    for (index, state), (_, one_errors, one_drained, accepted, _) in zip(clients, results):
        errors.update(one_errors)
        drained.update(one_drained)
        if accepted:
            _, remote, ref, env = state
            with tempfile.TemporaryDirectory(dir=folder, prefix="verify-") as name:
                require(git("init", "-q", "--bare", name), "init verifier")
                status = git("-C", name, "fetch", "-q", "--no-tags", remote, ref,
                             env=env, timeout=args.timeout)
                if status != "ok":
                    errors[f"verification fetch: {status}"] += 1
                    missing += len(accepted)
                    continue
                code, tip = command(["git", "-C", name, "rev-parse", "FETCH_HEAD"], env=GIT_ENV, timeout=args.timeout)
                assert not code and re.fullmatch("[0-9a-f]{40}", tip.strip())
                history = histories[index]
                history["tip"] = tip.strip()
                history["exact"] = tip.strip() == accepted[-1][0] and exact_history(
                    name, accepted, history["anchor"], args.timeout)
                for oid, in_window, triggers in accepted:
                    receipts.append([index, oid, in_window, triggers])
                    if triggers:
                        repo = fixture.repos[index if args.topology == "isolated" else 0]
                        user = fixture.accounts[index % len(fixture.accounts)].name
                        expected_runs[repo.split("/")[1], user, oid, "push", ".github/workflows/ci.yml"] += 1
                    if git("-C", name, "merge-base", "--is-ancestor", oid, "FETCH_HEAD",
                           timeout=args.timeout) != "ok":
                        missing += 1
                    elif in_window:
                        verified += 1
                    else:
                        verified_late += 1
    actual_runs = Counter(tuple(a[:5]) for a in admissions)
    workflow = dict(expected=sum(expected_runs.values()), found=len(admissions),
                    missing=sum((expected_runs - actual_runs).values()),
                    unexpected=sum((actual_runs - expected_runs).values()),
                    states=dict(Counter(a[5] for a in admissions)))
    successes = len(values) + drained["ok"]
    all_pushes = values + [t for result in results for t in result[4]]
    row = dict(histories=histories, receipts=receipts, admissions=admissions, path_warnings=warnings, refusals=refusals,
               storage=[storage_before, storage_after], all_ms=latency(all_pushes), under50=sum(t < .05 for t in all_pushes), api=api_result, workflow=workflow, reads=read_result, transport=transport, operation=operation, clients=count,
               prepared_clients=len(clients), completed=len(values),
               rate=len(values) / args.seconds, ms=latency(values), errors=dict(errors),
               drain=dict(drained), wall_seconds=after - started, load=load, server_cpu_seconds=cpu,
               cpu_per_push=cpu / successes if cpu is not None and successes and operation == "push" else None,
               rss_mib=max(rss_peak, pages * page_size) / 2**20 if pid else None)
    if args.verify_push:
        row.update(verified=verified, verified_late=verified_late, unverified=missing,
                   verified_per_second=verified / args.seconds)
    active_cpu = (window - ticks)/tick_hz
    active_self = (window_own - own)/tick_hz
    tail_cpu = (active - window)/tick_hz
    tail_self = (active_own - window_own)/tick_hz
    drain_cpu = (final_ticks - active)/tick_hz
    drain_self = (final_own - active_own)/tick_hz
    clients_done_pg = active_pg
    active_pg = (window_pg - pg_ticks)/tick_hz if window_pg is not None else None
    tail_pg = (clients_done_pg - window_pg)/tick_hz if clients_done_pg is not None else None
    drain_pg = (pg_end-clients_done_pg)/tick_hz if clients_done_pg is not None else None
    row.update(window_started=started, pre_drain=pre_drain, index_states=index_states, seed_state=at_seed,
               samples=samples, hz=tick_hz, servers=cpu_mask("CY_SERVER"), client_mask=cpu_mask("CY_CLIENT"), topo=topology())
    row.update(queue_stages=stages, queue_series=queue_series, initial=initial, boundary_lag=boundary_lag,
               writers=len({state[1] for _, state in clients}),
               active_cpu=active_cpu, active_self=active_self,
               tail_cpu=tail_cpu, tail_self=tail_self,
               drain_cpu=drain_cpu, drain_self=drain_self,
               active_pg=active_pg, tail_pg=tail_pg, drain_pg=drain_pg)
    row.update(cpu_scope="full_batch",
               batch_cpu_per_ack=(cpu / successes) if cpu is not None and successes else None,
               active_cpu_per_push=(active_cpu / len(values)) if values else None,
               active_server_and_database=((active_cpu + (active_pg or 0)) / len(values)) if values else None)
    if queue_at_end is not None:
        row.update(queue_pending=queue_at_end[0], queue_oldest_seconds=queue_at_end[1],
                   queue_pending_after_drain=queue_final[0], queue_drain_seconds=drain_elapsed,
                   queue_dead_before=dead_before, queue_dead_after=queue_final[2])
    if args.count_statements:
        with traces[0].open("rb") as log:
            log.seek(offsets[0])
            statements = 0
            while log.tell() < ends[0]:
                line = log.readline(ends[0] - log.tell())
                if not line:
                    break
                statements += b"sqlx::query:" in line
        row.update(sqlx_statements=statements,
                   sqlx_statements_per_push=statements / successes if successes else None)
        if successes and not statements:
            raise BenchError("SQLx diagnostic logged no statements")
    if not io.url:
        row["writer_events"] = writer_events(messages, log_cuts)
    if pid and operation == "push" and successes and cpu is not None:
        children = cpu - server_own
        hooks = hook_cpu(hook_trace, hook_offset, end_us)
        row["cpu_per_accepted"] = {
            "server_and_database": (cpu + (pg_cpu or 0)) / successes,
            "server_self": server_own / successes,
            "server_descendants": children / successes,
            "postgres": pg_cpu / successes if pg_cpu is not None else None,
            "hook_startup": hooks.get("startup", 0) / successes if hooks else None,
            "hook_total": hooks.get("total", 0) / successes if hooks else None,
            "other_descendants": (children - hooks.get("total", 0)) / successes if hooks else None,
        }
    if args.count_db_io:
        # Include a fixed tail for async replay and PostgreSQL statistics reporting.
        # The throughput, latency and CPU samples above stop before this tail.
        time.sleep(1.1)
        commits, syncs, busy_ns, admission_us = io.difference(before_io, io.snapshot())
        if successes and (not commits or not syncs):
            raise BenchError("database I/O counters did not record writes and syncs")
        row.update(write_commits=commits, db_syncs=syncs,
                   db_io_scope="postgres_instance" if io.url else "sqlite_database",
                   write_commits_per_push=commits / successes if successes else None,
                   db_syncs_per_push=syncs / successes if successes else None,
                   sqlite_busy_ms_per_push=busy_ns / (1e6 * successes)
                   if busy_ns is not None and successes else None,
                   sqlite_writer_admission_ms_per_push=admission_us / (1e3 * successes)
                   if admission_us is not None and successes else None)
    if args.process_profile:
        row["process_profile"] = dict(pid=pid, monotonic=[started, after], offsets=offsets[1:], ends=ends[1:])
    if args.profile and operation == "push":
        row["phases"] = phases(traces, offsets)
    return row


def span_ms(value, unit):
    return float(value) * {"ns": 1e-6, "µs": 1e-3, "us": 1e-3, "ms": 1, "s": 1000}[unit]


def phases(paths, offsets):
    totals = defaultdict(lambda: [0, 0.0])

    def add(name, ms):
        totals[name][0] += 1
        totals[name][1] += ms

    span = re.compile(r"\b(receive_session|reference_transaction|git_spawn|sync_now|post_sql_seal|replay|hook_pre_server|hook_prepared_server)"
                      r"(?:\{[^}]*\})?: .*?close time\.busy=\S+ time\.idle=\S+")
    times = re.compile(r"time\.(?:busy|idle)=([0-9.]+)(ns|µs|us|ms|s)")
    with paths[0].open() as log:
        log.seek(offsets[0])
        for line in log:
            line = ANSI.sub("", line)
            step = re.search(r'receive step finished step="([^"]+)" ms=([0-9.eE+-]+)', line)
            if step:
                add(step[1], float(step[2]))
            match = span.search(line)
            if match:
                add(match[1], sum(span_ms(v, u) for v, u in times.findall(match[0])))
    child = {}
    hook_stages = defaultdict(list)
    if paths[1].is_file():
        with paths[1].open() as trace:
            trace.seek(offsets[1])
            for line in trace:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if event.get("event") == "codeyard_hook_stage":
                    hook_stages[event["pid"]].append(event)
                    continue
                # Ignore exec'ed child Git's own regions; child_exit already
                # includes its runtime. Hook subprocess times overlap Rust spans.
                sid = event.get("sid", "")
                if not sid or "/" in sid:
                    continue
                kind = event["event"]
                if kind == "child_start":
                    child[sid, event["child_id"]] = event
                elif kind == "child_exit":
                    start = child.pop((sid, event["child_id"]), {})
                    argv = set(start.get("argv", []))
                    klass = start.get("child_class")
                    if "unpack-objects" in argv:
                        name = "git.pack_unpack"
                    elif "index-pack" in argv:
                        name = "git.pack_index"
                    elif "rev-list" in argv:
                        name = "git.connectivity"
                    elif klass == "hook":
                        hook = start.get("hook_name")
                        if hook == "reference-transaction":
                            for phase in ("prepared", "committed", "aborted"):
                                if phase in argv:
                                    hook += "." + phase
                                    break
                        name = "git.hook." + (hook or "other")
                    else:
                        name = "git.child_other"
                    add(name, event["t_rel"] * 1000)
                    stages = hook_stages.pop(event.get("pid"), [])
                    if klass == "hook" and stages and start.get("time"):
                        child_start_us = datetime.fromisoformat(start["time"]).timestamp() * 1e6
                        for stage in stages:
                            label = stage["stage"]
                            add(f"{name}.{label}", stage["duration_us"] / 1000)
                            if label == "startup" and stage["start_us"] >= child_start_us:
                                add(f"{name}.child_start", (stage["start_us"] - child_start_us) / 1000)
                elif kind == "region_leave":
                    category, label = event.get("category"), event.get("label")
                    if category == "refs" and label:
                        add("git.refs." + label, event["t_rel"] * 1000)
                    elif label == "check_connected":
                        add("git.connectivity_region", event["t_rel"] * 1000)
                elif kind == "exit":
                    add("git.receive_pack", event["t_abs"] * 1000)
    return {key: {"count": values[0], "total_ms": values[1]} for key, values in sorted(totals.items())}


def started_workers(log):
    # One startup record, emitted after the server owns all replay tasks.
    with log.open("rb") as source:
        lines = source.read(1 << 20)
    lines = re.sub(rb"\x1b\[[0-9;]*m", b"", lines)
    found = re.findall(
        rb"\bINFO\s+codeyard_git_storage::repositories::post_receive::worker: "
        rb"post-receive workers started\s+workers=(\d+)\b", lines)
    if len(found) != 1:
        raise BenchError("replay worker count unavailable")
    return int(found[0])


def read_env(name):
    value = os.environ.get(name)
    if not value:
        raise BenchError(f"environment variable {name} is unset/empty")
    return value


def parse_args():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--binary", type=Path, help="run this already-built local Codeyard binary")
    mode.add_argument("--url", help="Codeyard HTTP(S) URL for an existing disposable deployment")
    p.add_argument("--postgres-env", metavar="ENV", help="local mode: create/drop an isolated DB using a maintenance URL in ENV")
    p.add_argument("--account", action="append", metavar="TOKEN_ENV",
                   help="deployment mode: write PAT in TOKEN_ENV, repeat for each user")
    p.add_argument("--ssh-key", action="append", type=Path, help="deployment mode: existing SSH private key, in account order")
    p.add_argument("--ssh-base", help="deployment mode: ssh://git@host[:port]")
    p.add_argument("--known-hosts", type=Path, help="strict known_hosts file; otherwise use private trust-on-first-use")
    p.add_argument("--users", type=int, default=1, help="number of local users (default 1); deployment users come from --account")
    p.add_argument("--repositories", type=int, help="push repos (default max clients for isolated, 1 otherwise); plus one read repo")
    p.add_argument("--clients", default="1,8,32", help="comma-separated levels (default 1,8,32)")
    p.add_argument("--seconds", type=float, default=10, help="measurement window per row")
    p.add_argument("--timeout", type=float, default=20, help="hard Git client timeout")
    p.add_argument("--topology", choices=("isolated", "shared", "branches"), default="isolated")
    p.add_argument("--transport", choices=("http", "ssh", "both"), default="both")
    p.add_argument("--operations", default="clone,fetch,push", help="comma-separated clone,fetch,push subset")
    p.add_argument("--prefix", help="unique disposable repo prefix (default random)")
    p.add_argument("--output", type=Path, help="write results.json and local server logs to this new directory")
    p.add_argument("--profile", action="store_true", help="local diagnostic run: push only, C=1, with debug spans and Git Trace2")
    p.add_argument("--cpu-breakdown", action="store_true",
                   help="local receive sweep: collect per-hook CPU without Git Trace2")
    p.add_argument("--process-profile", action="store_true",
                   help="local push diagnostic: record Trace2 identities for all server Git processes")
    p.add_argument("--perf-event", choices=("cpu-clock", "cpu-clock:u"),
                   help="sample the server and descendants with perf during --process-profile")
    p.add_argument("--cpu-sampler", type=Path, help="compiled bench-cpu-sampler.c fallback for blocked perf")
    p.add_argument("--git-usage-library", type=Path, help="compiled bench-git-usage.c rusage interposer")
    p.add_argument("--count-db-io", action="store_true", help="count commits and syncs on a local push sweep")
    p.add_argument("--sqlite-io-library", type=Path, help="compiled bench-sqlite-io.c interposition library")
    p.add_argument("--verify-push", action="store_true",
                   help="verify acknowledged revisions by independent fetch after the timed window")
    p.add_argument("--drain-queue", action="store_true",
                   help="sample and drain the post-receive queue during a local push-only sweep")
    p.add_argument("--count-statements", action="store_true",
                   help="count SQLx statement events (local only; adds logging overhead)")
    p.add_argument("--receive-slots", type=int, choices=range(1, 129), metavar="N")
    p.add_argument("--replay-workers", type=int, choices=range(1, 17), metavar="N")
    p.add_argument("--postgres-pool", type=int, choices=range(1, 1001), metavar="N")
    args = p.parse_args()
    if args.count_db_io and (not args.binary or args.operations != "push"
                             or (not args.postgres_env and not args.sqlite_io_library)):
        p.error("--count-db-io needs a local push-only sweep and the SQLite counter library or builder PostgreSQL")
    if (args.process_profile and (not args.binary or not args.output or args.operations != "push" or args.profile)
            or (args.perf_event or args.git_usage_library or args.cpu_sampler) and not args.process_profile):
        p.error("process profiling requires --binary --output --operations push (without --profile)")
    if args.cpu_sampler and (args.perf_event or args.count_db_io):
        p.error("--cpu-sampler cannot be combined with perf or database I/O counters")
    if args.drain_queue and (not args.binary or args.operations != "push"):
        p.error("--drain-queue requires local push")
    if args.count_statements and not args.binary:
        p.error("--count-statements requires --binary")
    if args.verify_push and (args.operations != "push" or args.topology == "shared"):
        p.error("--verify-push requires --operations push with one writer per ref")
    if args.cpu_breakdown and not args.binary:
        p.error("--cpu-breakdown requires --binary")
    try:
        args.clients = [int(x) for x in args.clients.split(",")]
    except ValueError:
        p.error("--clients takes comma-separated integers")
    args.operations = args.operations.split(",")
    if (not all(1 <= x <= 512 for x in args.clients) or len(set(args.clients)) != len(args.clients)
        or not 0.5 <= args.seconds <= 300 or not 1 <= args.timeout <= 300
        or not set(args.operations) <= {"push", "clone", "fetch"} or len(set(args.operations)) != len(args.operations)):
        p.error("require distinct client levels in 1..512, seconds in 0.5..300, timeout in 1..300, valid operations")
    args.transport = ["http", "ssh"] if args.transport == "both" else [args.transport]
    minimum = max(args.clients) if args.topology == "isolated" else 1
    args.repositories = minimum if args.repositories is None else args.repositories
    if not minimum <= args.repositories <= 512 or not 1 <= args.users <= 512:
        p.error(f"require repositories in {minimum}..512 and users in 1..512")
    if args.prefix and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,29}", args.prefix):
        p.error("--prefix must be 1..30 lowercase alphanumeric/hyphen characters")
    if args.profile and (not args.binary or args.clients != [1] or args.operations != ["push"]):
        p.error("--profile requires --binary --clients 1 --operations push")
    if args.binary:
        if not os.access(args.binary, os.X_OK) or not args.binary.is_file():
            p.error("--binary must name an already-built executable")
        if args.account or args.ssh_key or args.ssh_base:
            p.error("local setup generates credentials and listeners")
    else:
        url = urllib.parse.urlsplit(args.url)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username
            or url.password or url.query or url.fragment):
            p.error("--url must be HTTP(S), without credentials, query or fragment")
        if not args.account or args.postgres_env or args.users != 1:
            p.error("deployment mode needs --account TOKEN_ENV; local DB/user flags do not apply")
        if args.ssh_key and len(args.ssh_key) != len(args.account):
            p.error("supply one --ssh-key per --account")
        if "ssh" in args.transport:
            ssh = urllib.parse.urlsplit(args.ssh_base or "")
            if (ssh.scheme != "ssh" or not ssh.hostname or ssh.username != "git" or ssh.password
                or ssh.query or ssh.fragment or ssh.path not in ("", "/")
                or len(args.ssh_key or []) != len(args.account)):
                p.error("SSH deployment mode needs --ssh-base ssh://git@host[:port] and one --ssh-key per --account")
    return args


def display(row):
    fmt = lambda value, digits=2: "-" if value is None else f"{value:.{digits}f}"
    p = " ".join(f"{fmt(x):>8}" for x in row["ms"])
    statuses = json.dumps(row["errors"], sort_keys=True, separators=(",", ":"))
    drain = json.dumps(row["drain"], sort_keys=True, separators=(",", ":"))
    print(f"{row['transport']:4} {row['operation']:5} {row['clients']:3d} {row['prepared_clients']:5d} "
          f"{row['completed']:6d} "
          f"{row['rate']:8.2f} {p} {fmt(row['cpu_per_push'], 5):>9} {fmt(row['rss_mib']):>8} "
          f" {statuses} drain={drain}", flush=True)
    if "phases" in row:
        print(f"  {'phase':40} {'count':>7} {'total ms':>11} {'ms/push':>10}")
        for key, values in row["phases"].items():
            total = values["total_ms"]
            n = row["completed"] + row["drain"].get("ok", 0)
            print(f"  {key:40} {values['count']:7d} {total:11.3f} {fmt(total/n if n else None, 3):>10}")
        print("  Timings can be nested; replay is asynchronous and outside the push critical path.", flush=True)


def main(args):
    assert args.binary and args.verify_push and args.drain_queue
    assert args.topology == "isolated" and args.repositories == 8 and args.clients == [8]
    assert args.operations == ["push"] and args.seconds == args.timeout == 60
    output = args.output.resolve() if args.output else None
    if output:
        output.mkdir(mode=0o700, parents=True)
    pg_url = read_env(args.postgres_env) if args.postgres_env else None
    meta = dict(affinity=sorted(os.sched_getaffinity(0)),host=socket.gethostname(), cpus=os.cpu_count(),
                available_cpus=len(os.sched_getaffinity(0)), load_start=os.getloadavg(),
                database="postgres" if pg_url else "sqlite" if args.binary else "remote",
                topology=args.topology, repositories=args.repositories, window_seconds=args.seconds,
                profile=args.profile, perf_event=args.perf_event, cpu_sampler=bool(args.cpu_sampler),
                count_db_io=args.count_db_io, count_statements=args.count_statements,
                receive_slots=args.receive_slots, replay_workers=args.replay_workers,
                postgres_pool=args.postgres_pool)
    meta.update(build=os.environ["BUILD"])
    meta["statement_cache"] = "server-default"
    meta.update(role="mixed", db_order=os.environ["DB_ORDER"], plan_mode=os.environ["PLAN_MODE"], order=os.environ["WIRE_ORDER"])
    if meta["order"] == "ssh-first":
        args.transport.reverse()
    prove = {"configuration": meta, "rows": []}
    print(json.dumps(meta, sort_keys=True), flush=True)
    with tempfile.TemporaryDirectory(prefix="cy-bench-") as directory:
        work = Path(directory)
        try:
            start = time.monotonic()
            with disposable_database(pg_url) as url, serving(args, work, url, output) as (base, ssh, pid):
                io = DatabaseIo(work, url) if args.count_db_io or args.drain_queue else None
                postmaster = None
                if io and url:
                    postmaster = io.postmaster
                    meta["jit"] = plan_query(io.pg, "SELECT pg_jit_available(),current_setting('jit_above_cost'),current_setting('jit_inline_above_cost'),current_setting('jit_optimize_above_cost')").split("|")
                    meta["settings"] = plan_query(io.pg, "SELECT current_setting('server_version_num'),current_setting('plan_cache_mode'),current_setting('jit'),current_setting('fsync'),current_setting('synchronous_commit'),current_setting('full_page_writes')").split("|")
                elif url and args.postgres_env == "GITSERV_TEST_DATABASE_URL":
                    try:
                        _, postmaster, _ = owned_postgres(Postgres(url), url)
                    except PostgresFixtureError:
                        raise BenchError("PostgreSQL postmaster counters are required") from None
                if url and postmaster is None:
                    raise BenchError("PostgreSQL postmaster counters are required")
                if sorted(os.sched_getaffinity(0))!=cpu_mask("CY_SERVER"):
                    raise BenchError("unexpected initial CPU selection")
                os.sched_setaffinity(0,cpu_mask("CY_CLIENT"))
                fixture = Fixture(args, work, base, ssh, postmaster)
                code, seed = command(["git", "-C", fixture.source, "rev-parse", "HEAD"],
                                     env=GIT_ENV, timeout=args.timeout)
                assert not code and re.fullmatch("[0-9a-f]{40}", seed.strip())
                meta["seed"] = seed.strip()
                meta["started_workers"] = started_workers(work / "server.log")
                assert meta["started_workers"] == args.replay_workers == {"w1": 1, "w2": 2}[meta["build"]]
                # Match each numbered writer to its real, accepted repository role.
                membership = """SELECT count(*),count(*) FILTER (WHERE u.is_admin),
                       count(*) FILTER (WHERE u.id=r.owner_user_id),
                       count(*) FILTER (WHERE EXISTS (SELECT 1 FROM live_repo_access a
                           WHERE a.repo_id=r.id AND a.user_id=u.id AND a.access_level=3))
                    FROM repositories r JOIN users u ON u.username='bench'||CAST(
                        CAST(substr(r.name,length(r.name),1) AS INTEGER)%3 AS TEXT)
                    WHERE r.name LIKE 'bench-%-push-_'"""
                if url:
                    member = plan_query(io.pg, membership)
                else:
                    uri = (work / "state" / "gitserv.db").as_uri() + "?mode=ro"
                    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
                        member = "|".join(map(str, conn.execute(membership).fetchone()))
                        meta["journal"] = conn.execute("PRAGMA journal_mode").fetchone()[0]
                meta["membership"] = member
                assert member == "8|0|4|4"
                until = time.monotonic() + args.timeout
                while (io.pending()[0] or io.unfinished()) and time.monotonic() < until:
                    time.sleep(.25)
                assert io.pending() == (0, 0, 0) and not io.unfinished()
                prove["serial"] = issue_traffic(fixture)
                reconcile_issues(io, prove["serial"])
                meta.update(setup_seconds=time.monotonic() - start, users=len(fixture.accounts),
                            prefix=fixture.prefix)
                print(f"Setup: {meta['setup_seconds']:.2f}s; {meta['users']} users; prefix={fixture.prefix}",
                      flush=True)
                print("wire op      C ready      n    ops/s   p50 ms   p95 ms   p99 ms   max ms CPU s/push  RSS MiB"
                      "  errors by status", flush=True)
                for operation, transport, count in itertools.product(args.operations, args.transport, args.clients):
                    with tempfile.TemporaryDirectory(dir=work, prefix="row-") as folder:
                        row = workload(fixture, operation, transport, count, pid, Path(folder), io)
                    prove["rows"].append(row)
                    display(row)
                prove["bytes"] = footprints(io)
        finally:
            meta["load_end"] = os.getloadavg()
            print(f"Final host load: {meta['load_end']}", flush=True)
            if output:
                (output / "results.json").write_text(json.dumps(prove, indent=2) + "\n")
                for name in ("server.log", "git-trace.jsonl", "hook-cpu.jsonl", "git-usage.txt",
                             "cpu-images.txt", "cpu-samples.bin"):
                    if (work / name).is_file():
                        shutil.copyfile(work / name, output / name)
    if any(any(not h or not h["exact"] for h in r["histories"]) or r.get("unverified") or r.get("queue_pending_after_drain") or r["index_states"][-1][1:5] != [0, 9, 0, 0]
           or r.get("queue_dead_before") != r.get("queue_dead_after") for r in prove["rows"]):
        raise BenchError("unverified acknowledgements, unfinished work or changed dead-letter count")
    for operation, transport in itertools.product(args.operations, args.transport):
        if not any(r["completed"] for r in prove["rows"]
                   if r["operation"] == operation and r["transport"] == transport):
            raise BenchError(f"no on-time successful {transport} {operation} operations")


if __name__ == "__main__":
    def stop(signum, _frame):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    args = parse_args()
    try:
        main(args)
    except Exception as error:
        # Failure only: no message, locals, source text, URL or raw stderr.
        kinds = {BenchError: "bench", PostgresFixtureError: "postgres",
                 ValueError: "value", FileNotFoundError: "missing",
                 PermissionError: "permission", TimeoutError: "timeout",
                 subprocess.TimeoutExpired: "timeout", OSError: "os"}
        fields = [kinds.get(type(error), "other")]
        stages = {"main", "serving", "owned_postgres", "disposable_database",
                  "local_account", "request", "form", "create", "workload",
                  "queue_sample", "pending", "require", "query", "command"}
        if isinstance(error, BenchError):
            match = re.fullmatch(r"init verifier: (git exit -?\d{1,3}|timeout|busy|connection closed/reset)", str(error))
            if match:
                fields.append("verifier:"+match[1])
        tb = error.__traceback__
        for _ in range(48):
            if tb is None:
                break
            code = tb.tb_frame.f_code
            tag = {"bench.py": "B", "fixture_postgres.py": "P",
                   "fixture_process.py": "C"}.get(Path(code.co_filename).name)
            if tag and 0 < tb.tb_lineno < 10000:
                stage = code.co_name if code.co_name in stages else "step"
                fields.append(f"{stage}:{tag}{tb.tb_lineno}")
            tb = tb.tb_next
        if args.output:
            with (args.output / "failure").open("x") as stream:
                stream.write(" ".join(fields[:8]) + "\n")
        raise SystemExit(1) from None
