"""Disposable full-schema Codeyard notification concurrent completions and final-slot retries diagnostic."""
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
    values=dict(mode=mode,version=version,marks=[],checks=[],locks=[],writes=[],rebuild=[],damage=[],cycles=[],release=[],retry=[])
    parts={'scan':0,'single':1,'signed':16,'credits':16,'keys':1,'slots':1}[mode]
    signed=mode=='signed'
    flexible=mode in ('signed','credits')
    layout=config[mode if flexible else engine]
    compact=mode in ('keys','slots')
    if parts:
        tx(layout['ddl'])
    tx(["INSERT INTO organizations(name) VALUES('fixture-org')"])
    assert run("SELECT id FROM organizations WHERE name='fixture-org'")=="1"
    counts="SELECT count(*),coalesce(sum(CASE WHEN repo_id=1 THEN 1 ELSE 0 END),0) FROM notification_fanout WHERE state='pending'"
    def check(phase,n):
        actual=run(counts)
        assert int(actual.split('|')[0])==n,(phase,n,actual)
        ledger=''
        if flexible:
            assert run(layout['NOTIFICATION_MISMATCH'])=='0'
            ledger=run("SELECT count(*),sum(pending),sum(625),0 FROM notification_fanout_budget")
            assert ledger==f'16|{n}|10000|0'
        elif mode=='slots':
            projected="""SELECT org_id IS NOT NULL,coalesce(repo_id,org_id),count(*)
                         FROM notification_fanout WHERE state='pending' GROUP BY 1,2"""
            exact="SELECT organization,scope,count(*) FROM notification_fanout_budget GROUP BY 1,2"
            assert run("SELECT count(*) FROM ("+projected+" EXCEPT "+exact+")")=='0'
            assert run("SELECT count(*) FROM ("+exact+" EXCEPT "+projected+")")=='0'
            assert run("SELECT count(*) FROM ("+exact+" HAVING min(slot)<>1 OR max(slot)<>count(*))")=='0'
            ledger=run("SELECT count(*) FROM notification_fanout_budget")
            assert ledger==str(n)
        elif compact:
            projected="""SELECT org_id IS NOT NULL,coalesce(repo_id,org_id),occurrence
                         FROM notification_fanout WHERE state='pending'"""
            exact="SELECT organization,scope,occurrence FROM notification_fanout_budget"
            assert run("SELECT count(*) FROM ("+projected+" EXCEPT "+exact+")")=='0'
            assert run("SELECT count(*) FROM ("+exact+" EXCEPT "+projected+")")=='0'
            ledger=run("SELECT count(*) FROM notification_fanout_budget")
            assert ledger==str(n)
        elif parts:
            ledger=run(f"""WITH occupied AS (SELECT coalesce(repo_id,org_id)%{parts} AS slot,count(*) AS cnt
                 FROM notification_fanout WHERE state='pending' GROUP BY coalesce(repo_id,org_id)%{parts})
                 SELECT count(*),sum(b.pending),sum(b.budget),sum(abs(b.pending-coalesce(o.cnt,0)))
                 FROM notification_fanout_budget b LEFT JOIN occupied o ON b.id=o.slot""")
            assert ledger==f'{parts}|{n}|10000|0',(phase,ledger)
        values['checks'].append([phase,actual,ledger])
    def event(key,repo=1,org=False):
        col='org_id' if org else 'repo_id'
        return f"""INSERT INTO notification_fanout(occurrence,{col},subject_kind,subject_id,ready_at)
                    VALUES('{key}',{repo},'repository',{repo},0)"""
    def competition(phase,occupied):
        if not postgres:
            with closing(sqlite3.connect(work/'state'/'gitserv.db',timeout=0.1)) as rival:
                conn.execute('BEGIN IMMEDIATE')
                try:
                    conn.execute(event('hold'))
                    try:rival.execute('BEGIN IMMEDIATE')
                    except sqlite3.OperationalError as ex:assert ex.sqlite_errorcode==5
                    else:raise AssertionError('second SQLite writer')
                finally:conn.rollback()
            values['locks'].append([phase,'busy'])
        else:
            args=['psql','--dbname='+pg.url,'-XAtq','-v','ON_ERROR_STOP=1']
            with sp.Popen(args,env=pg.env,stdin=sp.PIPE,stdout=sp.PIPE,stderr=sp.DEVNULL) as proc:
                try:
                    proc.stdin.write(("SET idle_in_transaction_session_timeout='25s'; SET statement_timeout='12s'; BEGIN;"+
                                      event('hold')+"; SELECT 'held';\n").encode())
                    proc.stdin.flush()
                    assert select.select([proc.stdout],[],[],15)[0] and proc.stdout.readline()==b'held\n'
                    for other in ((1,2,17) if phase=='local-last' else (2,17)):
                        code,text=pg.query(script="SET lock_timeout='400ms'; SET statement_timeout='3s'; BEGIN;\n"+
                                           event('rival',other)+"; SELECT 'ok'; ROLLBACK;\n",timeout=5)
                        if code:
                            assert '55P03:' in text,text[-400:]
                            label='busy' if 'Notification credits are busy' in text else 'blocked'
                        else:
                            assert text.strip()=='ok'
                            label='entered'
                        values['locks'].append([phase,other,label])
                    tail,_=proc.communicate(b"SELECT count(*) FROM notification_fanout WHERE occurrence='hold'; ROLLBACK;\n",timeout=6)
                    assert proc.returncode==0 and tail.strip()==b'1'
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=4)
        check('concurrent-'+phase,occupied)
    probe=event('probe')
    def measure(scope,n):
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
            values['marks'].append([scope,n,times,int(locks),plan])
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
            values['marks'].append([scope,n,times,calls,[]])
        assert run(counts)==f"{n}|{n if scope=='repo' else 0}"
    def populate(a,b,repo,key='fill',org=False):
        col='org_id' if org else 'repo_id'
        return f"""WITH RECURSIVE seq(i) AS (SELECT {a} UNION ALL SELECT i+1 FROM seq WHERE i<{b})
                 INSERT INTO notification_fanout(occurrence,{col},subject_kind,subject_id,ready_at)
                 SELECT '{key}:'||i,{repo},'repository',{repo},0 FROM seq ORDER BY i"""
    def data_writes(phase,cmds):
        if postgres:
            wal=run("SELECT pg_current_wal_insert_lsn() AS start \\gset\n"+
                    '\n'.join('BEGIN;'+cmd+'; COMMIT;' for cmd in cmds)+
                    "\nSELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),:'start')")
            amount=int(wal)
        else:
            assert run('PRAGMA wal_checkpoint(TRUNCATE)')=='0|0|0'
            for cmd in cmds:tx([cmd])
            amount=(work/'state'/'gitserv.db-wal').stat().st_size-32
            assert amount%4120==0
        assert amount>0
        values['writes'].append([phase,len(cmds),amount])
    check('clean',0)
    competition('empty',0)
    data_writes('add',[event(f'one:{i}',i) for i in range(1,65)])
    check('individual',64)
    data_writes('finish',[f"UPDATE notification_fanout SET state='done' WHERE occurrence='one:{i}'" for i in range(1,65)])
    check('completed',0)
    tx(["DELETE FROM notification_fanout"])
    tx(['ANALYZE notification_fanout'])
    measure('global',0)
    tx([populate(1,255,'1','repo')])
    measure('repo',255)
    # A same-scope competitor while its 256th slot is held; no writer may cross the cap.
    competition('local-last',255)
    tx([event('last'),event('overflow')],refuse=True)
    check('multi-rollback',255)
    tx([event('last')])
    tx([event('last')+' ON CONFLICT(occurrence) DO NOTHING'])
    tx([event('overflow')],refuse=True)
    check('repo-full',256)
    tx([populate(1,256,'1','org',True)])
    tx([event('org-overflow',org=True)],refuse=True)
    check('org-full',512)
    tx(["DELETE FROM organizations WHERE id=1"])
    check('org-cascade',256)
    tx(["UPDATE notification_fanout SET state='dead',error_code='fixture' WHERE occurrence='last'",event('reused')])
    check('dead-reuse',256)
    if parts:
        tx(["UPDATE notification_fanout SET state='pending',error_code=NULL WHERE occurrence='last'"],refuse=True)
        check('requeue-refused',256)
        tx(["UPDATE notification_fanout SET state='cancelled' WHERE occurrence='reused'",
            "UPDATE notification_fanout SET state='pending',error_code=NULL WHERE occurrence='last'"])
        check('requeue',256)
    tx(["DELETE FROM notification_fanout"])
    check('cleared',0)
    at=0
    for n in (5000,9999):
        while at<n:
            stop=min(at+500,n)
            tx([populate(at+1,stop,'(2+i%63)')])
            at=stop
        tx(['ANALYZE notification_fanout'])
        measure('global',n)
        if n==5000:competition('half',5000)
        if n==5000:
            for length in [32,96]:
                keys=[(f'repository:{i}:'+('x'*length))[:length] for i in range(1,65)]
                assert len(set(keys))==64 and all(len(k)==length for k in keys)
                data_writes('add'+str(length),[event(k,i) for i,k in enumerate(keys,1)])
                check('added'+str(length),5064)
                data_writes('finish'+str(length),[f"UPDATE notification_fanout SET state='done' WHERE occurrence='{k}'" for k in keys])
                check('finished'+str(length),5000)
        if n==9999:
            competition('last',n)
            if compact:
                code=conn.execute('EXPLAIN '+probe).fetchmany(4096)
                assert len(code)<4096 and any(c[1]=='Count' for c in code)
                values['opcount']=sum(c[1]=='Count' for c in code)
                probe_sql=("SELECT max(slot) FROM notification_fanout_budget WHERE organization=0 AND scope=1" if mode=='slots'
                           else "SELECT 1 FROM notification_fanout_budget WHERE organization=0 AND scope=1 LIMIT 1 OFFSET 256")
                plan=conn.execute("EXPLAIN QUERY PLAN "+probe_sql).fetchmany(5)
                values['pages']=run("SELECT count(*),sum(pgsize),sum(payload) FROM dbstat WHERE name='notification_fanout_budget'")
                assert int(values['pages'].split('|')[0])>0
                assert any("USING PRIMARY KEY" in c[3] for c in plan)
                values['scope_plan']=plan
    tx([event('global-last')])
    tx([event('global-last')+' ON CONFLICT(occurrence) DO NOTHING'])
    tx([event('global-extra',2)],refuse=True)
    check('global-full',10000)
    if postgres and parts:
        tx(["SET LOCAL codeyard.move='load'",event('move-extra',2)],refuse=True)
        check('move-refused',10000)
    tx(["DELETE FROM notification_fanout WHERE occurrence='global-last'",event('replacement',3)])
    check('reused-global',10000)
    tx(["DELETE FROM notification_fanout"])
    check('terminal',0)
    if parts:
        queries=layout
        verify=queries['NOTIFICATION_MISMATCH']
        seed=queries['NOTIFICATION_SEED']
        rebuild=queries['REBUILD_NOTIFICATION_BUDGET']
        charges='notification_fanout_budget'
        assert run(verify)==str(0)
        def rebuild_case(label,n):
            assert run(verify)=='0'
            # Mimic excluded destination projection. Actual copy owns both
            # maintenance leases and disables the source-row triggers on load.
            reset=('UPDATE '+charges+' SET budget=625,pending=0' if postgres else 'DELETE FROM '+charges)
            if flexible:reset='DELETE FROM notification_fanout_scope; UPDATE '+charges+' SET pending=0'
            tx([reset])
            assert run(seed)=='0' and run(verify)==str(int(n!=0))
            tx([rebuild])
            assert run(verify)=='0'
            if n:assert int(run(seed))!=0
            assert int(run(counts).split('|')[0])==n
            values['rebuild'].append([label,n])
        def corruption(label,statement):
            if postgres:
                answer=run('BEGIN; '+statement+'; '+verify+'; ROLLBACK')
            else:
                conn.execute('BEGIN IMMEDIATE')
                try:
                    run(statement)
                    answer=run(verify)
                finally:conn.rollback()
            assert answer=='1' and run(verify)=='0',label
            values['damage'].append(label)
        rebuild_case('empty',0)
        if postgres:
            corruption('missing-seed','DELETE FROM '+charges+' WHERE id=2')
            if flexible:corruption('false-scope','INSERT INTO notification_fanout_scope VALUES(FALSE,1,1)')
            else:corruption('excess-budget','UPDATE '+charges+' SET budget=626 WHERE id=2')
            corruption('orphan','UPDATE '+charges+' SET pending=1 WHERE id=2')
        else:
            corruption('orphan','INSERT INTO '+charges+' VALUES(0,1,1)')
        # An intentionally uneven distribution: all three repositories
        # hash to the same shard, plus an organization with the same ID.
        # The cascade phase deleted org 1. Use a new org sharing repo 33's scope ID.
        tx(["INSERT INTO organizations(id,name) VALUES(33,'rebuild-org')"])
        assert run("SELECT id FROM organizations WHERE name='rebuild-org'")=='33'
        tx([populate(1,220,'1','skewA'),populate(1,220,'17','skewB'),
            populate(1,220,'33','skewC'),populate(1,52,'33','skewD',True)])
        rebuild_case('skew',712)
        if flexible:
            assert run('SELECT sum(pending) FROM '+charges)=='712'
            corruption('wrong-scope','UPDATE notification_fanout_scope SET pending=pending+CASE scope WHEN 1 THEN -1 ELSE 1 END WHERE scope IN (1,17)')
        elif postgres:
            assert run('SELECT pending FROM '+charges+' WHERE id=1')=='712'
            corruption('wrong-shard','UPDATE '+charges+' SET pending=CASE id WHEN 1 THEN pending-1 ELSE pending+1 END WHERE id IN (1,2)')
        else:
            corruption('hole','DELETE FROM '+charges+' WHERE organization=0 AND scope=17 AND slot=51')
            corruption('shift','UPDATE '+charges+' SET slot=228 WHERE organization=0 AND scope=17 AND slot=51')
            corruption('wrong-kind','UPDATE '+charges+' SET organization=1 WHERE scope=17')
        tx(["UPDATE notification_fanout SET state='done' WHERE occurrence='skewA:5'",
            "UPDATE notification_fanout SET state='dead',error_code='fixture' WHERE occurrence='skewC:17'",
            "UPDATE notification_fanout SET state='cancelled' WHERE occurrence='skewD:7'"])
        rebuild_case('terminal-mix',709)
        tx(["UPDATE notification_fanout SET state='pending',error_code=NULL WHERE occurrence='skewC:17'",
            "DELETE FROM notification_fanout WHERE occurrence='skewD:8'"])
        assert run(verify)=='0'
        tx(['DELETE FROM notification_fanout'])
        rebuild_case('cleared',0)
        if postgres:
            # First turns use separate repos, second turns use two further
            # repos, but together they take budgets in opposite orders.
            # Both sessions unconditionally discard their work.
            def cycle(left,right):
                procs=[]
                try:
                    for repo in (left,right):
                        args=['psql','--dbname='+pg.url,'-XAtq','-v','ON_ERROR_STOP=1','-v','VERBOSITY=verbose']
                        p=sp.Popen(args,env=pg.env,stdin=sp.PIPE,stdout=sp.PIPE,stderr=sp.PIPE)
                        procs.append(p)
                        p.stdin.write(("SET idle_in_transaction_session_timeout='20s'; SET statement_timeout='8s'; BEGIN;"+
                                       event('first-'+str(repo),repo)+"; SELECT 'held';\n").encode())
                        p.stdin.flush()
                        assert select.select([p.stdout],[],[],10)[0] and p.stdout.readline()==b'held\n'
                    for p,repo in zip(procs,(right+16,left+16)):
                        p.stdin.write((event('second-'+str(repo),repo)+"; SELECT 'ok'; ROLLBACK;\n").encode())
                        p.stdin.flush()
                    labels=[]
                    for p in procs:
                        o,e=p.communicate(timeout=12)
                        if p.returncode:
                            assert b'40P01:' in e and b'notification_fanout_budget' in e,e[-500:]
                            labels.append('budget-deadlock')
                        else:
                            assert o.strip()==b'ok'
                            labels.append('ok')
                    assert sorted(labels)==(['ok','ok'] if flexible else ['budget-deadlock','ok'])
                    assert run(counts)=='0|0' and run(verify)=='0'
                    values['cycles'].append([left,right,labels])
                finally:
                    for p in procs:
                        if p.poll() is None:p.kill()
                        p.wait(timeout=5)
            cycle(1,2)
            cycle(2,1)
            def held(statement,end,attempt):
                args=['psql','--dbname='+pg.url,'-XAtq','-v','ON_ERROR_STOP=1']
                with sp.Popen(args,env=pg.env,stdin=sp.PIPE,stdout=sp.PIPE,stderr=sp.PIPE) as proc:
                    try:
                        proc.stdin.write(("SET idle_in_transaction_session_timeout='20s'; SET statement_timeout='8s'; BEGIN;"+
                                          statement+"; SELECT 'held';\n").encode())
                        proc.stdin.flush()
                        assert select.select([proc.stdout],[],[],10)[0] and proc.stdout.readline()==b'held\n'
                        code,text=pg.query(script="SET lock_timeout='500ms'; SET statement_timeout='4s'; BEGIN;\n"+
                                           attempt+"; COMMIT; SELECT 'committed';\n",timeout=7)
                        if code:
                            assert '55P03: Notification credits are busy' in text,text[-400:]
                            outcome='busy'
                        else:
                            assert text.strip()=='committed'
                            outcome='committed'
                        o,e=proc.communicate((end+"; SELECT 'closed';\n").encode(),timeout=6)
                        assert proc.returncode==0 and o.strip()==b'closed',e[-400:]
                    finally:
                        if proc.poll() is None:proc.kill()
                        proc.wait(timeout=5)
                assert run(verify)=='0'
                return outcome
            balance="SELECT sum(pending),min(pending),max(pending) FROM "+charges
            for end in ('COMMIT','ROLLBACK'):
                assert run(balance)=='0|0|0'
                tx([event('source-a',1),event('source-b',17)])
                assert run(balance)=='2|0|2'
                finish="UPDATE notification_fanout SET state='done' WHERE occurrence='source-"
                outcome=held(finish+"a'",end,finish+"b'")
                assert outcome==('committed' if signed else 'busy')
                observed=run(balance)
                only=int(end=='ROLLBACK')
                assert run(counts)==f'{only+int(not signed)}|{only}'
                assert observed==(f'{only}|-1|{1+only}' if signed else f'{1+only}|0|{1+only}')
                values['release'].append([end,outcome,observed])
                tx(["DELETE FROM notification_fanout"])
                assert run(verify)=='0'
                if end=='COMMIT':
                    tx([queries['REBUILD_NOTIFICATION_BUDGET']])
            # The signed fixture now has offsetting balances after rollback and cleanup.
            # Refill it in this condition; no rebuild before taking the final slot.
            assert run(balance)==('0|-1|1' if signed else '0|0|0')
            for start in range(1,10000,500):tx([populate(start,min(start+499,9999),'(1+i%64)','last')])
            assert run(verify)=='0' and run(balance)=='9999|624|625'
            for end in ('ROLLBACK','COMMIT'):
                outcome=held(event('final-holder',2),end,event('final-rival',3))
                assert outcome=='busy'
                tx([event('final-rival',3)],refuse=end=='COMMIT')
                assert run(balance)=='10000|625|625' and run(verify)=='0'
                key='final-holder' if end=='COMMIT' else 'final-rival'
                assert run("SELECT occurrence FROM notification_fanout WHERE occurrence IN ('final-holder','final-rival')")==key
                values['retry'].append([end,outcome,key])
                tx(["DELETE FROM notification_fanout WHERE occurrence='"+key+"'"])
            tx(['DELETE FROM notification_fanout'])
            assert run(verify)=='0'
    if parts:
        for start in range(1,10001,500):tx([populate(start,start+499,'(1+i%64)','copy')])
        rebuild_case('full',10000)
        tx([event('full-extra')],refuse=True)
        tx(["DELETE FROM notification_fanout WHERE occurrence='copy:1'",event('full-last')])
        assert run(verify)=='0'
        tx(['DELETE FROM notification_fanout'])
        assert run(verify)=='0' and run(counts)=='0|0'
    result['samples'].append(values)
    print(engine,mode,'complete',values['locks'])


def main():
    args=bench.parse_args()
    pg=os.environ.get("GITSERV_TEST_DATABASE_URL")
    assert bool(pg)==postgres and args.binary and not args.url
    modes=['credits','signed'] if postgres else ['scan','slots']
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
