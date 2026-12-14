#!/usr/bin/env python3
"""Measure real Git push, clone and fetch against a disposable Codeyard fixture."""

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
    if "write outcome unknown" in output:
        return "outcome unknown"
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


def process_stats(root, expected_mask=None):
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
            if expected_mask is not None and sorted(os.sched_getaffinity(pid)) != expected_mask:
                raise BenchError("service descendant placement changed")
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


class Fixture:
    def __init__(self, args, work, base, ssh, postmaster):
        self.args = args
        self.work = work
        self.base = base
        self.ssh = ssh
        self.postmaster = postmaster
        self.known_hosts = (args.known_hosts or work / "known_hosts", bool(args.known_hosts))
        self.prefix = args.prefix or fresh_fixture_prefix()
        self.accounts=[args.actor]
        self.source = work / "seed"
        self.source.mkdir()
        require(git("-C", self.source, "init", "-q", "-b", "main"), "init seed")
        (self.source / "payload").write_text("seed\n")
        require(git("-C", self.source, "add", "payload"), "stage seed")
        require(git("-C", self.source, "commit", "-qm", "Seed"), "commit seed")
        code, seed = command(["git", "-C", self.source, "rev-parse", "HEAD"], env=GIT_ENV)
        assert code == 0 and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", seed.strip())
        self.seed = seed.strip()
        self.read_repo = self.create("read", self.accounts[0])
        # Keep the read fixture at two commits regardless of the number of pushes.
        read_source = work / "read-tip"
        require(git("clone", "-q", self.source, read_source), "clone read seed")
        (read_source / "payload").write_text("next\n")
        require(git("-C", read_source, "commit", "-qam", "Read tip"), "commit read tip")
        require(git("-C", read_source, "push", "--porcelain", self.remote(self.read_repo, "http"),
                    "HEAD:refs/heads/main", env=self.env(self.accounts[0], "http")), "seed read fixture")
        self.repos = [self.create(f"push-{i}", self.accounts[i % len(self.accounts)])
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
            if account == owner or (suffix.startswith("push-") and self.args.topology == "isolated"):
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
        ticks = process_stats(root, servers)[0]
    return ticks, dict(source="procfs_estimate", unit="ticks", pid=root,
                       start=birth, attempts=attempts)



def observe(pid, pg):
    t=time.monotonic()
    servers=cpu_mask('CY_SERVER')
    clients=cpu_mask('CY_CLIENT')
    if sorted(os.sched_getaffinity(0))!=clients:
        raise BenchError('client placement changed')
    for root in (*pid,pg):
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
    stats=[process_stats(k,servers) for k in pid]
    pg_ticks, pg_receipt = pg_clock(pg,servers)
    stats.append((pg_ticks,0,0))
    ticks=[v[0] for v in stats]
    own=sum(v[2] for v in stats[:-1])
    pages=sum(v[1] for v in stats[:-1])
    service=sum(ticks)
    usage=os.times()
    return dict(t=t,cpu=cpus,service=service,ticks=ticks,own=own,pages=pages,pg_clock=pg_receipt,
                client=usage.user+usage.system+usage.children_user+usage.children_system,
                io=psi('io'),run=psi('cpu'),
                io_cgroup=cgroup_psi('io'),run_cgroup=cgroup_psi('cpu'),
                cg=cg_sample(),cost=time.monotonic()-t)



"""Two disposable native cells behind Codeyard's router; push-only workload."""
from contextlib import ExitStack
from types import SimpleNamespace
import importlib.util

HOMES = ("zero", "one")
ROLES = ("directory", "search", "zero", "one", "router")

# Static labels only. A log record, repository name or remote text never leaves
# stage_counts(). Unknown labels and oversize scans are reported, not guessed.
EVENT_LABELS = frozenset("""
advertisement_download_full advertisement_queue_busy credential_admission credential_conversion
diagnostic_unknown hook_failed http_sessions_busy incomplete_unknown login_admission negotiation_decoder
no_wait old_tip_changed placement_changed predecessor_proven prepare_refused public_read public_read_recheck
publication_busy publication_wait_expired publication_waiter_full published_report queue_deadline queue_full
receive_limits replay_failed replay_timeout repo_waiters_full repository_generation_changed
repository_lookup session_repository session_result session_task_admission settlement_failed settlement_timeout
settlement_unknown setup_configuration shared_generation_changed store token_lookup token_user
untyped_session_error
""".split())
MAX_LOG_BYTES = 32 << 20
MAX_LOG_LINE = 65536
# Two independent 90 s waits at 250 ms per retry, plus twelve window probes.
MAX_QUEUE_SAMPLES = 2 * (1 + 90 * 4) + 12
READY_DEADLINE = 60
READY_BACKOFF = 0.1
READY_TIMEOUT = 2
MAX_DIAGNOSTIC = 4096


def distribution(layout):
    if layout == "single":
        return (0,) * 8
    if layout == "skew":
        return (0,) * 7 + (1,)
    if layout in ("spread", "branches"):
        return (0, 1) * 4
    raise ValueError("layout")


def proc_tree(root):
    if type(root) is int:
        return process_stats(root)
    stats = [process_stats(pid) for pid in root]
    return tuple(map(sum, zip(*stats, strict=True)))


def totals(homes):
    return (sum(v[0] + v[3] for v in homes), max(v[1] for v in homes),
            sum(v[2] for v in homes))


# A single snapshot per home: the four coarse counters and lane totals refer
# to the same rows. No names, refs, job IDs, arbitrary error text or SQL payload.
# Only classify the local ready lane. Settlement uses a different candidate scan.
# Every fixture has seeded its default branch before the first probe.
# In addition to the worker's version test, require the sealed default tip.
LANE_SQL = """
WITH local_state AS MATERIALIZED (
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
), work AS MATERIALIZED (
    SELECT repo_id, sequence, state, created_at, attempts,
           substr(id,1,13)='search-index:' AS search,
           state='dead' AND accepted IS NULL AS unresolved,
           coalesce(lease_until>statement_timestamp(),false) AS leased,
           next_attempt_at>statement_timestamp() AS delayed
    FROM post_receive_pushes
    WHERE state IN ('prepared','ready','staged','profiles','dead')
    LIMIT 2049
), ranked AS (
    SELECT *, min(sequence) FILTER (WHERE NOT search AND
      (state IN ('staged','ready') OR unresolved)) OVER (PARTITION BY repo_id) AS first_seq
    FROM work
), lanes AS (
    SELECT *, state='ready' AND NOT search AS ordinary,
           state='ready' AND search AS indexing, sequence=first_seq AS first_in_repo
    FROM ranked
)
SELECT count(*) FILTER (WHERE state<>'dead'),
       coalesce((extract(epoch FROM statement_timestamp() -
         min(created_at) FILTER (WHERE state<>'dead')) * 1000)::bigint,0),
       count(*) FILTER (WHERE state='dead'),
       (SELECT count(*) FROM repository_writes WHERE finished=0),
       (SELECT coalesce(max(pending),0) FROM post_receive_repo_capacity),
       (SELECT pending FROM post_receive_push_usage),
       (SELECT search_pending FROM post_receive_capacity WHERE id=1),
       count(*) FILTER (WHERE state='prepared'),
       count(*) FILTER (WHERE state='staged'),
       count(*) FILTER (WHERE state='profiles'),
       count(*) FILTER (WHERE indexing),
       count(*) FILTER (WHERE indexing AND delayed),
       count(*) FILTER (WHERE indexing AND leased),
       count(*) FILTER (WHERE ordinary),
       count(*) FILTER (WHERE ordinary AND NOT first_in_repo),
       count(*) FILTER (WHERE ordinary AND first_in_repo AND leased),
       count(*) FILTER (WHERE ordinary AND first_in_repo AND NOT leased AND delayed),
       count(*) FILTER (WHERE ordinary AND first_in_repo AND NOT leased AND NOT delayed),
       coalesce(max(attempts) FILTER (WHERE ordinary),0),
       coalesce(max(attempts) FILTER (WHERE indexing),0),
       coalesce(max(attempts) FILTER (WHERE state='profiles'),0),
       count(*) FILTER (WHERE state='profiles' AND delayed),
       count(*) FILTER (WHERE state='profiles' AND leased),
       (SELECT count(*) FROM local_state),
       (SELECT count(*) FROM local_state WHERE dirty),
       (SELECT count(*) FROM local_state WHERE stale)
FROM lanes
"""


def lane_sample(pg):
    for attempt in range(3):
        try:
            code, line = pg.query("SET statement_timeout='5s'", LANE_SQL, timeout=8)
        except subprocess.TimeoutExpired:
            code, line = None, ""
        if code == 0 and re.fullmatch(r"\d+\|-?\d+(?:\|\d+){24}", line.strip()):
            data = list(map(int, line.strip().split("|")))
            if data[0] + data[2] > 2048 or data[-3] > 2048:
                raise BenchError("queue diagnostic limit")
            data[1] = max(0, data[1]) / 1000
            return data[:4], data[4:-3], data[-3:]
        if attempt < 2:
            time.sleep(0.25 * (attempt + 1))
    raise BenchError("queue diagnostic unavailable")


class BothQueues:
    def __init__(self, db):
        self.db = db
        self.series = []
        self.lanes = []
        self.index_states = []

    def unfinished(self):
        # Keep this separate from queue depth. A search hint may name a
        # leased row or may be waiting for readmission without any row.
        return any(dirty or stale for _, dirty, stale in self.index_states[-1])

    def pending(self):
        assert len(self.series) < MAX_QUEUE_SAMPLES
        pair, details, snapshots = zip(*(lane_sample(self.db[k]) for k in HOMES), strict=True)
        self.series.append([time.monotonic(), pair])
        self.lanes.append(details)
        self.index_states.append(snapshots)
        return totals(pair)



class Writers:
    def __init__(self, args, work, homes, postmaster, layout, logs):
        self.args = args
        self.work = work
        self.homes = homes
        self.postmaster = postmaster
        self.logs = logs
        self.plan = distribution(layout)
        self.local_indices = [self.plan[:i].count(k) for i, k in enumerate(self.plan)]

    def client(self, folder, i, operation, transport):
        k = self.plan[i]
        home = folder / HOMES[k]
        home.mkdir(mode=0o700, exist_ok=True)
        return self.homes[k].client(home, self.local_indices[i], operation, transport)


def placement(db, homes):
    actual = []
    all_names = [repo.split("/")[1] for home in homes for repo in home.repos]
    assert len(set(all_names)) == len(all_names)
    assert all(re.fullmatch(r"bench-[a-f0-9]{10}-push-[0-7]", name) for name in all_names)
    quoted = ",".join("'" + name + "'" for name in all_names)
    for name, home in zip(HOMES, homes, strict=True):
        sql = f"""SELECT u.username||'/'||r.name FROM repositories r JOIN users u ON r.owner_user_id=u.id
              WHERE NOT r.is_stub AND r.is_private AND r.name IN ({quoted})
                AND NOT u.is_stub AND NOT u.is_admin AND NOT u.is_banned
                AND r.default_branch='main' AND NOT r.is_archived
                AND r.storage_node_id IS NULL AND r.partition_id IS NULL
                AND (SELECT search_index AND NOT cluster_enabled FROM node_configuration WHERE id=1)
                AND NOT EXISTS (SELECT 1 FROM branch_protection_rules b WHERE b.repo_id=r.id)
                AND NOT EXISTS (SELECT 1 FROM repository_rulesets s WHERE s.owner_repo_id=r.id)
              ORDER BY 1 LIMIT 16"""
        code, rows = db[name].query("SET statement_timeout='5s'", sql, timeout=8)
        assert code == 0 and rows.splitlines() == sorted(home.repos)
        actual.append(rows.splitlines())
    return actual


def fresh_fixture_prefix():
    return f"bench-{secrets.token_hex(5)}"


def await_ready(name, probe, alive, *, deadline=READY_DEADLINE, backoff=READY_BACKOFF):
    """Bounded readiness with a fixed failure label and capped backoff."""
    limit = time.monotonic() + deadline
    attempts = 0
    while True:
        attempts += 1
        if not alive():
            raise BenchError(f"readiness: {name} stopped")
        try:
            if probe():
                return attempts
        except (OSError, ValueError, BenchError):
            pass
        remaining = limit - time.monotonic()
        if remaining <= 0:
            raise BenchError(f"readiness deadline: {name}")
        time.sleep(min(backoff, remaining))


def readiness_probe(base, path, strict):
    if path is None:
        host, port = base.rsplit(":", 1)
        with socket.create_connection((host, int(port)), timeout=READY_TIMEOUT):
            return True
    request_object = urllib.request.Request(base + path)
    try:
        with local_opener().open(request_object, timeout=READY_TIMEOUT) as response:
            status = response.code
            body = response.read(4096)
    except urllib.error.HTTPError as error:
        status, body = error.code, b""
    if status != 200:
        return False
    if not strict:
        return True
    try:
        return json.loads(body)["status"] == "ready"
    except (ValueError, KeyError, TypeError):
        return False


def ready(dep):
    targets = (
        ("directory", dep.directory_address, None, False),
        ("search", dep.search_address, None, False),
        ("zero", dep.native[0][0], "/ready", True),
        ("one", dep.native[1][0], "/ready", True),
        ("router", dep.base, "/ready", True),
    )
    for name, base, path, strict in targets:
        await_ready(name,
                    lambda base=base, path=path, strict=strict: readiness_probe(base, path, strict),
                    lambda name=name: dep.processes[name].poll() is None)
    assert set(dep.processes) == set(ROLES)
    assert all(child.poll() is None for child in dep.processes.values())


def stage_counts(path, start, end):
    """Count only allowlisted stage labels inside a bounded byte window."""
    start, end = int(start), int(end)
    reset = end < start
    if reset:
        end = start
    truncated = False
    if end - start > MAX_LOG_BYTES:
        end = start + MAX_LOG_BYTES
        truncated = True
    counts, unknown = Counter(), Counter()
    long_lines = 0
    with path.open("rb") as log:
        log.seek(start)
        while log.tell() < end:
            line = log.readline(min(MAX_LOG_LINE + 1, end - log.tell()))
            if not line:
                break
            if len(line) > MAX_LOG_LINE:
                long_lines += 1
                if not line.endswith(b"\n"):
                    while log.tell() < end:
                        rest = log.readline(min(MAX_LOG_LINE + 1, end - log.tell()))
                        if not rest or rest.endswith(b"\n"):
                            break
                continue
            if b"replay failed" in line or b"post-receive completion" in line:
                clean = re.sub(rb"\x1b\[[0-9;]*m", b"", line)
                warning = re.search(
                    rb"\bWARN\s+codeyard_git_storage::repositories::post_receive::worker: "
                    rb"(search snapshot replay failed|post-receive replay failed|"
                    rb"post-receive completion lost its lease|post-receive completion will be replayed)\b",
                    clean)
                if warning:
                    if warning[1] == b"search snapshot replay failed":
                        counts["warn_search_stale" if b"Search snapshot superseded" in clean
                               else "warn_search_other"] += 1
                    elif warning[1] == b"post-receive replay failed":
                        counts["warn_replay_other"] += 1
                    else:
                        counts["warn_completion"] += 1
            if b"push_outcome" not in line:
                continue
            line = re.sub(rb"\x1b\[[0-9;]*m", b"", line)
            match = re.search(rb"\bDEBUG\s+push_outcome: ([a-z_]{1,48})\s*$", line)
            if not match:
                continue
            label = match[1].decode("ascii")
            if label in EVENT_LABELS:
                counts[label] += 1
            else:
                unknown[label] += 1
    return (dict(counts),
            dict(truncated=truncated, unknown=dict(unknown), long_lines=long_lines,
                 reset=reset))


def exact_history(name, accepted, seed, timeout):
    # Compare every parent, including the root. Stay under command()'s 64 KiB tail.
    expected = [seed, *(oid for oid, _ in accepted)]
    tip = "FETCH_HEAD"
    while expected:
        n = min(256, len(expected))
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


def check_heads(fixture, transport, tips):
    # Compare the complete advertised heads, including idle branches and main.
    for home in fixture.homes:
        env = home.env(home.accounts[0], transport)
        for repo in home.repos:
            remote = home.remote(repo, transport)
            expected = {"refs/heads/main": home.seed}
            if home.args.topology == "branches":
                expected.update({f"refs/heads/client-{i}": home.seed
                                 for i in range(max(home.args.clients))})
            for ref in expected:
                expected[ref] = tips.get((remote, ref), home.seed)
            code, out = command(["git", "ls-remote", "--heads", remote],
                                env=env, timeout=fixture.args.timeout, combine_stderr=False)
            if code != 0 or sorted(out.splitlines()) != sorted(
                    f"{oid}\t{ref}" for ref, oid in expected.items()):
                return False
    return True


def workload(fixture, operation, transport, count, pid, folder, io=None):
    args = fixture.args
    assert operation == "push" and args.verify_push and args.drain_queue
    assert not any((args.profile, args.process_profile, args.count_db_io,
                    args.count_statements))
    prepared = [fixture.client(folder, i, operation, transport) for i in range(count)]
    clients = [(index, client) for index, (client, _) in enumerate(prepared)
               if client is not None]
    prepare_errors = Counter(error for _, error in prepared if error is not None)
    assert len({(state[1], state[2]) for _, state in clients}) == len(clients)
    for i, (path, remote, ref, _) in clients:
        home = fixture.homes[fixture.plan[i]]
        local = fixture.local_indices[i]
        shared = args.topology == "branches"
        assert remote == home.remote(home.repos[0 if shared else local], transport)
        assert ref == (f"refs/heads/client-{local}" if shared else "refs/heads/main")
        code, head = command(["git", "-C", path, "rev-parse", "HEAD"], env=GIT_ENV)
        assert code == 0 and head.strip() == home.seed
    assert check_heads(fixture, transport, {})
    row_id = secrets.token_hex(8)
    started = deadline = 0
    tick_hz, page_size = os.sysconf("SC_CLK_TCK"), os.sysconf("SC_PAGE_SIZE")
    baseline = {}

    def boundary(s):
        return sum(s["ticks"][:-1]), s["pages"], s["own"], s["ticks"][-1]

    def open_window():
        nonlocal started, deadline
        baseline["first"] = observe(pid, fixture.postmaster)
        baseline["logs"] = [p.stat().st_size if p.is_file() else 0
                            for p in fixture.logs]
        started = time.monotonic()
        deadline = started + args.seconds

    barrier = threading.Barrier(len(clients) + 1, action=open_window)
    hook_trace = fixture.work / "hook-cpu.jsonl"
    hook_offset = hook_trace.stat().st_size if hook_trace.is_file() else 0
    sample_stop = threading.Event()
    rss_peak = 0

    def sample():
        nonlocal rss_peak
        while not sample_stop.is_set():
            rss_peak = max(rss_peak, proc_tree(pid)[1] * page_size)
            sample_stop.wait(0.2)

    def client(index, state):
        path, remote, ref, env = state
        values, errors, drained, accepted, candidates = [], Counter(), Counter(), [], []
        all_ms = []
        attempts = recovery_attempts = 0
        assert sorted(os.sched_getaffinity(0)) == cpu_mask("CY_CLIENT")
        barrier.wait()
        for serial in itertools.count():
            if time.monotonic() >= deadline:
                break
            (path / "payload").write_text(f"{row_id}:{index}:{serial}\n")
            status = git("-C", path, "commit", "-qam", f"Change {serial}",
                         timeout=args.timeout)
            if status != "ok":
                errors[f"prepare commit: {status}"] += 1
                break
            code, oid = command(["git", "-C", path, "rev-parse", "HEAD"],
                                env=GIT_ENV, timeout=args.timeout)
            if code or not re.fullmatch(r"[0-9a-f]{40,64}", oid.strip()):
                raise BenchError("cannot identify candidate revision")
            candidate = oid.strip()
            begin = time.monotonic()
            if begin >= deadline:
                break
            status = git("-C", path, "push", "--porcelain", remote, f"HEAD:{ref}",
                         env=env, timeout=args.timeout)
            end = time.monotonic()
            attempts += 1
            in_window = end <= deadline
            if not in_window:
                drained[status] += 1
            elif status == "ok":
                values.append(end - begin)
            else:
                errors[status] += 1
            if status == "ok":
                all_ms.append(end - begin)
                accepted.append((candidate, in_window))
            else:
                # The candidate is kept whether or not the client saw the answer,
                # so the final independent fetch decides what the server committed.
                candidates.append((candidate, in_window, status))
            if status != "ok" and time.monotonic() < deadline:
                recovery_attempts += 1
                repair = git("-C", path, "fetch", "-q", "--no-tags", remote, ref,
                             env=env, timeout=args.timeout)
                if repair == "ok":
                    repair = git("-C", path, "reset", "-q", "--hard", "FETCH_HEAD",
                                 timeout=args.timeout)
                if repair != "ok":
                    errors[f"recovery: {repair}"] += 1
                    break
        return values, errors, drained, accepted, candidates, attempts, all_ms, recovery_attempts

    sampler = threading.Thread(target=sample) if pid else None
    load = os.getloadavg()
    initial_limit = time.monotonic() + args.timeout
    initial = io.pending()
    while (initial[0] or io.unfinished()) and not initial[2] and time.monotonic() < initial_limit:
        time.sleep(0.25)
        initial = io.pending()
    if initial != (0, 0, 0) or io.unfinished():
        raise BenchError("fixture queue not empty")
    dead_before = initial[2]
    queue_series = []

    def queue_point():
        begin = time.monotonic()
        values = io.pending()
        queue_series.append([begin - started, time.monotonic() - begin, *values])

    def wait_until(target):
        remaining = target - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)

    samples = []
    with ThreadPoolExecutor(max_workers=count) as pool:
        try:
            pending = [pool.submit(client, index, state) for index, state in clients]
            if sampler:
                sampler.start()
            barrier.wait(timeout=30)
            samples.append(baseline["first"])
            ticks, pages, own, pg_start = boundary(samples[0])
            rss_peak = max(rss_peak, pages * page_size)
            if args.seconds == 60:
                for mark in range(5, 60, 5):
                    wait_until(started + mark)
                    samples.append(observe(pid, fixture.postmaster))
                    queue_point()
            wait_until(deadline)
            # Measure the lag before touching /proc or the queue.
            boundary_lag = time.monotonic() - deadline
            samples.append(observe(pid, fixture.postmaster))
            window, _, window_own, window_pg = boundary(samples[-1])
            queue_point()
            results = [p.result() for p in pending]
        finally:
            barrier.abort()
            sample_stop.set()
            if sampler and sampler.ident is not None:
                sampler.join()
        after = time.monotonic()
        pre_drain = observe(pid, fixture.postmaster)
        active, _, active_own, active_pg = boundary(pre_drain)
        drain_elapsed = 0
        queue_at_end = queue_final = None
        if args.drain_queue:
            queue_at_end = queue_final = io.pending()
            drain_deadline = after + args.timeout
            drain_begin_sample = len(io.series) - 1
            while (queue_final[0] or io.unfinished()) and time.monotonic() < drain_deadline:
                time.sleep(0.25)
                queue_final = io.pending()
            # Close at the timestamp of the final two-home result.
            drain_elapsed = io.series[-1][0] - after
        samples.append(observe(pid, fixture.postmaster))
        load_end = os.getloadavg()
        final_ticks, pages, final_own, pg_final = boundary(samples[-1])

    server_own = (final_own - own) / tick_hz if pid else None
    cpu = (final_ticks - ticks) / tick_hz if pid else None
    if cpu is not None and cpu < 0:
        cpu = None
    values = list(itertools.chain.from_iterable(row[0] for row in results))
    errors, drained = prepare_errors, Counter()
    verified = verified_late = missing = unverified_late = 0
    recovered = recovered_late = unknown = unknown_late = 0
    by_writer = []
    tips = {}
    for (index, state), (durations, one_errors, one_drained, accepted,
                         candidates, attempts, all_ms, recovery_attempts) in zip(clients, results, strict=True):
        proof = dict(index=index, home=fixture.plan[index], acks=len(durations),
                     late=one_drained.get("ok", 0), attempts=attempts,
                     failed_candidates=len(candidates),
                     failed=sum(one_errors.values())
                            + sum(n for k, n in one_drained.items() if k != "ok"),
                     verified=0, verified_late=0, unverified=0, unverified_late=0,
                     recovered=0, recovered_late=0, unknown=0, unknown_late=0,
                     exact_tip=False, ms=latency(list(durations)), all_ms=latency(list(all_ms)))
        proof.update(ref=state[2], exact_history=False, recovery_attempts=recovery_attempts,
                     recovery_failed=any(k.startswith("recovery: ") for k in one_errors),
                     late_failed=sum(n for k, n in one_drained.items() if k != "ok"),
                     retired=any(k.startswith(("prepare commit: ", "recovery: ")) for k in one_errors))
        if accepted:
            tips[state[1], state[2]] = accepted[-1][0]
        by_writer.append(proof)
        errors.update(one_errors)
        drained.update(one_drained)
        if accepted or candidates:
            _, remote, ref, env = state
            with tempfile.TemporaryDirectory(dir=folder, prefix="verify-") as name:
                require(git("init", "-q", "--bare", name), "init verifier")
                status = git("-C", name, "fetch", "-q", "--no-tags", remote, ref,
                             env=env, timeout=args.timeout)
                if status != "ok":
                    errors[f"verification fetch: {status}"] += 1
                    for _, in_window in accepted:
                        if in_window:
                            missing += 1
                            proof["unverified"] += 1
                        else:
                            unverified_late += 1
                            proof["unverified_late"] += 1
                    for _, in_window, _ in candidates:
                        if in_window:
                            unknown += 1
                            proof["unknown"] += 1
                        else:
                            unknown_late += 1
                            proof["unknown_late"] += 1
                    continue
                # A writer with only failures should still advertise the original seed.
                seed = fixture.homes[fixture.plan[index]].seed
                code, actual = command(["git", "-C", name, "rev-parse", "FETCH_HEAD"],
                                       env=GIT_ENV, timeout=args.timeout)
                proof["exact_tip"] = code == 0 and actual.strip() == (accepted[-1][0] if accepted else seed)
                proof["exact_history"] = exact_history(name, accepted, seed, args.timeout)
                for oid, in_window in accepted:
                    if git("-C", name, "merge-base", "--is-ancestor", oid, "FETCH_HEAD",
                           timeout=args.timeout) != "ok":
                        if in_window:
                            missing += 1
                            proof["unverified"] += 1
                        else:
                            unverified_late += 1
                            proof["unverified_late"] += 1
                    elif in_window:
                        verified += 1
                        proof["verified"] += 1
                    else:
                        verified_late += 1
                        proof["verified_late"] += 1
                for oid, in_window, why in candidates:
                    if git("-C", name, "merge-base", "--is-ancestor", oid, "FETCH_HEAD",
                           timeout=args.timeout) == "ok":
                        if in_window:
                            recovered += 1
                            proof["recovered"] += 1
                        else:
                            recovered_late += 1
                            proof["recovered_late"] += 1
                    elif in_window:
                        unknown += 1
                        proof["unknown"] += 1
                    else:
                        unknown_late += 1
                        proof["unknown_late"] += 1

    successes = len(values) + drained["ok"]
    attempts = sum(w["attempts"] for w in by_writer)
    active_cpu = (window - ticks) / tick_hz
    active_self = (window_own - own) / tick_hz
    tail_cpu = (active - window) / tick_hz
    tail_self = (active_own - window_own) / tick_hz
    drain_cpu = (final_ticks - active) / tick_hz
    drain_self = (final_own - active_own) / tick_hz
    pg_active_cpu = ((window_pg - pg_start) / tick_hz
                     if window_pg is not None else None)
    pg_tail_cpu = ((active_pg - window_pg) / tick_hz
                   if active_pg is not None else None)
    pg_drain_cpu = ((pg_final - active_pg) / tick_hz
                    if active_pg is not None else None)
    pg_cpu = (pg_final - pg_start) / tick_hz if pg_final is not None else None

    expected_events = [0, 0]
    for proof in by_writer:
        expected_events[proof["home"]] += proof["acks"] + proof["late"]
    event_counts, event_meta = [], []
    scanning = time.monotonic()
    event_deadline = scanning + args.timeout
    while True:
        event_counts, event_meta = [], []
        began = time.monotonic()
        for path, start, expected in zip(fixture.logs, baseline["logs"],
                                         expected_events, strict=True):
            counts, meta = stage_counts(path, start, path.stat().st_size)
            meta["short"] = counts.get("published_report", 0) < expected
            meta["waited"] = began - scanning
            event_counts.append(counts)
            event_meta.append(meta)
        if not any(meta["short"] for meta in event_meta) or time.monotonic() >= event_deadline:
            break
        time.sleep(0.1)

    cpu_per_accepted = None
    cpu_per_accepted_window = None
    hooks = hook_cpu(hook_trace, hook_offset, time.time_ns() // 1000)
    if successes and cpu is not None:
        children = max(0, cpu - server_own)
        cpu_per_accepted = {
            "server_and_database": (cpu + (pg_cpu or 0)) / successes,
            "server_self": server_own / successes,
            "server_descendants": children / successes,
            "postgres": pg_cpu / successes if pg_cpu is not None else None,
            "hook_startup": hooks.get("startup", 0) / successes if hooks else None,
            "hook_total": hooks.get("total", 0) / successes if hooks else None,
            "other_descendants": (max(0, children - hooks.get("total", 0)) / successes
                                  if hooks else None),
        }
    if values and active_cpu is not None:
        window_children = max(0, active_cpu - active_self)
        cpu_per_accepted_window = {
            "server_and_database": (active_cpu + (pg_active_cpu or 0)) / len(values),
            "server_self": active_self / len(values),
            "server_descendants": window_children / len(values),
            "postgres": (pg_active_cpu / len(values)
                         if pg_active_cpu is not None else None),
            "hook_startup": None,
            "hook_total": None,
            "other_descendants": None,
        }

    row = dict(transport=transport, operation=operation, clients=count,
               prepared_clients=len(clients), completed=len(values), attempts=attempts,
               acks=successes, rate=len(values) / args.seconds, ms=latency(values),
               errors=dict(errors), drain=dict(drained), wall_seconds=after - started,
               load=load, load_end=load_end, window_seconds=args.seconds,
               server_cpu_seconds=active_cpu, server_cpu_seconds_full=cpu,
               cpu_per_push=(active_cpu / len(values)) if values else None,
               cpu_per_push_full=((cpu / successes)
                                  if cpu is not None and successes else None),
               cpu_scope="window+full",
               batch_cpu_per_ack=((cpu / successes)
                                  if cpu is not None and successes else None),
               active_cpu_per_push=(active_cpu / len(values)) if values else None,
               active_server_and_database=((active_cpu + (pg_active_cpu or 0)) / len(values)
                                           if values else None),
               rss_mib=max(rss_peak, pages * page_size) / 2**20 if pid else None)
    row.update(all_ms=latency([elapsed for result in results for elapsed in result[6]]))
    row.update(verified=verified, verified_late=verified_late, unverified=missing,
               unverified_late=unverified_late,
               verified_per_second=verified / args.seconds,
               recovered=recovered, recovered_late=recovered_late,
               unknown=unknown, unknown_late=unknown_late)
    row.update(heads_match=check_heads(fixture, transport, tips),
               events=event_counts, event_meta=event_meta, by_writer=by_writer,
               retired=sum(amount for key, amount in errors.items()
                           if key.startswith(("recovery: ", "prepare commit: "))))
    row.update(samples=samples, pre_drain=pre_drain, hz=tick_hz, servers=cpu_mask("CY_SERVER"),
               client_mask=cpu_mask("CY_CLIENT"), topo=topology())
    row.update(window_started=started, queue_series=queue_series,
               initial=initial, boundary_lag=boundary_lag,
               writers=len({state[1] for _, state in clients}),
               active_cpu=active_cpu, active_self=active_self,
               tail_cpu=tail_cpu, tail_self=tail_self,
               drain_cpu=drain_cpu, drain_self=drain_self,
               active_pg=pg_active_cpu, tail_pg=pg_tail_cpu, drain_pg=pg_drain_cpu,
               cpu_per_accepted=cpu_per_accepted,
               cpu_per_accepted_window=cpu_per_accepted_window)
    if queue_at_end is not None:
        row.update(index_states=io.index_states, drain_begin_sample=drain_begin_sample,
                   queue_pending=queue_at_end[0], queue_oldest_seconds=queue_at_end[1],
                   queue_pending_after_drain=queue_final[0],
                   queue_drain_seconds=drain_elapsed,
                   queue_dead_before=dead_before, queue_dead_after=queue_final[2])
    return row


def serve(tmp, output):
    global stage
    stage = "database"
    maintenance = os.environ["GITSERV_TEST_DATABASE_URL"]
    _, pgid, identity = owned_postgres(Postgres(maintenance), maintenance)
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("cells_e2e", root / "tests/e2e/e2e-cells.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    args = SimpleNamespace(run=tmp / "deploy", binary=Path(os.environ["bin"]),
                           webui_dist=Path(os.environ["WEBUI_DIST"]), router_binary=None,
                           runner_binary=None, psql=shutil.which("psql"))
    assert sorted(os.sched_getaffinity(0)) == cpu_mask("CY_SERVER")
    assert cpu_mask("CY_SERVER") == cpu_mask("CY_CLIENT") and len(cpu_mask("CY_SERVER")) == 4
    with ExitStack() as cleanup:
        urls = {name: cleanup.enter_context(disposable_database(maintenance))
                for name in ("directory", *HOMES)}
        assert len(set(urls.values())) == 3
        db = {name: Postgres(url) for name, url in urls.items()}
        for name, pg in db.items():
            assert owned_postgres(pg, urls[name])[1:] == (pgid, identity)
        stage = "deployment"
        dep = mod.Deployment(args, urls)
        cleanup.callback(dep.close)
        for env in dep.settings.values():
            env.update(CI_ACT_BINARY=os.environ["CI_ACT_BINARY"], NO_COLOR="1",
                       RUST_LOG="warn,push_outcome=debug")
        print("Starting deployment", flush=True)
        try:
            dep.prepare()
        except BaseException:
            for name in dep.processes:
                dep.diagnose(name)
            raise
        stage = "router"
        # Only zero accepts registrations at the end of Deployment.prepare().
        dep.account("carol")
        dep.register(0, opened=False)
        dep.register(1)
        dep.account("bob")
        assert json.loads((dep.root / "bob.json").read_text())["session_id"].startswith("1.")
        dep.register(0)
        dep.ssh_key("carol")
        dep.ssh_key("bob")
        ready(dep)
        stage = "accounts"
        os.sched_setaffinity(0, cpu_mask("CY_CLIENT"))
        accounts = [Account(who, token, dep.root / (who + "-key"), True)
                    for who, token in [("carol", dep.token("carol")), ("bob", dep.token("bob"))]]
        assert accounts[1].token.startswith("cy_pat_1_")
        for actor in accounts:
            assert actor.rest(dep.base, "GET", "/user")[1]["login"] == actor.name
        ssh = f"ssh://git@127.0.0.1:{dep.ssh}"
        roots = tuple(dep.processes[k].pid for k in ROLES)
        assert len(set((*roots, pgid))) == 6
        logs = [dep.root / k / "server.log" for k in HOMES]
        order = os.environ["DB_ORDER"]
        first = os.environ["FIRST"]
        assert order in ("forward", "reverse") and first in ("http", "ssh")
        layouts = ["single", "spread", "skew", "branches"]
        if order == "reverse":
            layouts.reverse()
        failed = []
        expected_repos = [1, 0]  # Deployment.prepare seeds alice/existing on zero.
        for layout in layouts:
            plan = distribution(layout)
            config = SimpleNamespace(
                known_hosts=None, prefix=None,
                topology="branches" if layout == "branches" else "isolated",
                clients=[8], timeout=90, seconds=60, verify_push=True, drain_queue=True,
                profile=False, process_profile=False, count_statements=False,
                count_db_io=False)
            for wire in (("http", "ssh") if first == "http" else ("ssh", "http")):
                stage = layout + "_" + wire
                print("Starting", stage, flush=True)
                ready(dep)
                homes = []
                for k, actor in enumerate(accounts):
                    work = tmp / (stage + "_" + HOMES[k])
                    work.mkdir(mode=0o700)
                    local = SimpleNamespace(
                        **vars(config),
                        repositories=1 if layout == "branches" else plan.count(k),
                        actor=actor)
                    homes.append(Fixture(local, work, dep.base, ssh, pgid))
                    expected_repos[k] += 1 + len(homes[-1].repos)  # read + push
                    require(git("ls-remote",
                                homes[-1].remote(homes[-1].read_repo, "ssh"),
                                "refs/heads/main", env=homes[-1].env(actor, "ssh")),
                            "router key enrollment")
                    assert homes[-1].known_hosts[0].is_file()
                    homes[-1].known_hosts = (homes[-1].known_hosts[0], True)
                owners = placement(db, homes)
                fixture = Writers(config, tmp, homes, pgid, layout, logs)
                io = BothQueues(db)
                with tempfile.TemporaryDirectory(dir=tmp) as folder:
                    row = workload(fixture, "push", wire, 8, roots, Path(folder), io)
                assert owners == placement(db, homes)
                ready(dep)
                row.update(owners=owners, layout=layout, plan=list(plan),
                           roles=list(ROLES), lanes=io.lanes, queue_observations=io.series, wire=wire)
                with (output / (stage + ".json")).open("x") as dest:
                    json.dump(row, dest, sort_keys=True, allow_nan=False)
                homes_ok = [sum(w["verified"] for w in row["by_writer"] if w["home"] == k)
                            for k in range(2)]
                clean = (row["prepared_clients"] == 8 and row["verified"] > 0
                         and not row["errors"] and not row["retired"]
                         and not any(v for k, v in row["drain"].items() if k != "ok")
                         and row["attempts"] == row["verified"] + row["verified_late"]
                         and not row["queue_pending_after_drain"] and not row["queue_dead_after"]
                         and not io.unfinished()
                         and all([v[0] for v in pair] == expected_repos for pair in io.index_states)
                         and row["heads_match"]
                         and all(w["exact_tip"] and w["exact_history"] and w["verified"]
                                 for w in row["by_writer"])
                         and all(not m["unknown"] and e.get("published_report", 0) ==
                                 sum(w["acks"] + w["late"] for w in row["by_writer"] if w["home"] == k)
                                 for k, (m, e) in enumerate(zip(row["event_meta"], row["events"], strict=True)))
                         and all(not (m["truncated"] or m["short"] or m["reset"] or m["long_lines"])
                                 for m in row["event_meta"]))
                if not clean:
                    failed.append(stage)
                elapsed = row["wall_seconds"] + row["queue_drain_seconds"]
                print(f"Preview cells {stage} clean={clean} verified/s={row['verified']/60:.3f} "
                      f"by_home={homes_ok[0]/60:.3f},{homes_ok[1]/60:.3f} "
                      f"batch/s={(row['verified']+row['verified_late'])/elapsed:.3f} "
                      f"pending={row['queue_pending']} drain={row['queue_drain_seconds']:.3f} "
                      f"p95_ms={row['all_ms'][1]} failed_pushes={row['attempts']-row['acks']} "
                      f"late_failures={sum(w['late_failed'] for w in row['by_writer'])} "
                      f"retired={row['retired']} errors={row['errors']} drain_counts={row['drain']}", flush=True)
        stage = "cleanup"
    assert owned_postgres(Postgres(maintenance), maintenance)[1:] == (pgid, identity)
    if failed:
        stage = "verification"
        raise BenchError("incomplete windows")


def stop(signum, frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    assert __debug__ and sys.flags.isolated
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    stage = "start"
    output = Path(os.environ["out"])
    try:
        with tempfile.TemporaryDirectory(prefix="cy-two-") as tmp:
            serve(Path(tmp), output)
    except BaseException as err:
        tb = err.__traceback__
        steps = []
        while tb is not None:
            steps.append([Path(tb.tb_frame.f_code.co_filename).name, tb.tb_lineno])
            tb = tb.tb_next
        print("FAILED", stage, type(err).__name__, steps[-12:], flush=True)
        for _ in range(5):
            err = err.__context__
            if err is None:
                break
            tb, steps = err.__traceback__, []
            while tb is not None:
                steps.append([Path(tb.tb_frame.f_code.co_filename).name, tb.tb_lineno])
                tb = tb.tb_next
            print("Cause", stage, type(err).__name__, steps[-10:], flush=True)
        sys.exit(1)
    print("COMPLETE two native cells", flush=True)
