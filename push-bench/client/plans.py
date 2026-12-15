"""Disposable full-schema Codeyard unread badge SQL ceiling diagnostic."""
from contextlib import closing
from pathlib import Path
import subprocess as sp
import select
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
config = json.loads(Path(__file__).with_name("page-sql.json").read_bytes())
result = dict(engine=engine, order=order, revision=os.environ["GITHUB_SHA"],
              run=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
              samples=[])
def sample(work,url,conn,mode):
    pg=bench.Postgres(url) if postgres else None
    def run(sql):
        if postgres:
            code,text=pg.query(script="SET statement_timeout='90s';\n"+sql+";\n",timeout=110)
            if code:
                print(re.findall(r'ERROR:\s+([0-9A-Z]{5}): ([^\n]{1,180})',text)[:2])
                raise ValueError("SQL diagnostic failed")
            return text.strip()
        return '|'.join(str(v) for row in conn.execute(sql).fetchmany(2) for v in row)
    def tx(statements):
        if postgres:
            run("BEGIN;\n"+";\n".join(statements)+";\nCOMMIT")
        else:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                for stmt in statements:conn.execute(stmt)
    if postgres:
        version=run("SELECT current_setting('server_version_num'),current_setting('fsync'),"
                    "current_setting('synchronous_commit'),current_setting('full_page_writes'),"
                    "current_setting('plan_cache_mode'),current_setting('jit')")
        assert re.fullmatch(r"19\d{4}\|on\|on\|on\|auto\|off",version)
    else:
        run("PRAGMA foreign_keys=ON")
        run("PRAGMA synchronous=FULL")
        assert [run("PRAGMA "+k) for k in ("journal_mode","foreign_keys","synchronous")]==["wal","1","2"]
        version=sqlite3.sqlite_version
    assert run("SELECT count(*) FROM repositories")=="0"
    tx(["""WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<64)
      INSERT INTO repositories(owner_user_id,name,disk_path)
      SELECT u.id,'fixture-'||i,'/fixture-'||i||'.git' FROM n JOIN users u ON u.username='bench0'""",
        "INSERT INTO post_receive_repo_capacity(repo_id,pending) SELECT id,0 FROM repositories"])
    assert run("SELECT count(*),min(id),max(id) FROM repositories")=="64|1|64"
    result['version']=version
    # The reference build supplies the schema. Apply the exact blocker view
    # and supporting indexes from the candidate before timing either path.
    tx(config[engine])
    assert run("SELECT count(*) FROM notifications")=="0"
    cases=['empty','read','one','dense','withdrawn','tail','missing','scoped']
    def seed(i,name):
        count=0 if name=='empty' else 2048
        actor=f"badge-{i}"
        yield f"INSERT INTO users(username) VALUES('{actor}')"
        if not count:return
        unread=dict(read=0,one=1,dense=512,withdrawn=512,tail=513,missing=513,scoped=512)[name]
        base=i*10000
        flag="i>1536" if name in ('tail','withdrawn') else "FALSE"
        occurrence="'test:'||i" if name=='missing' else 'NULL'
        occurrence=f"CASE WHEN i>1536 THEN {occurrence} END" if name=='missing' else occurrence
        scope='1+(i-1)%64' if name=='scoped' else '0'
        repo=scope if name=='scoped' else 'NULL'
        yield f"""WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<{count})
            INSERT INTO notifications(id,user_id,repo_id,scope_repository_id,kind,title,read_at,withdrawn_at,occurrence)
            SELECT {base}+i,u.id,{repo},{scope},'test','fixture',
                CASE WHEN i<={count-unread} THEN CURRENT_TIMESTAMP END,
                CASE WHEN {flag} THEN CURRENT_TIMESTAMP END,{occurrence}
            FROM n JOIN users u ON u.username='{actor}'"""
    tx([q for i,name in enumerate(cases,1) for q in seed(i,name)])
    tx(["ANALYZE notifications","ANALYZE users","ANALYZE repositories"])
    assert run("SELECT COUNT(*) FROM notifications")=="14336"
    def probe(label,sql,args):
        if postgres:
            statement="PREPARE q("+",".join(["bigint"]*len(args))+") AS "+sql+";"
            execute="EXECUTE q("+",".join(map(str,args))+")"
            paths=[work/f"plan-{j}" for j in range(12)]
            batch=[statement]
            for path in paths:
                assert re.fullmatch(r"[/a-zA-Z0-9._-]+",str(path))
                batch.extend([f"\\o {path}",f"EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) {execute};","\\o"])
            batch.append("SELECT generic_plans,custom_plans FROM pg_prepared_statements WHERE name='q'")
            counters=list(map(int,run("\n".join(batch)).split("|")))
            assert sum(counters)==len(paths)
            plans=[]
            for path in paths:
                assert 10<path.stat().st_size<2**22
                plans.append(json.loads(path.read_bytes())[0])
                path.unlink()
            def used(node):
                if node.get('Actual Loops') and 'Index Name' in node:yield node['Index Name']
                for child in node.get('Plans',[]):yield from used(child)
            last=plans[-1]["Plan"]
            item=dict(label=label,counters=counters,indexes=sorted(set(used(last))),
                      times=[[p["Planning Time"],p["Execution Time"]] for p in plans],
                      hits=[p["Plan"]["Shared Hit Blocks"] for p in plans],
                      reads=[p["Plan"]["Shared Read Blocks"] for p in plans])
            # Validate answers independently, including generic planning.
            if label=='group':
                def decode(s):return [list(map(int,line.split('|'))) for line in s.splitlines()]
            elif label=='probe':
                def decode(s):return {'t':1,'f':0}[s]
            else:
                def decode(s):return int(s) if s else None
            value=decode(run(statement+execute))
            assert value==decode(run("SET plan_cache_mode=force_generic_plan;"+statement+execute))
        else:
            bind={str(i):v for i,v in enumerate(args,1)}
            text=sql+f" /* {name} {variant} {label} */"
            times=[]
            for j in range(21):
                start=time.perf_counter_ns()
                rows=conn.execute(text,bind).fetchmany(1002)
                times.append((time.perf_counter_ns()-start)/1e6)
                if not j:first=rows
                assert rows==first and len(rows)<1002
            plan=conn.execute("EXPLAIN QUERY PLAN "+text,bind).fetchall()
            steps=0
            def tick():
                nonlocal steps
                steps+=1
                return 0
            conn.set_progress_handler(tick,100)
            try:assert conn.execute(text,bind).fetchmany(1002)==rows
            finally:conn.set_progress_handler(None,0)
            value=[list(r) for r in rows] if label=='group' else rows[0][0]
            item=dict(label=label,plan=plan,times=times,steps=steps)
        stages.append(item)
        return value
    variants=['prior','ceiling','live-probe']
    for i,name in sorted(enumerate(cases,1),reverse=reverse):
        user=int(run(f"SELECT id FROM users WHERE username='badge-{i}'"))
        for variant in (reversed(variants) if reverse else variants):
            stages=[]
            if variant=='prior':
                candidate=probe('probe',config['probe'],[user])
                limit=probe('visible',config['visible'],[user]) if candidate else None
            else:
                limit=probe(variant,config[variant],[user])
            groups=probe('group',config['group'],[user,limit,1001]) if limit is not None else []
            expected=([[j,8] for j in range(1,65)] if name=='scoped' else
                      [[0,512]] if name=='dense' else [[0,1]] if name in ('one','tail','missing') else [])
            assert groups==expected,(name,variant,limit,groups[:2])
            result['samples'].append(dict(name=name,variant=variant,ceiling=limit,groups=groups,stages=stages))
        print(engine,name,len(result['samples']),flush=True)


def main():
    args=bench.parse_args()
    pg=os.environ.get("GITSERV_TEST_DATABASE_URL")
    assert bool(pg)==postgres and args.binary and not args.url
    modes=['badge']
    for mode in (reversed(modes) if reverse else modes):
        print('start',mode)
        with tempfile.TemporaryDirectory() as temp, bench.disposable_database(pg) as url:
            work=Path(temp)
            with bench.serving(args,work,url,work) as (base,_,_):
                bench.local_account(base,"bench0",True,None)
            if postgres:
                sample(work,url,None,mode)
            else:
                path=work/"state"/"gitserv.db"
                with closing(sqlite3.connect(path.as_uri()+"?mode=rw",uri=True,timeout=5)) as conn:
                    sample(work,url,conn,mode)
    (out/"plans.json").write_text(json.dumps(result,sort_keys=True)+"\n")


main()
