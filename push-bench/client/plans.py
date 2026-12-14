"""Disposable full-schema Codeyard analysis history lookup diagnostic."""
from contextlib import closing
from pathlib import Path
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench

assert __debug__ and sys.flags.isolated
engine = os.environ["ENGINE"]
order = os.environ["DB_ORDER"]
assert order in ("forward", "reverse") and engine in ("postgres", "sqlite")
postgres = engine == "postgres"
reverse = order == "reverse"
out = Path(os.environ["out"])
config = json.loads(Path(__file__).with_name("page-sql.json").read_bytes())[engine]
result = dict(engine=engine, order=order, revision=os.environ["GITHUB_SHA"],
              run=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
              samples=[], sizes={})
head = 'a'*40
branch = 'refs/heads/review'
merge = 'refs/pull/17/merge'
pull = 'refs/pull/17/head'
shas = [hashlib.sha1(f"revision-{i}".encode()).hexdigest() for i in range(150)]
variants = dict(typical=(branch,shas[-4:]),many=(branch,shas[-100:]),absent=(None,[]),
                alias=(merge,[shas[30],shas[30],shas[12]]))
def fixtures():
    yield """WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<128)
      INSERT INTO repositories(owner_user_id,name,disk_path)
      SELECT u.id,'review-'||i,'/fixture-'||i||'.git' FROM n JOIN users u ON u.username='bench0'"""
    yield """WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<256)
      INSERT INTO code_scanning_uploads(id,repo_id,ref_name,commit_sha,sarif,processing_status,created_at)
      SELECT 'unrelated-'||r.id||'-'||i,r.id,'refs/heads/other-'||(i%7),'"""+head+"""','{}','complete','2026-01-01T00:00:00Z'
      FROM repositories r CROSS JOIN n"""
    for k,(name,commit) in enumerate([(branch,head),(pull,head),(merge,head)]+[(merge,x) for x in shas]):
        yield f"""WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<{512 if k<2 else 8})
          INSERT INTO code_scanning_uploads(id,repo_id,ref_name,commit_sha,sarif,processing_status,error,created_at)
          SELECT 'review-{k}-'||i,1,'{name}','{commit}','{{}}',
          CASE WHEN i%2=1 THEN 'complete' ELSE 'failed' END, 'error-{k}-'||i,'2026-02-01T00:00:00Z' FROM n ORDER BY i"""


def probe(work, url, conn):
    pg = bench.Postgres(url) if postgres else None
    def run(sql):
        if not postgres:
            return conn.execute(sql).fetchall()
        code, text = pg.query(script="SET statement_timeout='60s';\n" + sql + ";\n", timeout=95)
        if code:
            print(re.findall(r'ERROR:\s+([0-9A-Z]{5}): ([^\n]{1,180})', text)[:2])
            raise ValueError("SQL diagnostic failed")
        return text.strip()

    if postgres:
        version=run("SELECT current_setting('server_version_num'),current_setting('fsync'),"
                    "current_setting('synchronous_commit'),current_setting('full_page_writes'),"
                    "current_setting('plan_cache_mode'),current_setting('jit')")
        assert re.fullmatch(r"19\d{4}\|on\|on\|on\|auto\|off", version)
        run("BEGIN;"+";\n".join(fixtures())+";COMMIT")
    else:
        run("PRAGMA foreign_keys=ON")
        run("PRAGMA synchronous=FULL")
        assert [run("PRAGMA "+s)[0][0] for s in ('journal_mode','foreign_keys','synchronous')]==['wal',1,2]
        version=sqlite3.sqlite_version
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for sql in fixtures():
                run(sql)
    result['version']=version
    n=run("SELECT count(*) FROM code_scanning_uploads")
    assert (int(n) if postgres else n[0][0])==35000
    for name in sorted(config['indexes'], reverse=reverse):
        run("DROP INDEX IF EXISTS code_scanning_uploads_review")
        keys = config['indexes'][name]
        if keys:
            run(f"CREATE INDEX code_scanning_uploads_review ON code_scanning_uploads({keys})")
            size = int(run("SELECT pg_relation_size('code_scanning_uploads_review')")) if postgres else run("SELECT sum(pgsize) FROM dbstat WHERE name='code_scanning_uploads_review'")[0][0]
            result['sizes'][name] = size
        run("ANALYZE code_scanning_uploads")
        if conn:
            conn.commit()
        for label in sorted(config['queries'],reverse=reverse):
            sql=config['queries'][label]
            recent=label=='recent'
            for shape,(ref,commits) in variants.items():
                if recent and shape!='typical':
                    continue
                if recent:
                    expected=[[x] for x in shas[::-1][:101]]
                else:
                    expected=[[pull,'failed','error-1-512']]
                    if ref==branch:
                        expected.append([branch,'failed','error-0-512'])
                    if commits:
                        expected.append([merge,'failed',f"error-{3+max(map(shas.index,commits))}-8"])
                    expected.sort()
                item=dict(index=name, label=label, shape=shape, expected=len(expected))
                if postgres:
                    types="bigint,text" if recent else "bigint,text,integer,text,text[]"
                    argref="NULL" if ref is None else f"'{ref}'"
                    vals=f"(1,'{merge}')" if recent else f"(1,'{head}',17,{argref},'{{{','.join(commits)}}}')"
                    stmt=f"PREPARE q({types}) AS {sql};"
                    actual=[x.split('|') for x in run(f"{stmt} EXECUTE q{vals}").splitlines()]
                    paths=[work/f"probe-{i}" for i in range(12)]
                    batch=[stmt]
                    for path in paths:
                        assert re.fullmatch(r"[/a-zA-Z0-9._-]+",str(path))
                        batch.extend([f"\\o {path}",f"EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) EXECUTE q{vals};","\\o"])
                    batch.append("SELECT generic_plans,custom_plans FROM pg_prepared_statements WHERE name='q'")
                    counters=list(map(int,run("\n".join(batch)).split("|")))
                    assert sum(counters)==12
                    plans=[]
                    for path in paths:
                        assert 10<path.stat().st_size<2**20
                        plans.append(json.loads(path.read_bytes())[0])
                        path.unlink()
                    item.update(counters=counters,plan=plans[-1],times=[[p["Planning Time"],p["Execution Time"]] for p in plans])
                else:
                    values=(1,merge) if recent else (1,head,17,ref,json.dumps(commits))
                    bind={str(i+1):v for i,v in enumerate(values)}
                    actual=[list(x) for x in conn.execute(sql,bind)]
                    plan=conn.execute("EXPLAIN QUERY PLAN "+sql,bind).fetchall()
                    progress=[]
                    conn.set_progress_handler(lambda:progress.append(1),100)
                    assert [list(x) for x in conn.execute(sql,bind)]==actual
                    conn.set_progress_handler(None,0)
                    times=[]
                    for _ in range(20):
                        start=time.perf_counter_ns()
                        rows=conn.execute(sql,bind).fetchmany(102)
                        times.append((time.perf_counter_ns()-start)/1e6)
                        assert len(rows)==len(expected)
                    item.update(plan=plan,steps=len(progress),times=times)
                assert expected==actual,(label,shape,actual[:3],expected[:3])
                item['digest']=hashlib.sha256(json.dumps(actual).encode()).hexdigest()
                result['samples'].append(item)
        print(name,len(result['samples']))


def main():
    args=bench.parse_args()
    pg=os.environ.get("GITSERV_TEST_DATABASE_URL")
    assert bool(pg)==postgres and args.binary and not args.url
    with tempfile.TemporaryDirectory() as temp, bench.disposable_database(pg) as url:
        work=Path(temp)
        with bench.serving(args,work,url,work) as (base,_,_):
            bench.local_account(base,"bench0",True,None)
        if postgres:
            probe(work,url,None)
        else:
            path=work/"state"/"gitserv.db"
            with closing(sqlite3.connect(path.as_uri()+"?mode=rw",uri=True,timeout=5)) as conn:
                probe(work,url,conn)
    (out/"plans.json").write_text(json.dumps(result,sort_keys=True)+"\n")


main()