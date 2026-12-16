"""Black-box forge comparison. Exit nonzero on any lost ACK, wrong document, or failed operation."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, closing
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench
import gitea
from playwright.sync_api import sync_playwright

clock = time.monotonic
build = os.environ["BUILD"]
upstream = build == "gitea"
ci = build == "workflows"
wire = os.environ["FIRST"]
smoke = os.environ["SUITE"] == "smoke"
out = Path(os.environ["out"])
assert __debug__ and sys.flags.isolated and build in ("gitea", "codeyard", "wait", "workflows")
assert wire in ("http", "ssh")
data = dict(build=build, wire=wire, database=os.environ["ENGINE"], smoke=smoke,
            sha=os.environ["GITHUB_SHA"], run=os.environ["GITHUB_RUN_ID"], rows=[])


def stage(value):
    data["stage"] = value
    print(build, value, flush=True)


def oid(path, ref="HEAD"):
    code, result = bench.command(["git", "-C", path, "rev-parse", ref], env=bench.GIT_ENV)
    assert code == 0 and re.fullmatch("[0-9a-f]{40}", result.strip())
    return result.strip()


@contextmanager
def server(work, url, args):
    if upstream:
        with gitea.serve(work, url, stage) as service:
            yield service
    else:
        # Both Codeyard arms use the same binary and a fresh data directory.
        data["read_wait_ms"] = {"codeyard": 0, "wait": 500}[build]
        with bench.serving(args, work, url, work, read_wait_ms=data["read_wait_ms"]) as (base, ssh, pid):
            yield base, ssh, pid, bench.local_account, None


def settle(io, run):
    if upstream:
        run("manager", "flush-queues", "--timeout", "90s")
        return {"method": "manager flush-queues"}
    end = clock() + 180
    samples = []
    while clock() < end:
        count, age, dead = io.pending()
        samples.append([count, age, dead, *io.index, *io.fanout])
        if not count and not io.unfinished():
            assert not dead and not io.fanout[2]
            return {"method": "queue, unfinished writes, local index, dependency wakes, user fanout", "samples": samples}
        time.sleep(.25)
    raise bench.BenchError("Codeyard queue did not drain")


def documents(fixture, i):
    repo = fixture.repos[(i // 5) % 8]
    path = (("", "/src/branch/main/src", "/src/branch/main/src/part0.txt",
             "/commits/branch/main", "/issues") if upstream else
            ("", "/tree/main/src", "/blob/main/src/part0.txt", "/commits", "/issues"))[i % 5]
    return ("repo", "tree", "file", "commits", "issues")[i % 5], fixture.base + "/" + repo + path, repo.split("/")[1]


def observe_unavailable(response):
    # A hydrated page can issue GETs while another document loads. The
    # server's "navigation" tag alone does not identify the document.
    if response.status != 503:
        return
    request = response.request
    if request.is_navigation_request():
        kind = "navigation"
    elif request.resource_type in ("fetch", "xhr"):
        kind = request.resource_type
    else:
        kind = "other"
    path = response.url.partition("?")[0]
    route = "history" if path.endswith("/commits") else "other"
    data["browser_503"][kind + ":" + route] += 1


def login(browser, fixture, user):
    context = browser.new_context(service_workers="block")
    context.on("response", observe_unavailable)
    page = context.new_page()
    page.set_default_timeout(20000)
    if upstream:
        page.goto(fixture.base + "/user/login")
        page.locator("#user_name").fill(user.name)
        page.locator("#password").fill(user.password)
        page.locator('form:has(#user_name) button[type=submit]').click()
        page.wait_for_url(lambda url: "/user/login" not in url)
    else:
        context.add_cookies([dict(name=c.name, value=c.value, url=fixture.base + "/") for c in user.cookies])
    return page


# Reject unrecognised values instead of forwarding server text into the report.
OUTCOME_FIELDS = {
    "route": "repo tree file history issues other",
    "request": "navigation head prefetch other",
    "stage": "request database chrome target commit tree folders commits readme references history preview confirm migration cache store render discussion unknown",
    "source": "request config session load_database metadata browse_metadata store_error confirm migration cache render discussion generic unknown",
    "cause": "request internal database storage_node sessions_busy authority busy conflict invalid not_found missing_path unavailable response_too_large timeout cache_busy render_busy inconsistent unknown",
    "refusal": "none snapshot_busy_exhausted snapshot_timeout directory_timeout copy_admission directory_moved git_timeout head_lease settings_marker ref_publication_marker head_fences_query settings_pending ref_publication_pending head_reservation_timeout head_reservation_query head_reserved cache_admission preview_timeout",
}

OUTCOME_LINE = re.compile(
    rb"(?:[0-9T:Z.+-]{20,40} +)?INFO +browse_outcome: browse unavailable "
    + b" ".join((field+"=("+values.replace(" ","|")+")").encode("ascii")
                for field,values in OUTCOME_FIELDS.items())
)


def outcome_key(line):
    if b"browse_outcome:" not in line:
        return None
    match = OUTCOME_LINE.fullmatch(re.sub(rb"\x1b\[[0-9;]*m",b"",line))
    if not match:
        raise ValueError("unexpected browser outcome format")
    return b":".join(match.groups()).decode("ascii")


# Only closed categories and counts leave the disposable fixture. A matching
# repository and interval is correlation, not proof of the failing request.
def refusals(log, start, stop, target):
    assert 0 <= start <= stop and stop-start <= 16*1024*1024
    with log.open("rb") as source:
        source.seek(start)
        chunk = source.read(stop-start)
    assert len(chunk)==stop-start
    hits, outcomes = Counter(), Counter()
    for line in chunk.splitlines():
        key = outcome_key(line)
        if key is not None:
            outcomes[key] += 1
            continue
        if b"head_read_refusal" not in line:
            continue
        fields = re.sub(rb"\x1b\[[0-9;]*m",b"",line).split(b"head_read_refusal",1)[1]
        why = re.search(rb'\breason="?(head_lease|settings_marker|ref_publication_marker|head_fences_query|settings_pending|ref_publication_pending|head_reservation_timeout|head_reservation_query|head_reserved)\b',fields)
        which = re.search(rb'\brepo_id=(?:Some\()?([0-9]{1,19})\b',fields)
        key = "same" if which and int(which[1])==target else "other" if which else "unknown"
        hits[key+":"+(why[1].decode() if why else "unknown")] += 1
    return dict(hits), dict(outcomes)


def browse(page, fixture, i):
    label, url, repo = documents(fixture, i)
    log = fixture.work/"server.log"
    before = log.stat().st_size if not upstream else None
    start = clock()
    response = page.goto(url, wait_until="load")
    if not upstream:
        stop = log.stat().st_size
        elapsed = round((clock()-start)*1000,2)
        heads, outcomes = refusals(log,before,stop,fixture.repo_ids[repo])
        data["overlap"].append([data["stage"],i,label,response.status if response else 0,
                                elapsed,heads])
        data["outcomes"].append(outcomes)
    if not response or response.status != 200 or response.url != url:
        status = response.status if response else 0
        reason = "other"
        if status == 503:
            # Only classify the page. Never return the body or URL in artifacts.
            try:
                text = page.locator("body").inner_text(timeout=1500).lower()
                raw = response.body()
                assert len(raw)<=4*1024*1024
                html = raw.decode("utf8", errors="replace").lower()
                phrases = (
                    "repository data is temporarily unavailable", "page rendering busy",
                    "tree listing unavailable", "preview metadata is unavailable",
                    "repository preview is unavailable", "migration status unavailable",
                    "repository services are unavailable", "repository not found",
                    "sign-in unavailable", "repository downloads are busy",
                    "too many requests", "try again in a moment",
                    "storage node unavailable", "git storage is temporarily unavailable",
                    "repository storage is unavailable", "session authority is temporarily unavailable",
                    "the service is temporarily unavailable", "repository storage unavailable",
                    "repository is temporarily unavailable", "service unavailable",
                )
                reason = next((phrase for phrase in phrases if phrase in text), reason)
                source = next((phrase for phrase in phrases if phrase in html), "other")
                data["classified"].append([data["stage"],i,label,len(raw),len(text),reason,source])
            except Exception:
                reason = "unreadable"
        data["document_failures"].append([data["stage"], i, label, status, reason])
        raise bench.BenchError(f"{label} HTTP {status} document mismatch")
    assert repo in page.locator("body").inner_text()
    timing = page.evaluate("""() => {
        const p = performance.getEntriesByType('navigation')[0];
        return [p.responseStart, p.responseEnd, p.domContentLoadedEventEnd, p.loadEventEnd, p.transferSize];
    }""")
    return [label, round((clock()-start)*1000, 3), *timing]


def problem(exc):
    status = re.search(r"HTTP (\d{3})", str(exc))
    return [type(exc).__name__, status[1] if status else None, traceback.extract_tb(exc.__traceback__)[-1].lineno]


def create(fixture, i, attempts, durations):
    repo = fixture.repos[i % 8]
    author, reader = [fixture.accounts[(i+j) % 3] for j in range(2)]
    path = f"/repos/{repo}/issues"
    title = "Review change " + secrets.token_hex(12)
    body = "Please check the updated migration guide."
    before = clock()
    attempts[title] = False
    _, issue = author.rest(fixture.base, "POST", path, {"title": title, "body": body}, (201,))
    duration = clock() - before
    assert issue["title"] == title and issue["user"]["login"] == author.name and issue["number"] > 0
    attempts[title] = True
    durations["create"].append(duration)
    before = clock()
    _, saved = reader.rest(fixture.base, "GET", f"{path}/{issue['number']}")
    assert saved["title"] == title and saved["body"] == body and saved["user"]["login"] == author.name
    assert saved["id"] == issue["id"] and saved["number"] == issue["number"]
    durations["detail"].append(clock()-before)
    return title


def ledger(io, work, attempts):
    if upstream:
        sql = "SELECT name FROM issue ORDER BY id LIMIT 501"
        if io.url:
            titles = bench.plan_query(io.pg, sql).splitlines()
        else:
            with closing(sqlite3.connect((work/"gitea.db").as_uri()+"?mode=ro", uri=True, timeout=5)) as db:
                titles = [r[0] for r in db.execute(sql)]
    else:
        titles = [r[0] for r in bench.fixture_rows(io, "SELECT title FROM issues ORDER BY id LIMIT 501")]
    saved = Counter(titles)
    assert len(titles) <= 500 and not saved.keys() - attempts.keys()
    return dict(Counter(("ack" if success else "failed") + ":" +
                        ("absent" if not saved[t] else "once" if saved[t] == 1 else "duplicate")
                        for t, success in attempts.items()))


def audit_tips(io, fixture, tips):
    # Compare persistence with the actual history fetched through Git, not a
    # local clone or an optimistic client-side view of the branch.
    if upstream:
        sql = """SELECT r.name,b.commit_id FROM repository r JOIN branch b ON b.repo_id=r.id
                 WHERE r.name LIKE 'bench-%-push-_' AND b.name='main' AND NOT b.is_deleted LIMIT 10"""
        if io.url:
            rows = [line.split('|') for line in bench.plan_query(io.pg, sql).splitlines()]
        else:
            uri = (fixture.work/"gitea.db").as_uri()+"?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
                rows = db.execute(sql).fetchall()
    else:
        rows = bench.fixture_rows(io, """SELECT r.name,t.sha FROM repositories r
                    JOIN repository_default_tips t ON t.repo_id=r.id
                    WHERE r.name LIKE 'bench-%-push-_' AND t.branch='main' LIMIT 10""")
    expected = {repo.split('/')[1]: tip for repo, tip in zip(fixture.repos, tips, strict=True)}
    assert len(rows) == len(expected) == 8 and dict(rows) == expected
    return dict(rows)


def admissions(io, cursor):
    result = []
    for _ in range(32):
        assert type(cursor) is int and cursor >= 0
        rows = bench.fixture_rows(io, f"""SELECT r.name,u.username,c.head_sha,c.event,c.workflow_path,c.status,c.id
                   FROM ci_runs c JOIN repositories r ON r.id=c.repo_id
                   JOIN users u ON u.id=c.triggered_by_id WHERE c.id>{cursor}
                   ORDER BY c.id LIMIT 256""")
        for item in rows:
            assert int(item[6]) > cursor
            cursor = int(item[6])
            result.append(item[:6])
        if len(rows) < 256:
            return result
    raise bench.BenchError("workflow evidence exceeded limit")


def checkpoint():
    tmp = out/"partial"
    tmp.write_text(json.dumps(data)+"\n")
    tmp.replace(out/"mixed.json")


def stats(times):
    return {"n": len(times), "ms": bench.latency(list(times)),
            "under1": sum(t < .001 for t in times), "under50": sum(t < .05 for t in times)}


def verify(client, anchor, receipts, folder):
    path, remote, ref, env = client
    with tempfile.TemporaryDirectory(dir=folder) as verify_path:
        bench.require(bench.git("init", "-q", "--bare", verify_path), "verification init")
        bench.require(bench.git("-C", verify_path, "fetch", "-q", "--no-tags", remote, ref,
                                env=env, timeout=90), "verification fetch")
        tip = oid(verify_path, "FETCH_HEAD")
        assert tip == (receipts[-1][0] if receipts else anchor)
        assert bench.exact_history(verify_path, receipts, anchor, 60)
        bench.require(bench.git("-C", verify_path, "fsck", "--connectivity-only", "--no-dangling", tip,
                                timeout=60), "verification connectivity")
        return tip


# Only the first unresolved publication can hold up ordered replay. Profile
# work still occupies a slot, but does not block the next publication.
CAPACITY = """
WITH work AS MATERIALIZED (
    SELECT repo_id, sequence, state, reserved_bytes, attempts,
           state='dead' AND accepted IS NULL AS unresolved,
           substr(id,1,13)='search-index:' AS search,
           coalesce(lease_until > strftime('%Y-%m-%dT%H:%M:%f000Z','now'),0) AS leased,
           next_attempt_at > strftime('%Y-%m-%dT%H:%M:%f000Z','now') AS delayed
    FROM post_receive_pushes
    WHERE state IN ('prepared','staged','ready','profiles','dead')
    LIMIT 2049
), ranked AS (
    SELECT *, min(sequence) FILTER (WHERE NOT search AND
        (state IN ('staged','ready') OR unresolved)) OVER (PARTITION BY repo_id) AS first_seq
    FROM work
)
SELECT r.id, coalesce(c.pending,0),
       count(*) FILTER (WHERE NOT search), coalesce(sum(reserved_bytes) FILTER (WHERE NOT search),0),
       count(*) FILTER (WHERE search),
       count(*) FILTER (WHERE NOT search AND state='prepared'),
       count(*) FILTER (WHERE NOT search AND state='staged'),
       count(*) FILTER (WHERE NOT search AND state='profiles'),
       count(*) FILTER (WHERE NOT search AND state='dead'),
       count(*) FILTER (WHERE NOT search AND state='ready'),
       coalesce(max(CASE WHEN sequence=first_seq AND state='ready' THEN
           CASE WHEN leased THEN 1 WHEN delayed THEN 2 ELSE 3 END END),0),
       coalesce(max(attempts) FILTER (WHERE sequence=first_seq),0)
FROM repositories r
LEFT JOIN post_receive_repo_capacity c ON c.repo_id=r.id
LEFT JOIN ranked p ON p.repo_id=r.id
GROUP BY r.id LIMIT 10
"""


def capacity_snapshot(conn, total, fixture):
    # Reconcile both budget layers against actual work, including dead letters.
    # Preserve fixture order without exporting database IDs or job contents.
    slots = {fixture.repo_ids[path.split("/")[1]]: i for i, path in enumerate(fixture.repos)}
    assert len(slots) == 8 and total <= 2048
    repos = [None] * 9
    deadline = clock() + 1
    conn.set_progress_handler(lambda: int(clock() >= deadline), 10000)
    for repo, reserved, used, size, search, prepared, staged, profiles, dead, ready, head, tries in conn.execute(CAPACITY):
        i = slots.get(repo, 8)
        assert repos[i] is None and reserved == used == prepared + staged + profiles + dead + ready
        repos[i] = dict(reserved=reserved, bytes=size, search=search, prepared=prepared, staged=staged,
                        profiles=profiles, dead=dead, ready=ready,
                        head=("none", "leased", "delayed", "due")[head], attempts=tries)
    assert all(repos)
    pending, size = conn.execute("SELECT pending,bytes FROM post_receive_push_usage").fetchone()
    search, = conn.execute("SELECT search_pending FROM post_receive_capacity WHERE id=1").fetchone()
    assert [pending, size, search] == [sum(r[k] for r in repos) for k in ("reserved", "bytes", "search")]
    assert total == pending + search
    return repos


def admission_events(log, start, stop):
    # The typed refusal is emitted inside reserve_push. Do not infer the
    # rejecting limit from an earlier or later utilization sample.
    assert 0 <= start <= stop and stop - start <= 64 * 1024**2
    events = Counter(repo_limit=0, global_limit=0, admission_waits=0)
    with log.open("rb") as f:
        f.seek(start)
        while f.tell() < stop:
            messages = f.read(min(1024**2, stop - f.tell()))
            if f.tell() < stop:
                length = messages.rfind(b"\n") + 1
                assert length > 0
                f.seek(length - len(messages), 1)
                messages = messages[:length]
            events.update(bench.refusal_counts(messages))
            events["replay_failures"] += messages.count(b"post-receive replay failed")
            events["repo_limit"] += messages.count(b"post_receive_repo_limit")
            events["global_limit"] += messages.count(b"post_receive_global_limit")
            events["admission_waits"] += messages.count(b"receive admission wait")
            events["refused"] += messages.count(b"receive intent refused")
    assert events["repo_limit"] + events["global_limit"] == events["refused"]
    return events


def window(profile, fixture, pages, io, run, folder, tips, attempts, name, count, web, seconds):
    stage(name)
    clients = []
    for idx in range(count):
        client, error = fixture.client(folder, idx, "push", wire)
        if error:
            raise bench.BenchError(error)
        assert oid(client[0]) == tips[idx]
        clients.append(client)
    cursor = bench.run_rows(io) if ci else None
    row = dict(scenario=name, clients=count, seconds=seconds, pages=[], faults=[], queue=[], histories=[])
    data["rows"].append(row)
    begin = end = 0
    durations = defaultdict(list)
    local_attempts = {}
    throttle = name == "offered11"
    errors = row["faults"]
    diagnostic = not upstream and not io.url
    if diagnostic:
        row["capacity"] = []
    if not upstream:
        row["failed_at"] = [None] * count
        log_start = io.server_log.stat().st_size

    def sample_capacity(conn, total):
        row["capacity"].append(capacity_snapshot(conn, total, fixture))

    profile.start(name)

    def start():
        nonlocal begin, end
        begin = clock()
        end = begin + seconds

    gate = threading.Barrier(count + (1 if web else 0) + 1, action=start, timeout=30)

    def writer(index, state):
        path, remote, ref, env = state
        accepted = []
        gate.wait()
        for serial in range(10000):
            due = begin + (serial * count + index) / 11 if throttle else clock()
            if due >= end:
                break
            if throttle:
                time.sleep(max(0, due - clock()))
            if clock() >= end:
                break
            bench.edit_project(path, name, index, serial)
            bench.require(bench.git("-C", path, "commit", "-qam", f"{name} change {index}/{serial}"), "commit")
            before = clock()
            if before >= end:
                break
            status = bench.git("-C", path, "push", "--porcelain", remote, f"HEAD:{ref}", env=env, timeout=60)
            after = clock()
            if status != "ok":
                if not upstream:
                    row["failed_at"][index] = round(after - begin, 5)
                errors.append(["push", index, serial, status, round((after-before)*1000, 2)])
                break
            accepted.append((oid(path), after <= end, ci and serial % 4 == 0,
                             round((after-before)*1000, 3), round(after-begin, 5), round((after-due)*1000, 2)))
        return accepted

    def issues():
        gate.wait()
        for index in range(math.ceil(seconds / 5)):
            time.sleep(max(0, begin + index*5 - clock()))
            if clock() >= end:
                break
            try:
                create(fixture, index, local_attempts, durations)
            except Exception as exc:
                errors.append(["issue", index, *problem(exc)])

    with ThreadPoolExecutor(max_workers=max(1, count + int(web))) as pool:
        jobs = [pool.submit(writer, idx, client) for idx, client in enumerate(clients)]
        issue_job = pool.submit(issues) if web else None
        gate.wait()
        index = 0
        sample = begin + 5
        while clock() < end:
            if sample < end and clock() >= sample:
                entry = [round(clock()-begin, 4), Path("/proc/stat").read_text().splitlines()[0]]
                if not upstream:
                    entry.extend(io.pending(sqlite_snapshot=sample_capacity if diagnostic else None))
                    entry.extend(io.index)
                    entry.extend(io.fanout)
                row["queue"].append(entry)
                sample += 5
            if web and clock() >= begin + index*1.5:
                try:
                    user = (index//5) % len(pages)
                    row["pages"].append(browse(pages[user], fixture, index))
                except Exception as exc:
                    errors.append(["browser", index, documents(fixture, index)[0], *problem(exc)])
                index += 1
            else:
                time.sleep(max(0, min(end, sample, begin+index*1.5 if web else end)-clock()))
        accepted = [job.result() for job in jobs]
        if issue_job:
            issue_job.result()
    row["clients_done"] = clock()-begin
    row["events"] = [len(group) for group in accepted]
    row["drain"] = settle(io, run)
    row["wall"] = clock()-begin
    profile.end()
    if not upstream:
        row["admission_events"] = admission_events(io.server_log, log_start, io.server_log.stat().st_size)
    if diagnostic:
        # Reconcile the drained counters too, outside the timed interval.
        io.pending(sqlite_snapshot=sample_capacity)
        row["after_drain"] = row["capacity"].pop()
    attempts.update(local_attempts)
    row["writes"] = ledger(io, fixture.work, attempts)
    row["creates"] = len(local_attempts)
    row["api"] = {k: stats(v) for k,v in durations.items()}
    row["api_ms"] = {k: [t * 1000 for t in v] for k, v in durations.items()}
    if row["writes"] != ({"ack:once": len(attempts)} if attempts else {}):
        errors.append(["issue-ledger"])
    if web and (len(row["pages"]) != math.ceil(seconds/1.5) or len(local_attempts) != math.ceil(seconds/5)):
        errors.append(["missed web operation"])
    expected = Counter()
    for idx, (client, receipts) in enumerate(zip(clients, accepted, strict=True)):
        anchor = tips[idx]
        tip = verify(client, anchor, [r[:3] for r in receipts], folder)
        if not receipts:
            errors.append(["no ACK", idx])
        row["histories"].append(dict(anchor=anchor, tip=tip, receipts=receipts))
        tips[idx] = tip
        for receipt in receipts:
            if receipt[2]:
                expected[fixture.repos[idx].split("/")[1], fixture.accounts[idx%3].name,
                         receipt[0], "push", ".github/workflows/ci.yml"] += 1
    row["sealed"] = audit_tips(io, fixture, tips)
    if ci:
        actual = admissions(io, cursor)
        assert Counter(tuple(r[:5]) for r in actual) == expected
        row["admissions"] = actual
    flat = [r for group in accepted for r in group]
    row["on"] = sum(r[1] for r in flat)
    row["late"] = len(flat)-row["on"]
    row["push"] = stats([r[3]/1000 for r in flat])
    row["browser"] = stats([r[1]/1000 for r in row["pages"]])
    row["batch_rate"] = len(flat)/row["wall"]
    row["on_rate"] = row["on"]/seconds
    if throttle:
        row["missed"] = seconds*11 - len(flat)
    checkpoint()
    print(name, row["on"], row["late"], round(row["on_rate"], 3), round(row["batch_rate"], 3),
          row["browser"], row["api"], errors[:4], flush=True)


# The observer uses a separate database on this disposable cluster. Neither
# observer statements nor their plans enter the application's per-database totals.
class Profile:
    def __init__(self, pid, io):
        self.pid = pid
        self.postmaster = getattr(io, "postmaster", None)
        self.monitor = None
        if io.url:
            url = os.environ["GITSERV_TEST_DATABASE_URL"]
            self.monitor = bench.Postgres(url)
            assert bench.owned_postgres(self.monitor, url) == (io.pgdata, io.postmaster, io.identity)
            self.db = bench.plan_query(io.pg, "SELECT oid FROM pg_database WHERE datname=current_database()")
            assert re.fullmatch("[1-9][0-9]{0,9}", self.db)
            other = bench.plan_query(self.monitor, "SELECT oid FROM pg_database WHERE datname=current_database()")
            assert other != self.db
            bench.plan_query(self.monitor, "CREATE EXTENSION pg_stat_statements SCHEMA public")
            data["observer"] = bench.plan_query(self.monitor, """
                SELECT current_setting('pg_stat_statements.track_planning'),
                       current_setting('pg_stat_statements.track'),
                       current_setting('plan_cache_mode'), current_setting('jit')""")
            assert data["observer"] == "on|top|auto|off"
        data["hz"] = os.sysconf("SC_CLK_TCK")
        data["profiles"] = []

    def clients_sql(self):
        # Both censuses run in the existing observer connections, never in
        # the application database. Pair PID with birth time across samples.
        return f"""(SELECT json_build_object(
            'at', (extract(epoch FROM clock_timestamp()) * 1000000)::bigint,
            'since', (extract(epoch FROM pg_postmaster_start_time()) * 1000000)::bigint,
            'reset', (extract(epoch FROM d.stats_reset) * 1000000)::bigint,
            'sessions', d.sessions,
            'abandoned', d.sessions_abandoned,
            'fatal', d.sessions_fatal,
            'killed', d.sessions_killed,
            'clients', (SELECT coalesce(json_agg(json_build_array(pid, born) ORDER BY pid), '[]')
                FROM (SELECT pid, (extract(epoch FROM backend_start) * 1000000)::bigint AS born
                      FROM pg_catalog.pg_stat_activity
                      WHERE datid=d.datid AND backend_type='client backend'
                      LIMIT 129) AS visible))
            FROM pg_catalog.pg_stat_database d WHERE d.datid={self.db}::oid)"""

    def start(self, name):
        if self.monitor:
            raw = bench.plan_query(self.monitor, f"""
                SELECT json_build_array(
                    public.pg_stat_statements_reset(0::oid,{self.db}::oid,0::bigint),
                    {self.clients_sql()})
            """)
            _, clients = json.loads(raw)
        self.row = dict(name=name, before=bench.observe(self.pid, self.postmaster))
        if self.monitor:
            self.row["clients"] = clients
        data["profiles"].append(self.row)

    def end(self):
        self.row["after"] = bench.observe(self.pid, self.postmaster)
        if self.monitor:
            self.row["stats"] = self.stats()

    def navigation(self, response):
        """Close one diagnostic interval before asking Chrome for delivery timing."""
        self.end()
        assert response.status == 200
        assert response.finished() is None
        request = response.request
        native = request.is_navigation_request()
        if not native:
            assert not upstream and request.headers.get("x-codeyard-navigation") == "navigate"
        mime = response.headers["content-type"].split(";")[0]
        assert mime == ("text/html" if native else "application/vnd.codeyard.page+json")
        timing = request.timing
        self.row.update(path="document" if native else "model",
                        start=timing["requestStart"], headers=timing["responseStart"],
                        end=timing["responseEnd"], encoding=response.headers.get("content-encoding", "identity"))

    def stats(self):
        # Fixed labels only. Keep query contents, parameters and credentials
        # inside the disposable database. Tags can overlap; totals count once.
        tags = {
            "direct_grant": "k.public_key as key, k.key_type, k.fingerprint",
            "org_roles": "organization_role_assignments", "fork_source": "private_fork_source_access",
            "git_key": "ssh_keys", "classic": "personal_access_tokens",
            "member": "org_memberships", "owner": "owner_org_id", "rules": "rulesets",
            "publication": "ref_publication", "protection": "branch_protection",
            "projects": "project_items", "readable_ids": "select r.id from repositories r left join viewer",
            "viewer": "viewer as materialized", "source_item": "source as (",
            "native": "as native_session", "candidate": "candidate as materialized",
            "features": "repository_features", "acl": "effective_repo_access",
            "author": "author_id", "relationship": "issue_relations", "attributes": "issue_field",
            "discussion": "issue_comment", "branch": "issue_branch", "suggestions": "issue_suggestion",
            "labels": "issue_labels", "assignees": "issue_assignees", "pins": "pinned_",
            "issue_ref": "issue_id", "releases": "releases", "forks": "fork_networks",
            "by_id": "select * from repositories_with_live_engagement where id = ",
            "page": "as personal_fork", "scope": "live_repo_access",
            "badge": "notifications", "inbox": "notification_inbox",
            "session": "sessions", "actor": "users", "repo": "repositories",
            "org": "org_saml", "issue": "issues", "push": "post_receive",
            "share": "for share", "update": "for update", "key": "for key share",
            "lease": "repository_home", "access": "repo_access", "tip": "repository_default_tips",
            "gitea_repo": "repository", "gitea_user": "user", "gitea_issue": "issue",
            "gitea_notices": "notification", "settings": "settings", "token": "token_hash",
        }
        mask = ",".join(f"CASE WHEN position('{needle}' in q)>0 THEN '{label}' END"
                        for label, needle in tags.items())
        fields = "calls plans total_plan_time total_exec_time generic_plan_calls custom_plan_calls wal_bytes shared_blks_read".split()
        cols = ",".join(fields)
        totals = ",".join("sum("+key+")" for key in fields)
        raw = bench.plan_query(self.monitor, f"""
          WITH s AS MATERIALIZED (
             SELECT queryid,lower(query) AS q,{cols}
             FROM public.pg_stat_statements
             WHERE dbid={self.db}::oid AND toplevel AND (calls>0 OR plans>0)
          ), ranked AS (
             SELECT * FROM s ORDER BY total_plan_time+total_exec_time DESC,queryid LIMIT 48
          )
          SELECT json_build_object(
             'total',(SELECT json_build_array({totals}) FROM s),
             'entries',(SELECT count(*) FROM s),
             'clients',{self.clients_sql()},
             'watched',(SELECT coalesce(json_agg(json_build_array(
                         queryid::text,{cols}) ORDER BY queryid), '[]') FROM s
                         WHERE queryid IN (8338991011654271104, -5072516129969800307,
                                 5870531087168752990, 1071374511789141514, -6707215882621670565,
                                 1418613052051250580, -683554318071630881, -7470336500347789792)),
             'lost',(SELECT dealloc FROM public.pg_stat_statements_info),
             'top',(SELECT json_agg(json_build_array(queryid::text,length(q),
                        array_remove(ARRAY[{mask}],NULL),{cols})
                        ORDER BY total_plan_time+total_exec_time DESC,queryid) FROM ranked))
        """)
        return json.loads(raw)


def routes(profile, fixture, pages, phase):
    # Same users and eight private repositories per route. No other scheduled
    # operations. Background work and browser subrequests are included.
    for route in range(5):
        label = documents(fixture, route)[0]
        stage(phase + "-" + label)
        profile.start(data["stage"])
        profile.row["pages"] = [browse(pages[n % 3], fixture, n*5 + route) for n in range(8)]
        profile.end()
        checkpoint()



def main():
    data["browser_503"] = Counter()
    data["document_failures"] = []
    data["classified"] = []
    data["overlap"] = []
    data["outcomes"] = []
    assert os.environ["SUITE"] == "profile" and not ci
    args = bench.parse_args()
    assert len(os.sched_getaffinity(0)) == 4 and args.repositories == 8 and args.users == 3
    assert args.transport == [wire] and args.replay_workers is None
    pg = os.environ.get("GITSERV_TEST_DATABASE_URL")
    assert bool(pg) == (data["database"] == "postgres")
    stage("database")
    with tempfile.TemporaryDirectory() as temp, bench.disposable_database(pg) as url:
        work = Path(temp)
        with server(work, url, args) as (base, ssh, pid, factory, run):
            stage("fixture")
            io = bench.DatabaseIo(work, url)
            if url:
                data["postgres"] = bench.plan_query(io.pg, "SELECT current_setting('server_version_num'),current_setting('fsync'),current_setting('synchronous_commit'),current_setting('full_page_writes')")
                assert re.fullmatch(r"19\d{4}\|on\|on\|on", data["postgres"])
            else:
                db = work/"gitea.db" if upstream else work/"state/gitserv.db"
                with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True)) as conn:
                    data["journal"] = conn.execute("PRAGMA journal_mode").fetchone()[0]
            fixture = bench.Fixture(args, work, base, ssh, getattr(io, "postmaster", None),
                                    account_factory=factory, workflow=ci)
            data["repos"] = fixture.repos
            data["seed"] = oid(fixture.source)
            data["tree"] = oid(fixture.source, "HEAD^{tree}")
            if not upstream:
                data["workers"] = bench.started_workers(work / "server.log")
                rows = bench.fixture_rows(io, "SELECT name,id FROM repositories WHERE name LIKE 'bench-%-push-_' LIMIT 10")
                fixture.repo_ids = {name:int(ident) for name,ident in rows}
                assert len(rows)==len(fixture.repo_ids)==len(set(fixture.repo_ids.values()))==8
            stage("initial-drain")
            settle(io, run)
            tips = [data["seed"]] * 8
            data["initial_tips"] = audit_tips(io, fixture, tips)
            attempts = {}
            with sync_playwright() as pw:
                stage("browser-login")
                browser = pw.chromium.launch(executable_path=shutil.which("google-chrome"), headless=True,
                    args=["--disable-background-networking", "--disable-background-timer-throttling",
                          "--disable-renderer-backgrounding", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])
                try:
                    data["browser"] = browser.version
                    pages = [login(browser, fixture, user) for user in fixture.accounts]
                    if os.environ.get("WORKDAY") == "1":
                        from workday import measure
                        measure(browser, pages, fixture, io, run, sys.modules[__name__], pid)
                        assert audit_tips(io, fixture, tips) == data["initial_tips"]
                        stage("complete")
                        return 0
                    if os.environ.get("PAGE_DIAGNOSTIC") == "1":
                        from pages import measure
                        stage("issue-fixture")
                        titles = [create(fixture, i, attempts, defaultdict(list)) for i in range(8)]
                        settle(io, run)
                        data["issues"] = ledger(io, work, attempts)
                        assert data["issues"] == {"ack:once": 8}
                        measure(browser, pages, fixture, Profile(pid, io), titles, sys.modules[__name__])
                        assert audit_tips(io, fixture, tips) == data["initial_tips"]
                        assert ledger(io, work, attempts) == data["issues"]
                        assert not data["browser_503"] and not data["document_failures"]
                        stage("complete")
                        return 0
                    for i in range(5):
                        stage("warm-" + str(i))
                        browse(pages[i%3], fixture, i)
                    profile = Profile(pid, io)
                    raw = []
                    for signed_in in pages:
                        context = browser.new_context(service_workers="block", java_script_enabled=False,
                                                      storage_state=signed_in.context.storage_state())
                        context.set_default_timeout(20000)
                        context.on("response", observe_unavailable)
                        raw.append(context.new_page())
                    for i in range(5):
                        stage("raw-warm-" + str(i))
                        browse(raw[i%3], fixture, i)
                    controls = [(pages, "chrome"), (raw, "nojs")]
                    if os.environ["DB_ORDER"] == "reverse":
                        controls.reverse()
                    for group, label in controls:
                        routes(profile, fixture, group, label)
                    for group in raw:
                        group.context.close()
                    for name, count, web, seconds in [
                        ("push8", 8, False, 60), ("mixed2", 2, True, 60), ("mixed8", 8, True, 180)
                    ]:
                        with tempfile.TemporaryDirectory(dir=work) as folder:
                            window(profile, fixture, pages, io, run, Path(folder), tips, attempts, name, count, web, seconds)
                    routes(profile, fixture, pages, "after")
                    if not upstream:
                        log = work / "server.log"
                        end = log.stat().st_size
                        assert end<=128*1024*1024
                        total, outcomes = Counter(), Counter()
                        offset = 0
                        while offset<end:
                            with log.open("rb") as src:
                                src.seek(offset)
                                part = src.read(min(8*1024*1024,end-offset))
                            length = len(part) if offset+len(part)==end else part.rfind(b"\n")+1
                            assert length>0
                            heads, pages_failed = refusals(log,offset,offset+length,-1)
                            total.update(heads)
                            outcomes.update(pages_failed)
                            offset += length
                        data["total_refusals"] = dict(total)
                        data["total_outcomes"] = dict(outcomes)
                finally:
                    browser.close()
    stage("complete")
    return int(any(r["faults"] for r in data["rows"]))


if __name__ == "__main__":
    try:
        status = main()
    except Exception as exc:
        data["failure"] = [problem(exc), [[Path(v.filename).name, v.lineno] for v in traceback.extract_tb(exc.__traceback__)]]
        if isinstance(exc, bench.BenchError):
            data["failure"].append(str(exc)[:250])
        print("failure", data["failure"], flush=True)
        status = 1
    finally:
        checkpoint()
    sys.exit(status)
