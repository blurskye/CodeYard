"""Disposable full-schema Codeyard discussion order, late hydration and partial indexes diagnostic."""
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
    assert run("SELECT count(*) FROM discussion_comments")=="0"
    def insert(start,count,disc,parent):
        # Monotone chunks with ties and slightly out-of-order events within each chunk.
        second="((i/32)*32+((i*7)%32)/4)"
        stamp=(f"TIMESTAMPTZ '2024-01-01T00:00:00Z' + {second}*INTERVAL '1 second'" if postgres else
               f"strftime('%Y-%m-%dT%H:%M:%f000Z','2024-01-01','+'||{second}||' seconds')")
        return f"""WITH RECURSIVE n(i) AS (SELECT {start} UNION ALL SELECT i+1 FROM n WHERE i<{start+count-1})
            INSERT INTO discussion_comments(id,discussion_id,author_id,body,reply_to_id,is_deleted,created_at)
            SELECT i,{disc},u.id,CASE WHEN i%13=0 THEN '' ELSE '{'x'*160}' END,{parent},i%13=0,{stamp}
            FROM n JOIN users u ON u.username='bench0'"""
    tx(["INSERT INTO discussion_categories(id,repo_id,name,slug,emoji,description) VALUES(1,1,'General','general','x','')",
        """INSERT INTO discussions(id,repo_id,number,title,body,author_id,category_id)
           SELECT i,1,i,'Thread','',u.id,1 FROM (SELECT 1 AS i UNION ALL SELECT 2 UNION ALL SELECT 3) n
           JOIN users u ON u.username='bench0'""",
        insert(1,16384,1,'NULL'),insert(16385,8192,1,'1'),insert(24577,8192,1,'i-24575'),
        insert(32769,8,2,'NULL')])
    assert run("SELECT count(*),min(id),max(id) FROM discussion_comments")=="32776|1|32776"
    if postgres:run('VACUUM (ANALYZE) discussion_comments')
    result['sizes']={}
    def probe(label,sql,args):
        if postgres:
            statement="PREPARE q("+",".join(["bigint"]*len(args))+") AS "+sql+";"
            execute="EXECUTE q("+",".join(('NULL' if x is None else str(x) for x in args))+")"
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
            def walk(node):
                yield node
                for child in node.get('Plans',[]):yield from walk(child)
            def used(node):
                if node.get('Actual Loops') and 'Index Name' in node:yield node['Index Name']
                for child in node.get('Plans',[]):yield from used(child)
            last=plans[-1]["Plan"]
            item=dict(label=label,counters=counters,indexes=sorted(set(used(last))),
                      times=[[p["Planning Time"],p["Execution Time"]] for p in plans],
                      nodes=[n["Node Type"] for n in walk(last) if n.get("Actual Loops")],
                      hits=[p["Plan"]["Shared Hit Blocks"] for p in plans],
                      reads=[p["Plan"]["Shared Read Blocks"] for p in plans])
            # Validate answers independently, including generic planning.
            def decode(text):
                if label=='count':return list(map(int,text.split('|')))
                return [int(line.split('|',1)[0]) for line in text.splitlines()]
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
            value=list(rows[0]) if label=='count' else [r[0] for r in rows]
            item=dict(label=label,plan=plan,times=times,steps=steps)
        stages.append(item)
        return value
    cases=[('empty',3,None,0),('tiny',2,None,0),('root',1,None,0),('deep',1,None,15000),
           ('hot',1,1,0),('hot-deep',1,1,8000),('single',1,2,0),('absent',1,16000,0)]
    modes=['cover','partial']
    for mode in (reversed(modes) if reverse else modes):
        tx(['DROP INDEX discussion_comments_thread','DROP INDEX discussion_comments_reply',
            'DROP INDEX IF EXISTS discussion_comments_parent',*config[engine][mode],'ANALYZE discussion_comments'])
        names=['thread','reply']+(['parent'] if mode=='partial' else [])
        sizes=[int(run(f"SELECT pg_relation_size('discussion_comments_{n}')" if postgres else
                       f"SELECT sum(pgsize) FROM dbstat WHERE name='discussion_comments_{n}'")) for n in names]
        assert min(sizes)>0
        result['sizes'][mode]=sizes
        variants=['page','leading','narrow'] if mode=='cover' else ['page','narrow']
        for name,disc,parent,offset in (reversed(cases) if reverse else cases):
            ids=(range(32769,32777) if disc==2 else range(1,16385) if disc==1 and parent is None
                 else range(16385,24577) if parent==1 else [24577] if parent==2 else [])
            expected=[len(ids),sum(i%13!=0 for i in ids)]
            keys=sorted(ids,key=lambda i:(32*(i//32)+((i*7)%32)//4,i))[offset:offset+32]
            for variant in (reversed(variants) if reverse else variants):
                stages=[]
                kind='root' if parent is None else 'reply'
                args=[disc] if kind=='root' else [disc,parent]
                counts=probe('count',config[kind]['count' if variant=='page' else 'filtered'],args)
                assert counts==expected,(name,variant,counts,expected)
                page=probe('page',config[kind][variant],args+[32,offset])
                assert page==keys,(name,variant,page,keys)
                result['samples'].append(dict(name=name,variant=mode+"-"+variant,counts=counts,ids=page,stages=stages))
        print(engine,mode,len(result['samples']),flush=True)


def main():
    args=bench.parse_args()
    pg=os.environ.get("GITSERV_TEST_DATABASE_URL")
    assert bool(pg)==postgres and args.binary and not args.url
    modes=['threads']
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
