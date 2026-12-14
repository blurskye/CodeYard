"""Disposable full-schema Codeyard notification capacity and sealing diagnostic."""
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
config = json.loads(Path(__file__).with_name("page-sql.json").read_bytes())
result = dict(engine=engine, order=order, revision=os.environ["GITHUB_SHA"],
              run=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
              samples=[])
def sample(work,url,conn,scope,mode):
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
    cap=256 if scope=='repo' else 10000
    target='1' if scope=='repo' else '(2+i%63)'
    held=mode=='early'
    values=dict(scope=scope,mode=mode,version=version,capacity=cap,marks=[],checks=[])
    counts="SELECT count(*),coalesce(sum(CASE WHEN repo_id=1 THEN 1 ELSE 0 END),0) FROM notification_fanout WHERE state='pending'"
    probe="""INSERT INTO notification_fanout(occurrence,repo_id,subject_kind,subject_id,ready_at)
         VALUES('probe',1,'repository',1,0)"""
    def measure(n):
        assert run(counts)==f"{n}|{n if scope=='repo' else 0}"
        times=[]
        if postgres:
            path=work/'probes'
            assert re.fullmatch(r"[/a-zA-Z0-9._-]+",str(path))
            locks=run("BEGIN;"+probe+";SELECT count(*) FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory' AND granted;ROLLBACK")
            assert int(locks)>0
            run(f"\\o {path}\n"+("BEGIN;\nEXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "+probe+";\nROLLBACK;\n")*12+"\\o\nSELECT 1")
            assert 0<path.stat().st_size<2<<20
            text=path.read_text()
            path.unlink()
            dec=json.JSONDecoder()
            offset=0
            for i in range(12):
                while offset<len(text) and text[offset].isspace():offset+=1
                data,offset=dec.raw_decode(text,offset)
                plan,=data
                trigger,=[t for t in plan["Triggers"] if t["Trigger Name"]=="notification_fanout_capacity"]
                assert trigger['Calls']==1
                times.append([plan['Planning Time'],plan['Execution Time'],trigger['Time'],plan['Plan']['Shared Hit Blocks'],plan['Plan']['Shared Read Blocks']])
            assert not text[offset:].strip()
            values['marks'].append([n,times,int(locks),plan])
        else:
            def once():
                conn.execute("BEGIN IMMEDIATE")
                start=time.perf_counter_ns()
                cur=conn.execute(probe)
                t=(time.perf_counter_ns()-start)/1e6
                assert cur.rowcount==1
                conn.rollback()
                return t
            calls=0
            def count():
                nonlocal calls
                calls+=1
                return 0
            conn.set_progress_handler(count,100)
            once()
            conn.set_progress_handler(None,0)
            times=[once() for _ in range(20)]
            values['marks'].append([n,times,calls,[]])
        assert run(counts)==f"{n}|{n if scope=='repo' else 0}"
    at=0
    for n in (0,cap//2,cap-1):
        while at<n:
            stop=min(at+500,n)
            tx([f"""WITH RECURSIVE seq(i) AS (SELECT {at+1} UNION ALL SELECT i+1 FROM seq WHERE i<{stop})
                 INSERT INTO notification_fanout(occurrence,repo_id,subject_kind,subject_id,ready_at)
                 SELECT 'fill:'||i,{target},'repository',{target},0 FROM seq ORDER BY i"""])
            at=stop
        tx(['ANALYZE notification_fanout'])
        measure(n)
    job='10000000-0001-4000-8000-000000000001'
    now="'2026-08-01T10:00:00.000000Z'"
    old='0'*40
    tip='a'*40
    refs=json.dumps([dict(reference='refs/heads/main',old=old,new=tip)],separators=(',',':'))
    context=json.dumps(dict(version=1,repo_id=1,updates=json.loads(refs),required_objects=[tip]),separators=(',',':'))
    charge=len(refs)+len(context)
    stage=["UPDATE repositories SET post_receive_sequence=1,contribution_version=contribution_version+1 WHERE id=1",
        f"""INSERT INTO post_receive_pushes(id,repo_id,actor_id,quorum,sequence,context,reserved_bytes,accepted_limit,
            created_at,next_attempt_at,state,native_receive)
            SELECT '{job}',1,owner_user_id,FALSE,1,'{context}',{charge},{len(refs)},{now},{now},'staged',TRUE FROM repositories WHERE id=1""",
        "UPDATE post_receive_repo_capacity SET pending=pending+1 WHERE repo_id=1",
        f"UPDATE post_receive_push_capacity SET pending=pending+1,bytes=bytes+{charge} WHERE id=1"]
    reserve=f"""INSERT INTO notification_fanout(occurrence,repo_id,subject_kind,subject_id,subject_generation,gate_push_id,event_kind,ready_at)
          VALUES('dependency_tip:1:1',1,'repository',1,1,'{job}','dependency_tip',9223372036854775807)"""
    if held:stage.append(reserve)
    notice=config['notice'].replace('$1',f"'{job}'").replace('$2','1').replace('$3','1')
    prepare=[f"UPDATE post_receive_pushes SET state='ready',accepted='{refs}',accepted_at={now} WHERE id='{job}' AND state='staged'",
        f"INSERT INTO repository_ref_tips(repo_id,ref,ref_lifetime,sha,generation) VALUES(1,'refs/heads/main',1,'{tip}',1)",
        config['project'].replace('$1','1').replace('$2','1').replace('$3',"'main'").replace('$4','FALSE')]
    if held:
        action=f"""UPDATE notification_fanout SET ready_at=0 WHERE occurrence='dependency_tip:1:1'
             AND gate_push_id='{job}' AND repo_id=1 AND subject_generation=1 AND event_kind='dependency_tip'
             AND state='pending' AND ready_at=9223372036854775807 AND EXISTS(
             SELECT 1 FROM repository_default_tips d WHERE d.repo_id=1 AND d.push_sequence=1 AND d.sha IS NOT NULL)"""
    else:action=notice
    def verify(phase,accepted,pending,notices,other):
        q=f"""SELECT state,CASE WHEN accepted IS NOT NULL AND accepted_at IS NOT NULL THEN 1 ELSE 0 END,
           (SELECT count(*) FROM repository_ref_tips WHERE repo_id=1 AND sha='{tip}'),
           (SELECT count(*) FROM repository_default_tips WHERE repo_id=1 AND sha='{tip}' AND push_sequence=1),
           (SELECT count(*) FROM notification_fanout WHERE gate_push_id=p.id AND event_kind='dependency_tip'),
           (SELECT count(*) FROM notification_fanout WHERE gate_push_id=p.id AND ready_at=0),
           (SELECT count(*) FROM notification_fanout WHERE occurrence='probe'),
           (SELECT count(*) FROM post_receive_object_pins WHERE repo_id=1 AND sequence=1 AND oid='{tip}'),
           (SELECT pending FROM post_receive_repo_capacity WHERE repo_id=1),
           (SELECT sum(pending) FROM post_receive_push_capacity),
           (SELECT sum(bytes) FROM post_receive_push_capacity)
            FROM post_receive_pushes p WHERE p.id='{job}'"""
        row=run(q).split('|')
        assert row[0]==('ready' if accepted else 'staged')
        assert list(map(int,row[1:]))==[accepted,accepted,accepted,notices,accepted,other,1,1,1,charge],row
        count=run(counts)
        assert count==f"{pending}|{pending if scope=='repo' else notices+(other if phase!='freed' and not accepted else 0)}",count
        values['checks'].append([phase,row,count])
    tx(stage)
    verify('staged',0,cap-1+int(held),int(held),0)
    tx([probe],refuse=held)
    verify('competing',0,cap,int(held),int(not held))
    tx(prepare+[action],refuse=not held)
    if not held:
        verify('seal_refused',0,cap,0,1)
        tx(["UPDATE notification_fanout SET state='done' WHERE occurrence='probe'"])
        verify('freed',0,cap-1,0,1)
        tx(prepare+[action])
    verify('sealed',1,cap,1,int(not held))
    tx([notice])
    verify('duplicate',1,cap,1,int(not held))
    tx([probe.replace("'probe'","'excess'")],refuse=True)
    verify('excess_refused',1,cap,1,int(not held))
    result['samples'].append(values)
    print(scope,mode,cap,'complete')
def main():
    args=bench.parse_args()
    pg=os.environ.get("GITSERV_TEST_DATABASE_URL")
    assert bool(pg)==postgres and args.binary and not args.url
    pairs=[(s,m) for s in ('repo','global') for m in ('late','early')]
    for scope,mode in (reversed(pairs) if reverse else pairs):
        print('start',scope,mode)
        with tempfile.TemporaryDirectory() as temp, bench.disposable_database(pg) as url:
            work=Path(temp)
            with bench.serving(args,work,url,work) as (base,_,_):
                bench.local_account(base,"bench0",True,None)
            if postgres:
                sample(work,url,None,scope,mode)
            else:
                path=work/"state"/"gitserv.db"
                with closing(sqlite3.connect(path.as_uri()+"?mode=rw",uri=True,timeout=5)) as conn:
                    sample(work,url,conn,scope,mode)
    (out/"plans.json").write_text(json.dumps(result,sort_keys=True)+"\\n")


main()
