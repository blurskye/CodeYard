"""Disposable full-schema Codeyard notification user and default wake lane discovery diagnostic."""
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
    def tx(statements,refuse=False):
        message="Notification backlog is full, retry later"
        if postgres:
            sql="BEGIN;\n"+";\n".join(statements)+";\nCOMMIT"
            if not refuse:
                run(sql)
                return
            code,text=pg.query(script="SET statement_timeout='30s';\n"+sql+";\n",timeout=45)
            assert code and "55000: "+message in text and 'notification_backlog_full' in text, (code,text[-500:])
        else:
            try:
                with conn:
                    conn.execute('BEGIN IMMEDIATE')
                    for s in statements:conn.execute(s)
            except sqlite3.IntegrityError as error:
                assert refuse and error.sqlite_errorcode==1811 and str(error)==message,str(error)
            else:assert not refuse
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
    tx(config[engine])
    if mode=='split':tx(config[engine+'_split'])
    if not postgres:assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
    values=dict(mode=mode,version=version,probes=[],checks=[])
    def measure(label,n,tips,head):
        tx(['ANALYZE notification_fanout','ANALYZE post_receive_pushes'])
        state=run("""SELECT count(*) FILTER (WHERE event_kind IS DISTINCT FROM 'dependency_tip'),
            count(*) FILTER (WHERE event_kind='dependency_tip'),count(DISTINCT gate_push_id)
            FROM notification_fanout WHERE state='pending'""")
        assert state==f"{n}|{tips}|{tips}",state
        values['checks'].append([label,state])
        queries=['users','tips']+(['mixed'] if mode=='shared' else [])
        if reverse:queries.reverse()
        for lane in queries:
            query=config[engine+'_'+lane]
            def read():
                if postgres:
                    rows=run(query)
                    return [r.split('|')[0] for r in rows.splitlines()]
                return [row[0] for row in conn.execute(query).fetchmany(2)]
            eligible=lane if lane!='mixed' else head
            amount=n if eligible=='users' else (0 if label=="tips_deferred" else tips)
            expected=min(16 if postgres else 1,amount)
            got=read()
            assert len(got)==len(set(got))==expected and all(k.startswith('fill:' if eligible=='users' else 'dependency_tip:') for k in got),(label,lane,got)
            times=[]
            if postgres:
                path=work/'probes'
                assert re.fullmatch(r"[/a-zA-Z0-9._-]+",str(path))
                run(f"\\o {path}\n"+("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "+query+";\n")*12+"\\o\nSELECT 1")
                assert 0<path.stat().st_size<2<<20
                text=path.read_text()
                path.unlink()
                dec=json.JSONDecoder()
                offset=0
                for i in range(12):
                    while offset<len(text) and text[offset].isspace():offset+=1
                    data,offset=dec.raw_decode(text,offset)
                    plan,=data
                    root=plan['Plan']
                    assert root['Actual Rows']==expected
                    times.append([plan['Planning Time'],plan['Execution Time'],root['Shared Hit Blocks'],root['Shared Read Blocks']])
                assert not text[offset:].strip()
            else:
                calls=0
                def count():
                    nonlocal calls
                    calls+=1
                    return 0
                conn.set_progress_handler(count,100)
                assert read()==got
                conn.set_progress_handler(None,0)
                plan=dict(callbacks=calls,plan=list(conn.execute('EXPLAIN QUERY PLAN '+query)))
                for _ in range(40):
                    start=time.perf_counter_ns()
                    rows=read()
                    times.append([(time.perf_counter_ns()-start)/1e6])
                    assert rows==got
            assert read()==got
            values['probes'].append([label,lane,got,times,plan])
    measure('empty',0,0,'users')
    for start in range(0,10000,500):
        tx([f"""WITH RECURSIVE n(i) AS (SELECT {start+1} UNION ALL SELECT i+1 FROM n WHERE i<{start+500})
          INSERT INTO notification_fanout(occurrence,repo_id,subject_kind,subject_id,ready_at)
          SELECT 'fill:'||i,1+i%64,'repository',1+i%64,0 FROM n ORDER BY i"""])
    measure('users_only',10000,0,'users')
    # Stage 64 independent accepted default ref updates, one per repo.
    # The queue reservation is synthetic. Retain each gate and its pinned tip.
    now="'2026-08-01T10:00:00.000000Z'"
    tip='a'*40
    refs=json.dumps([dict(reference='refs/heads/main',old='0'*40,new=tip)],separators=(',',':'))
    statements=[]
    for repo in range(1,65):
        job=f'10000000-0001-4000-8000-{repo:012d}'
        context=json.dumps(dict(version=1,repo_id=repo,updates=json.loads(refs),required_objects=[tip]),separators=(',',':'))
        charge=len(refs)+len(context)
        statements.extend([
            f"UPDATE repositories SET post_receive_sequence=1,contribution_version=contribution_version+1 WHERE id={repo}",
            f"""INSERT INTO post_receive_pushes(id,repo_id,actor_id,quorum,sequence,context,reserved_bytes,accepted_limit,
                created_at,next_attempt_at,state,native_receive)
                SELECT '{job}',id,owner_user_id,FALSE,1,'{context}',{charge},{len(refs)},{now},{now},'staged',TRUE FROM repositories WHERE id={repo}""",
            f"UPDATE post_receive_repo_capacity SET pending=pending+1 WHERE repo_id={repo}",
            f"UPDATE post_receive_push_capacity SET pending=pending+1,bytes=bytes+{charge} WHERE id=1",
            f"UPDATE post_receive_pushes SET state='ready',accepted='{refs}',accepted_at={now} WHERE id='{job}' AND state='staged'",
            f"INSERT INTO repository_ref_tips(repo_id,ref,ref_lifetime,sha,generation) VALUES({repo},'refs/heads/main',1,'{tip}',1)",
            config['project'].replace('$1',str(repo)).replace('$2','1').replace('$3',"'main'").replace('$4','FALSE'),
            config[engine+'_notice'].replace('$1',f"'{job}'").replace('$2',str(repo)).replace('$3','1')])
    tx(statements)
    assert run("""SELECT count(*) FROM notification_fanout f JOIN post_receive_pushes p
       ON p.id=f.gate_push_id AND p.repo_id=f.repo_id AND p.sequence=f.subject_generation
       JOIN repository_default_tips d ON d.repo_id=p.repo_id AND d.push_sequence=p.sequence
       JOIN post_receive_object_pins x ON x.repo_id=p.repo_id AND x.sequence=p.sequence AND x.oid=d.sha
       WHERE f.ready_at>0 AND p.state='ready' AND p.accepted_at IS NOT NULL""")=='64'
    # Confirm DB timestamps above, then give each lane a common deterministic
    # deadline. The tie-break test now has an exact order on both engines.
    tx(["UPDATE notification_fanout SET ready_at=1 WHERE event_kind='dependency_tip'"])
    measure('users_first',10000,64,'users')
    tx(["UPDATE notification_fanout SET ready_at=CASE WHEN event_kind='dependency_tip' THEN 0 ELSE 1 END"])
    measure('tips_first',10000,64,'tips')
    tx(["UPDATE notification_fanout SET ready_at=4102444800000 WHERE event_kind='dependency_tip'"])
    measure('tips_deferred',10000,64,'users')
    tx(["UPDATE notification_fanout SET ready_at=0 WHERE event_kind='dependency_tip'",
        "UPDATE notification_fanout SET state='done' WHERE event_kind IS NULL"])
    measure('tips_only',0,64,'tips')
    if not postgres:assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
    result['samples'].append(values)
    print(mode,'complete')

def main():
    args=bench.parse_args()
    pg=os.environ.get("GITSERV_TEST_DATABASE_URL")
    assert bool(pg)==postgres and args.binary and not args.url
    modes=['shared','split']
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
