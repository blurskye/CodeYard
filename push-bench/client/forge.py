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
assert __debug__ and sys.flags.isolated and build in ("gitea", "codeyard", "workflows")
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
        with bench.serving(args, work, url, work) as (base, ssh, pid):
            yield base, ssh, pid, bench.local_account, None


def settle(io, run):
    if upstream:
        run("manager", "flush-queues", "--timeout", "90s")
        return {"method": "manager flush-queues"}
    end = clock() + 180
    samples = []
    while clock() < end:
        count, age, dead = io.pending()
        samples.append([count, age, dead, *io.index])
        if not count and not io.unfinished():
            assert not dead
            return {"method": "queue, unfinished writes, local index", "samples": samples}
        time.sleep(.25)
    raise bench.BenchError("Codeyard queue did not drain")


def documents(fixture, i):
    repo = fixture.repos[(i // 5) % 8]
    path = (("", "/src/branch/main/src", "/src/branch/main/src/part0.txt",
             "/commits/branch/main", "/issues") if upstream else
            ("", "/tree/main/src", "/blob/main/src/part0.txt", "/commits", "/issues"))[i % 5]
    return ("repo", "tree", "file", "commits", "issues")[i % 5], fixture.base + "/" + repo + path, repo.split("/")[1]


def login(browser, fixture, user):
    context = browser.new_context(service_workers="block")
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


def browse(page, fixture, i):
    label, url, repo = documents(fixture, i)
    start = clock()
    response = page.goto(url, wait_until="load")
    if not response or response.status != 200 or response.url != url:
        status = response.status if response else 0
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
    return {"n": len(times), "ms": bench.latency(list(times)), "under50": sum(t < .05 for t in times)}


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


def cpu_snapshot(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return [int(fields[i]) for i in (11, 12, 13, 14, 19)]


def cpu_evidence(pid, start, trace, offset):
    end = cpu_snapshot(pid)
    assert start[4] == end[4]
    assert all(a <= b for a,b in zip(start, end))
    size = trace.stat().st_size
    assert 0 < size-offset <= 8*1024*1024
    pairs = {}
    with trace.open("rb") as log:
        log.seek(offset)
        for line in log.read(size-offset).splitlines():
            e = json.loads(line)
            assert e["event"] == "codeyard_hook_cpu" and e["stage"] in ("startup","total")
            assert all(type(e[k]) is int and e[k] >= 0 for k in ("pid","start_us","cpu_us"))
            key = e["pid"],e["start_us"]
            pair = pairs.setdefault(key, [])
            assert len(pair) == (0 if e["stage"]=="startup" else 1)
            pair.append(e["cpu_us"])
    assert pairs and all(len(p)==2 and p[0]<=p[1] for p in pairs.values())
    return dict(hz=os.sysconf("SC_CLK_TCK"), start=start, end=end,
                callbacks=[[*key,*p] for key,p in pairs.items()])


def window(fixture, pages, io, run, pid, folder, tips, attempts, name, count, web, seconds):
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
    trace = fixture.work/"hook-cpu.jsonl"
    offset = trace.stat().st_size
    initial_cpu = cpu_snapshot(pid)
    begin = end = 0
    durations = defaultdict(list)
    local_attempts = {}
    throttle = name == "offered11"
    errors = row["faults"]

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
                    entry.extend(io.pending())
                    entry.extend(io.index)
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
    row["cpu"] = cpu_evidence(pid, initial_cpu, trace, offset)
    attempts.update(local_attempts)
    row["writes"] = ledger(io, fixture.work, attempts)
    row["creates"] = len(local_attempts)
    row["api"] = {k: stats(v) for k,v in durations.items()}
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
    if len(row["cpu"]["callbacks"]) != 3*len(flat):
        errors.append(["unexpected callback count", len(row["cpu"]["callbacks"]), len(flat)])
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


def main():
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
                    for i in range(5):
                        stage("warm-" + str(i))
                        browse(pages[i%3], fixture, i)
                    assert ci and not smoke and args.cpu_breakdown
                    cases = [("push1", 1, False, 30), ("push2", 2, False, 30),
                             ("push8", 8, False, 60), ("mixed8", 8, True, 60)]
                    for name, count, web, seconds in cases:
                        with tempfile.TemporaryDirectory(dir=work) as folder:
                            window(fixture, pages, io, run, pid, Path(folder), tips, attempts, name, count, web, seconds)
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
