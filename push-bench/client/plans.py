"""Disposable full-schema Codeyard latest-only dependency scheduler write-cost diagnostic."""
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
    tx(config[engine])
    # Compare the transient scheduler only. No user row changes or worker
    # effects. The receipt, tip and lease must still agree at every step.
    tx(config[engine+'_split'])
    native=mode=='fanout'
    inline=mode=='inline'
    table='notification_fanout' if native else ('repository_default_tips' if inline else 'tip_work')
    if not native:
        tx(['DROP TRIGGER supersede_dependency_tip'+(' ON repository_default_tips' if postgres else '')])
        cols=['wake_gate TEXT REFERENCES post_receive_pushes(id) ON DELETE RESTRICT',
              'wake_due BIGINT CHECK(wake_due>=0)',
              'wake_token TEXT CHECK(length(wake_token)=36)',
              'wake_attempts BIGINT NOT NULL DEFAULT 0 CHECK(wake_attempts>=0)']
        if inline:
            tx(['ALTER TABLE repository_default_tips ADD COLUMN '+c for c in cols])
        else:
            tx(["CREATE TABLE tip_work(repo_id "+("BIGINT" if postgres else "INTEGER")+
                " PRIMARY KEY REFERENCES repositories(id) ON DELETE CASCADE,push_sequence BIGINT NOT NULL CHECK(push_sequence>0),"+
                ','.join(cols)+")"])
            if postgres:
                tx(["CREATE TRIGGER tip_work_move_guard BEFORE INSERT OR UPDATE OR DELETE ON tip_work FOR EACH ROW EXECUTE FUNCTION account_move_guard('repo_id:r')"])
        tx([f'CREATE INDEX tip_work_due ON {table}(wake_due,repo_id) WHERE wake_due IS NOT NULL',
            f'CREATE INDEX tip_work_gate ON {table}(wake_gate) WHERE wake_gate IS NOT NULL'])
    if not postgres:
        assert run('PRAGMA wal_autocheckpoint=0')=='0'
        wal=work/'state'/'gitserv.db-wal'
        page=int(run('PRAGMA page_size'))
    clock=("CAST(EXTRACT(EPOCH FROM statement_timestamp())*1000 AS BIGINT)" if postgres else
           "CAST((julianday('now')-2440587.5)*86400000 AS INTEGER)")
    project=config['project']
    if inline:
        gate="t.sha IS NOT NULL AND NOT r.is_stub AND NOT r.is_gist"
        project=project.replace('ref_lifetime,generation)','ref_lifetime,generation,wake_gate,wake_due)').replace(
            't.ref_lifetime,t.generation\n',f't.ref_lifetime,t.generation,CASE WHEN {gate} THEN $5 END,CASE WHEN {gate} THEN {clock} END\n').replace(
            'generation=excluded.generation\n', 'generation=excluded.generation,wake_gate=excluded.wake_gate,wake_due=excluded.wake_due,wake_token=NULL,wake_attempts=0\n')
        assert '$5' in project and 'wake_gate=excluded' in project
    def bind(q,*vals):
        for i,v in enumerate(vals,1):q=q.replace('$'+str(i),str(v))
        assert '$' not in q
        return q
    gate='gate_push_id' if native else 'wake_gate'
    seq='subject_generation' if native else 'push_sequence'
    token='lease_token' if native else 'wake_token'
    due='ready_at' if native else 'wake_due'
    attempts='attempts' if native else 'wake_attempts'
    active="state='pending' AND event_kind='dependency_tip'" if native else "wake_due IS NOT NULL"
    valid=f"""EXISTS(SELECT 1 FROM post_receive_pushes p WHERE p.id={table}.{gate}
               AND p.repo_id={table}.repo_id AND p.sequence={table}.{seq}
               AND p.state IN ('ready','profiles','done','dead') AND p.accepted_at IS NOT NULL
               AND (substr(p.accepted,1,1)='[' OR (p.state='done' AND p.accepted='0')))"""
    def job(i,n):return f"'10000000-0001-4000-8000-{n:06d}{i:06d}'"
    def sha(n):return f'{n:040x}'
    def lease(n):return f"'00000000-0000-4000-8000-{n:012d}'"
    def seed(i,n):
        refs=json.dumps([dict(reference='refs/heads/main',old=sha(n-1),new=sha(n))],separators=(',',':'))
        context=json.dumps(dict(version=1,repo_id=i,updates=json.loads(refs),required_objects=[sha(n)]),separators=(',',':'))
        charge=len(context)+len(refs)
        return [f"UPDATE repositories SET post_receive_sequence={n},contribution_version=contribution_version+1 WHERE id={i}",
                f"""INSERT INTO post_receive_pushes(id,repo_id,actor_id,quorum,sequence,context,reserved_bytes,accepted_limit,
                   created_at,next_attempt_at,state,native_receive)
                   SELECT {job(i,n)},id,owner_user_id,FALSE,{n},'{context}',{charge},{len(refs)},
                   '2026-08-01T10:00:00.000000Z','2026-08-01T10:00:00.000000Z','staged',TRUE FROM repositories WHERE id={i}""",
                f"UPDATE post_receive_repo_capacity SET pending=pending+1 WHERE repo_id={i}",
                f"UPDATE post_receive_push_capacity SET pending=pending+1,bytes=bytes+{charge} WHERE id=1",
                f"UPDATE post_receive_pushes SET state='ready',accepted='{refs}',accepted_at=created_at WHERE id={job(i,n)} AND state='staged'"]
    def seal(i,n):
        q=[f"""INSERT INTO repository_ref_tips(repo_id,ref,ref_lifetime,sha,generation)
                 VALUES({i},'refs/heads/main',1,'{sha(n)}',{n}) ON CONFLICT(repo_id,ref)
                 DO UPDATE SET generation=excluded.generation,sha=excluded.sha
                 WHERE repository_ref_tips.generation<excluded.generation""",
           bind(project,i,n,"'main'",'FALSE',job(i,n))]
        if native:q.append(bind(config[engine+'_notice'],job(i,n),i,n))
        elif not inline:
            q.append(f"""INSERT INTO tip_work(repo_id,push_sequence,wake_gate,wake_due)
                SELECT r.id,d.push_sequence,{job(i,n)},{clock} FROM repository_default_tips d JOIN repositories r ON r.id=d.repo_id
                WHERE r.id={i} AND d.push_sequence={n} AND d.sha IS NOT NULL AND NOT r.is_stub AND NOT r.is_gist
                ON CONFLICT(repo_id) DO UPDATE SET push_sequence=excluded.push_sequence,wake_gate=excluded.wake_gate,
                  wake_due=excluded.wake_due,wake_token=NULL,wake_attempts=0 WHERE tip_work.push_sequence<excluded.push_sequence""")
        return q
    def key(i,n):
        return (f"occurrence='dependency_tip:{i}:{n}' AND " if native else '')+f"repo_id={i} AND {seq}={n} AND {active}"
    def claim(i,n):
        return [f"""UPDATE {table} SET {token}={lease(n)},{attempts}={attempts}+1,{due}={clock}+60000
             WHERE {key(i,n)} AND {due}<={clock} AND {valid}"""]
    def finish(i,n,old=None):
        done="state='done',lease_token=NULL" if native else "wake_gate=NULL,wake_token=NULL,wake_due=NULL,wake_attempts=0"
        return [f"UPDATE {table} SET {done} WHERE {key(i,n)} AND {token}={lease(old or n)}"]
    def state(n,expected):
        v=run(f"""SELECT count(*),coalesce(sum({attempts}),0),count({token}),count(DISTINCT {gate})
                 FROM {table} WHERE {active}""")
        count=0 if expected=='clear' else 64
        claimed=64 if expected=='leased' else 0
        assert v==f'{count}|{claimed}|{claimed}|{count}',(n,expected,v)
        match=run(f"""SELECT count(*) FROM {table} WHERE {active} AND {seq}={n}
            AND {due}>0 AND {valid} AND EXISTS(SELECT 1 FROM repository_default_tips d
            WHERE d.repo_id={table}.repo_id AND d.push_sequence={table}.{seq} AND d.sha='{sha(n)}')""")
        assert int(match)==count
        return [n,expected,v,int(match)]
    def measure(batch):
        if postgres:
            sql="SELECT pg_current_wal_insert_lsn(),clock_timestamp() \\gset\n"
            sql+=''.join('BEGIN;\n'+';\n'.join(q)+';\nCOMMIT;\n' for q in batch)
            sql+="SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),:'pg_current_wal_insert_lsn'),extract(epoch FROM clock_timestamp()-:'clock_timestamp'::timestamptz)*1000"
            raw=run(sql).split('|')
            amount,elapsed=int(raw[0]),float(raw[1])
        else:
            assert run('PRAGMA wal_checkpoint(TRUNCATE)')=='0|0|0'
            start=time.perf_counter_ns()
            for q in batch:tx(q)
            elapsed=(time.perf_counter_ns()-start)/1e6
            amount=wal.stat().st_size-32
            assert amount%(page+24)==0
        assert amount>0 and 0<elapsed<90000
        return [amount,elapsed,len(batch)]
    def rollback(q):
        if postgres:run("BEGIN;\n"+";\n".join(q)+";\nROLLBACK")
        else:
            conn.execute('BEGIN IMMEDIATE')
            try:
                for stmt in q:conn.execute(stmt)
            finally:conn.rollback()
    def storage():
        names=['notification_fanout','repository_default_tips']+(['tip_work'] if mode=='side' else [])
        if postgres:return sum(int(run(f"SELECT pg_total_relation_size('{name}')")) for name in names)
        return sum(int(run(f"""SELECT coalesce(sum(pgsize),0) FROM dbstat
             WHERE name IN (SELECT name FROM sqlite_schema WHERE tbl_name='{name}')""")) for name in names)
    rows=range(1,65)
    evidence=dict(mode=mode,version=version,rounds=[])
    for n in range(1,17):
        # Prebook each gate and its pin; only the ref projection and scheduling
        # writes, not admission, delivery or the scan itself, are timed below.
        tx([stmt for i in rows for stmt in seed(i,n)])
        if n==2:
            rollback(seal(1,n))
            assert state(1,'leased')[3]==64
        stages=[]
        for name,operation,expect in [('arm',seal,'armed'),('claim',claim,'leased'),('finish',finish,'clear')]:
            if n<=8 and name=='finish':continue
            metrics=measure([operation(i,n) for i in rows])
            stages.append([name,metrics,state(n,expect)])
            if name=='claim' and n==2:
                tx(finish(1,1)+finish(1,2,1))
                assert state(2,'leased')[3]==64
        total=64*n
        assert int(run(f"SELECT count(*) FROM repository_default_tips WHERE push_sequence={n} AND sha='{sha(n)}'"))==64
        inventory=run("""SELECT count(*),sum(reserved_bytes),(SELECT count(*) FROM post_receive_object_pins),
            (SELECT sum(pending) FROM post_receive_push_capacity),(SELECT sum(bytes) FROM post_receive_push_capacity),
            (SELECT sum(pending) FROM post_receive_repo_capacity) FROM post_receive_pushes WHERE state='ready'""")
        a,b,c,d,e,f=map(int,inventory.split('|'))
        assert a==c==d==f==total and 0<b==e
        history=run("""SELECT count(*),count(*) FILTER (WHERE state='superseded'),count(*) FILTER (WHERE state='done')
            FROM notification_fanout WHERE event_kind='dependency_tip'""")
        assert history==(f'{total}|{64*min(n-1,8)}|{64*max(0,n-8)}' if native else '0|0|0')
        assert int(run(f"SELECT count(*) FROM {table}"))==(total if native else 64)
        evidence['rounds'].append([n,stages,inventory,history,storage()])
    if not postgres:assert conn.execute('PRAGMA foreign_key_check').fetchone() is None
    result['samples'].append(evidence)
    print(mode,'completed',total,'projections')


def main():
    args=bench.parse_args()
    pg=os.environ.get("GITSERV_TEST_DATABASE_URL")
    assert bool(pg)==postgres and args.binary and not args.url
    modes=['fanout','side','inline']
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
