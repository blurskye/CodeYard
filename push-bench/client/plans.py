"""Physical SQL diagnostic. The released server creates the schema, then stops.
Only the disposable database is populated; no network timing or product verdict."""
from contextlib import closing
from pathlib import Path
import hashlib
import json
import os
import re
import sqlite3
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench

assert __debug__ and sys.flags.isolated
engine = os.environ["ENGINE"]
order = os.environ["DB_ORDER"]
assert order in ("forward", "reverse") and engine in ("postgres", "sqlite")
reverse = order == "reverse"
postgres = engine == "postgres"
queries = json.loads(Path(__file__).with_name("page-sql.json").read_bytes())[engine]
ddl = queries.pop("ddl")
out = Path(os.environ["out"])
result = dict(engine=engine, order=order, revision=os.environ["GITHUB_SHA"],
              run=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
              sql={k: hashlib.sha256(v.encode()).hexdigest() for k, v in queries.items()}, plans=[])


def sql_seed():
    # One large namespace, a second large namespace for the viewer, and
    # many small accounts with the same repository name. Genuine FK/trigger work.
    yield """WITH RECURSIVE seed(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM seed WHERE i<514)
             INSERT INTO users(username) SELECT 'sample-'||i FROM seed"""
    yield """INSERT INTO sessions(id,user_id,expires_at)
             SELECT 'offline-fixture',id,'2099-01-01T00:00:00.000000Z'
             FROM users WHERE username='sample-2'"""
    for i in range(0, 8192, 512):
        yield f"""WITH RECURSIVE seed(i) AS (SELECT {i+1} UNION ALL SELECT i+1 FROM seed WHERE i<{i+512})
                  INSERT INTO repositories(owner_user_id,name,disk_path)
                  SELECT u.id,'project-'||i,'/owned/project-'||i||'.git' FROM seed
                  JOIN users u ON u.username='sample-'||CASE WHEN i<=5120 THEN 1 ELSE 2 END"""
    yield """INSERT INTO repositories(owner_user_id,name,disk_path)
             SELECT id,'project-5119','/owned/'||username||'.git' FROM users
             WHERE username LIKE 'sample-%' AND username NOT IN ('sample-1','sample-2')"""
    yield """INSERT INTO repositories(owner_user_id,name,disk_path,is_fork,forked_from_id,fork_origin_id)
             SELECT u.id,'copy-'||r.name,'/owned/copy-'||r.name||'.git',TRUE,r.id,r.id
             FROM repositories r JOIN users a ON a.id=r.owner_user_id JOIN users u ON u.username='sample-2'
             WHERE a.username='sample-1' AND r.name<>'project-5119' ORDER BY r.id LIMIT 256"""
    # Seed genuine stamped grants and engagement before the blocks.
    for table in ("repo_access", "stars", "watches"):
        cols, extra = (",access_level", ",3") if table=="repo_access" else ("", "")
        users = "u.username='sample-2'" if extra else "u.id BETWEEN a.id+1 AND a.id+129"
        yield f"""INSERT INTO {table}(repo_id,user_id{cols})
              SELECT r.id,u.id{extra} FROM repositories r JOIN users a ON a.id=r.owner_user_id
              JOIN users u ON {users} WHERE a.username='sample-1' AND r.name='project-5119'"""
    # Three subjects: outgoing, incoming and mutual. A fourth retained
    # cutoff is the only reason to hide an old edge; a fifth is too old.
    yield """INSERT INTO social_pairs(lo_id,hi_id,block_lo_hi,block_hi_lo)
             SELECT a.id,b.id,b.id<>a.id+3,b.id<>a.id+2 FROM users a JOIN users b
               ON b.id BETWEEN a.id+2 AND a.id+4 WHERE a.username='sample-1'"""
    yield """INSERT INTO block_cutoffs(owner_kind,owner_id,owner_user_id,user_id,cutoff)
             SELECT 'user',a.id,a.id,b.id,CASE WHEN b.id=a.id+6 THEN 1 ELSE
                (SELECT max(block_gen) FROM watches) END FROM users a JOIN users b
             ON b.id BETWEEN a.id+4 AND a.id+6 WHERE a.username='sample-1'"""
    # Many relationships belonging to the owner are follows only.
    yield """INSERT INTO social_pairs(lo_id,hi_id,follow_lo_hi)
             SELECT a.id,b.id,TRUE FROM users a JOIN users b ON b.id>a.id+4
             WHERE a.username='sample-1' AND b.username LIKE 'sample-%'"""
    # Keep unrelated users dense in both directions. Give a subset of
    # blocked pairs retained stamps so that scanning cutoffs also costs.
    for i in range(0,64,4):
        yield f"""INSERT INTO social_pairs(lo_id,hi_id,follow_lo_hi,block_lo_hi,block_hi_lo)
                  SELECT a.id,b.id,((b.id-a.id)%8 NOT IN (0,1)),((b.id-a.id)%8=0),((b.id-a.id)%8=1)
                  FROM users a JOIN users b ON b.id>a.id AND b.id<=a.id+64
                  WHERE a.username LIKE 'sample-%' AND b.username LIKE 'sample-%'
                  AND a.username NOT IN ('sample-1','sample-2') AND b.username NOT IN ('sample-1','sample-2')
                  AND a.id%64 BETWEEN {i} AND {i+3}"""
    yield """INSERT INTO block_cutoffs(owner_kind,owner_id,owner_user_id,user_id,cutoff)
             SELECT 'user',lo_id,lo_id,hi_id,1 FROM social_pairs WHERE block_lo_hi AND hi_id-lo_id IN (16,32,48,64)"""


def states():
    prev = {}
    for ix in ([True, False] if reverse else [False, True]):
        cur = ddl["new" if ix else "old"]
        yield ix, ["DROP INDEX " + key for key in prev] + list(cur.values()), cur
        prev = cur


shape = """SELECT count(*),count(*) FILTER (WHERE block_hi_lo),
           count(*) FILTER (WHERE block_lo_hi),(SELECT count(*) FROM block_cutoffs) FROM social_pairs"""
tables = ("users", "repositories", "repo_access", "social_pairs", "stars", "watches", "block_cutoffs")


def pg_probe(db, work):
    def run(sql, timeout=90):
        code, text = db.query(script="SET statement_timeout='60s';\n" + sql + "\n", timeout=timeout)
        if code:
            print("SQL error", re.findall(r'ERROR:\s+([0-9A-Z]{5}): ([^\n]{1,180})', text)[:2])
            raise ValueError("PG statement failed")
        return text.strip()

    result["version"] = run("SELECT current_setting('server_version_num'),current_setting('fsync'),"
                            "current_setting('synchronous_commit'),current_setting('full_page_writes'),"
                            "current_setting('plan_cache_mode'),current_setting('jit');")
    assert re.fullmatch(r"19\d{4}\|on\|on\|on\|auto\|off", result["version"])
    for i, stmt in enumerate(sql_seed()):
        print("seed", i)
        run(stmt + ";")
    actor, count, forks = map(int, run("SELECT (SELECT id FROM users WHERE username='sample-2'),"
                                      "count(*),count(*) FILTER (WHERE is_fork) FROM repositories;").split("|"))
    assert (count, forks) == (8960, 256)
    result.update(actor=actor, rows=count, forks=forks)
    vals = f"('SAMPLE-1','Project-5119',{actor},'offline-fixture','unused')"
    run("; ".join(ddl["views"]) + ";")
    result["index_bytes"] = {}
    for indexed, change, keys in states():
        run("; ".join(change + ["ANALYZE " + t for t in (*tables, "social_pair_projections")]) + ";")
        result["social"] = list(map(int, run(shape + ";").split("|")))
        result["index_bytes"].update({k: int(run(f"SELECT pg_relation_size('{k}');")) for k in keys})
        for label in sorted(queries, reverse=reverse):
            sql = queries[label]
            expected = run(f"PREPARE check_page(text,text,bigint,text,text) AS "
                           f"SELECT name,native_access,forks,packages,stars_count,watchers_count,starred,watch_level FROM ({sql}) p; EXECUTE check_page{vals};")
            assert expected == "project-5119|3|0|0|125|125|t|watching", expected
            batch = [f"PREPARE page(text,text,bigint,text,text) AS {sql};"]
            files = [work / f"plan-{int(indexed)}-{label}-{i}" for i in range(12)]
            for path in files:
                assert re.fullmatch(r"[/a-zA-Z0-9._-]+", str(path))
                batch += [f"\\o {path}", "EXPLAIN (ANALYZE, BUFFERS, MEMORY, TIMING OFF, FORMAT JSON)"
                          f" EXECUTE page{vals};", "\\o"]
            batch += ["SELECT generic_plans,custom_plans FROM pg_prepared_statements WHERE name='page';"]
            generic, custom = map(int, run("\n".join(batch)).split("|"))
            plans = []
            for path in files:
                assert 10 < path.stat().st_size < 2**20
                plan, = json.loads(path.read_bytes())
                assert plan["Plan"]["Actual Rows"] == 1 and plan["Plan"]["Actual Loops"] == 1
                plans.append(plan)
            assert generic + custom == len(plans)
            times = [[p["Planning Time"], p["Execution Time"]] for p in plans]
            result["plans"].append(dict(indexed=indexed, variant=label, custom=custom, generic=generic,
                                        times=times, first=plans[0], last=plans[-1]))
            print(indexed, label, generic, custom, times)


def lite_probe(conn):
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=FULL")
    assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    assert conn.execute("PRAGMA foreign_keys").fetchone() == (1,)
    assert conn.execute("PRAGMA synchronous").fetchone() == (2,)
    result["version"] = sqlite3.sqlite_version
    for i, stmt in enumerate(sql_seed()):
        print("seed", i)
        with conn:
            conn.execute(stmt)
    assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
    count, forks = conn.execute("SELECT count(*),sum(is_fork) FROM repositories").fetchone()
    assert (count, forks) == (8960, 256)
    actor, = conn.execute("SELECT id FROM users WHERE username='sample-2'").fetchone()
    result.update(actor=actor, rows=count, forks=forks)
    vals = {"1": "SAMPLE-1", "2": "Project-5119", "3": actor, "4": "offline-fixture", "5": "unused"}
    for stmt in ddl["views"]:
        conn.execute(stmt)
    result["index_bytes"] = {}
    for indexed, change, keys in states():
        for stmt in change:
            conn.execute(stmt)
        for table in tables:
            conn.execute("ANALYZE " + table)
        result["social"] = conn.execute(shape).fetchone()
        result["index_bytes"].update({k: conn.execute(
            "SELECT sum(pgsize) FROM dbstat WHERE name=?", (k,)).fetchone()[0] for k in keys})
        for label in sorted(queries, reverse=reverse):
            sql = queries[label]
            plan = conn.execute("EXPLAIN QUERY PLAN " + sql, vals).fetchall()
            assert 1 < len(plan) < 500
            steps = 0

            def count_steps():
                nonlocal steps
                steps += 1
                return int(steps > 200000)

            conn.set_progress_handler(count_steps, 100)
            try:
                cursor = conn.execute(sql, vals)
                row, = cursor.fetchmany(2)
                data = dict(zip((field[0] for field in cursor.description), row, strict=True))
                assert [data[k] for k in (
                    "name", "native_access", "forks", "packages", "stars_count", "watchers_count",
                    "starred", "watch_level")] == ["project-5119", 3, 0, 0, 125, 125, 1, "watching"]
            finally:
                conn.set_progress_handler(None, 0)
            times = []
            for _ in range(60):
                start = time.perf_counter_ns()
                got = conn.execute(sql, vals).fetchmany(2)
                times.append((time.perf_counter_ns() - start) / 1e6)
                assert got == [row]
            result["plans"].append(dict(indexed=indexed, variant=label, steps100=steps, times=times, plan=plan))
            print(indexed, label, steps, statistics.median(times))


def main():
    args = bench.parse_args()
    pg = os.environ.get("GITSERV_TEST_DATABASE_URL")
    assert bool(pg) == postgres and args.binary and not args.url
    with tempfile.TemporaryDirectory() as temp, bench.disposable_database(pg) as url:
        work = Path(temp)
        with bench.serving(args, work, url, work) as (base, _, _):
            bench.local_account(base, "bench0", True, None)
        if postgres:
            pg_probe(bench.Postgres(url), work)
        else:
            uri = (work / "state" / "gitserv.db").as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
                lite_probe(conn)
    assert result["social"][0] == 31200 and min(result["social"][1:3]) > 3700 and result["social"][3] == 1891
    assert len(result["plans"]) == 2 * len(queries)
    (out / "plans.json").write_text(json.dumps(result, sort_keys=True) + "\n")


main()