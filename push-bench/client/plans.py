"""Disposable full-schema Codeyard notification default wake ownership at full notification capacity diagnostic."""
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
    independent=mode=='internal'
    if independent:
        assert run("SELECT count(*) FROM notification_fanout")=="0"
        tx(config[engine])
        if not postgres:assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
    values=dict(scope=scope,mode=mode,version=version,capacity=cap,marks=[],checks=[],states=[])
    counts="SELECT count(*),coalesce(sum(CASE WHEN repo_id=1 THEN 1 ELSE 0 END),0) FROM notification_fanout WHERE state='pending'"
    probe="""INSERT INTO notification_fanout(occurrence,repo_id,subject_kind,subject_id,ready_at)
         VALUES('probe',1,'repository',1,0)"""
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
    notice=config['notice' if independent else 'prior'].replace('$1',f"'{job}'").replace('$2','1').replace('$3','1')
    prepare=[f"UPDATE post_receive_pushes SET state='ready',accepted='{refs}',accepted_at={now} WHERE id='{job}' AND state='staged'",
        f"INSERT INTO repository_ref_tips(repo_id,ref,ref_lifetime,sha,generation) VALUES(1,'refs/heads/main',1,'{tip}',1)",
        config['project'].replace('$1','1').replace('$2','1').replace('$3',"'main'").replace('$4','FALSE')]
    def measure(n):
        prefix=stage+prepare
        before='BEGIN;'+(';'.join(prefix))+';'
        assert run(counts)==f"{n}|{n if scope=='repo' else 0}"
        times=[]
        if postgres:
            path=work/'probes'
            assert re.fullmatch(r"[/a-zA-Z0-9._-]+",str(path))
            locks=run(before+notice+";SELECT count(*) FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory' AND granted;ROLLBACK")
            assert int(locks)>=0
            run(f"\\o {path}\n"+(before+"\nEXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "+notice+";\nROLLBACK;\n")*12+"\\o\nSELECT 1")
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
                for stmt in prefix:conn.execute(stmt)
                start=time.perf_counter_ns()
                cur=conn.execute(notice)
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
        assert count==f"{pending}|{pending if scope=='repo' else notices+(other if phase!='freed' and (not accepted or independent) else 0)}",count
        values['checks'].append([phase,row,count])
    tx(stage)
    verify('staged',0,cap-1,0,0)
    tx([probe])
    verify('competing',0,cap,0,1)
    tx(prepare+[notice],refuse=not independent)
    if not independent:
        verify('seal_refused',0,cap,0,1)
        tx(["UPDATE notification_fanout SET state='done' WHERE occurrence='probe'"])
        verify('freed',0,cap-1,0,1)
        tx(prepare+[notice])
    verify('sealed',1,cap+int(independent),1,1)
    tx([probe.replace("'probe'","'excess'")],refuse=True)
    verify('excess_refused',1,cap+int(independent),1,1)
    if independent:
        # Keep user notices at capacity. Replicate disjoint native receipts
        # and monotonically advance the same ref, including A -> B -> A.
        users="SELECT count(*) FROM notification_fanout WHERE state='pending' AND event_kind IS DISTINCT FROM 'dependency_tip'"
        def ledger():
            return run("""SELECT count(*),
                count(*) FILTER (WHERE state='pending'),count(*) FILTER (WHERE state='superseded'),
                count(*) FILTER (WHERE state='dead'),count(lease_token),sum(attempts),
                count(*) FILTER (WHERE repo_policy_cut<>0 OR block_gen<>0),
                coalesce(max(CASE WHEN state='pending' THEN subject_generation END),0)
                FROM notification_fanout WHERE event_kind='dependency_tip'""")
        def record(label,expected):
            balance=ledger()
            assert expected==balance,(label,balance)
            assert run(users)==str(cap)
            values['states'].append([label,balance])
        record('initial','1|1|0|0|0|0|0|1')
        tx(["UPDATE notification_fanout SET attempts=1,lease_token='held' WHERE event_kind='dependency_tip'"])
        record('leased','1|1|0|0|1|1|0|1')
        def advance(seq,a,b):
            jid=job[:-1]+str(seq)
            after=b*40
            changes=json.dumps([dict(reference='refs/heads/main',old=a*40,new=after)],separators=(',',':'))
            payload=json.dumps(dict(version=1,repo_id=1,updates=json.loads(changes),required_objects=[after if b!='0' else a*40]),separators=(',',':'))
            assert len(payload)+len(changes)==charge
            return [stage[0].replace('sequence=1','sequence='+str(seq)),
                    stage[1].replace(job,jid).replace('FALSE,1,',f'FALSE,{seq},').replace(context,payload),
                    *stage[2:],
                    prepare[0].replace(job,jid).replace(refs,changes),
                    "UPDATE repository_ref_tips SET generation="+str(seq)+",sha="+("NULL" if b=='0' else "'"+after+"'")+" WHERE repo_id=1 AND ref='refs/heads/main'",
                    config['project'].replace('$1','1').replace('$2',str(seq)).replace('$3',"'main'").replace('$4','FALSE'),
                    config['notice'].replace('$1',f"'{jid}'").replace('$2','1').replace('$3',str(seq))]
        turn=advance(2,'a','b')
        tx(turn+[probe.replace("'probe'","'rollback'")],refuse=True)
        record('aborted','1|1|0|0|1|1|0|1')
        verify('rolled_back',1,cap+1,1,1)
        tx(turn)
        record('replaced','2|1|1|0|0|1|0|2')
        tx(["UPDATE notification_fanout SET state='done',lease_token=NULL WHERE occurrence='dependency_tip:1:1' AND state='pending' AND lease_token='held' AND subject_generation=1"])
        record('stale','2|1|1|0|0|1|0|2')
        tx(advance(3,'b','a'))
        record('aba','3|1|2|0|0|1|0|3')
        tx(["UPDATE notification_fanout SET state='dead',error_code='fixture',attempts=101,failed_at=1 WHERE occurrence='dependency_tip:1:3'"])
        tx(advance(4,'a','c'))
        record('retained','4|1|2|1|0|102|0|4')
        tx(advance(5,'c','0'))
        record('deleted','4|0|3|1|0|102|0|0')
        assert run("SELECT push_sequence FROM repository_default_tips WHERE repo_id=1 AND sha IS NULL")=='5'
    result['samples'].append(values)
    print(scope,mode,cap,'complete')

def main():
    args=bench.parse_args()
    pg=os.environ.get("GITSERV_TEST_DATABASE_URL")
    assert bool(pg)==postgres and args.binary and not args.url
    modes=[(s,m) for s in ('repo','global') for m in ('late','internal')]
    for scope,mode in (reversed(modes) if reverse else modes):
        print('start',mode)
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
    (out/"plans.json").write_text(json.dumps(result,sort_keys=True)+"\n")


main()
