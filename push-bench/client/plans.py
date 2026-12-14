"""Disposable full-schema Codeyard engagement skew diagnostic."""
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
sizes=[0,1,8,32,128,512,2048]
owners=['few','dense','high','mirror']
ids=dict(few=1,dense=2,high=4099,mirror=4100)

def fixtures():
    yield """WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<4100)
        INSERT INTO users(username) SELECT 'bench-user-'||i FROM n ORDER BY i"""
    yield """INSERT INTO sessions(id,user_id,expires_at)
        SELECT 'session-fixture',id,'2099-01-01T00:00:00.000000Z' FROM users WHERE username='bench-user-3'"""
    for owner in owners:
        for n in sizes:
            yield f"""INSERT INTO repositories(owner_user_id,name,disk_path)
                SELECT id,'{owner}-{n}','/fixture/{owner}-{n}.git' FROM users
                WHERE username='bench-user-{ids[owner]}'"""
            if n:
                for tbl in ['stars','watches']:
                    cols,expression=('','') if tbl=='stars' else (',level',",CASE WHEN (u.id-a.id)%7=0 THEN 'ignoring' WHEN (u.id-a.id)%3=0 THEN 'custom' ELSE 'watching' END")
                    yield f"""INSERT INTO {tbl}(repo_id,user_id{cols})
                     SELECT r.id,u.id{expression} FROM repositories r JOIN users a ON a.username='bench-user-2'
                     JOIN users u ON u.id BETWEEN a.id+1 AND a.id+{n} WHERE r.name='{owner}-{n}'"""
    # A small number of counted watches can coexist with a large ignored roster.
    yield """INSERT INTO watches(repo_id,user_id,level)
        SELECT r.id,u.id,'ignoring' FROM repositories r JOIN users a ON a.username='bench-user-2'
        JOIN users u ON u.id BETWEEN a.id+2049 AND a.id+4096
        WHERE r.name IN ('dense-1','few-1','dense-32','few-32','high-1','high-32','mirror-1','mirror-32')"""
    for owner in owners:
        bound=6 if owner=='few' else 4096
        pair=f"""FROM users a JOIN users b ON b.username='bench-user-2'
             JOIN users u ON u.id BETWEEN b.id+1 AND b.id+{bound}
             WHERE a.username='bench-user-{ids[owner]}'"""
        ends='u.id,a.id' if owner in ('high','mirror') else 'a.id,u.id'
        if postgres and owner=='mirror':
            yield f"""INSERT INTO social_pair_projections(lo_id,hi_id,home_epoch,pair_seq,
                    follow_lo_hi,follow_hi_lo,block_lo_hi,block_hi_lo)
                SELECT {ends},0,1,FALSE,FALSE,((u.id-b.id)%4<>2),TRUE {pair} AND (u.id-b.id)%2=0"""
        else:
            yield f"""INSERT INTO social_pairs(lo_id,hi_id,block_lo_hi,block_hi_lo)
                SELECT {ends},((u.id-b.id)%4<>2),TRUE {pair} AND (u.id-b.id)%2=0"""
        yield f"""INSERT INTO block_cutoffs(owner_kind,owner_id,owner_user_id,user_id,cutoff)
                SELECT 'user',a.id,a.id,u.id,(SELECT MAX(block_gen) FROM watches)
                {pair} AND (u.id-b.id)%3=0"""
    yield """WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<2048)
        INSERT INTO repositories(owner_user_id,name,disk_path)
        SELECT u.id,'other-'||i,'/other-'||i||'.git' FROM n JOIN users u ON u.username='bench-user-1'"""
    # Unrelated follows should not mask the blocked-pair indexes.
    yield """WITH RECURSIVE delta(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM delta WHERE n<8)
        INSERT INTO social_pairs(lo_id,hi_id,follow_lo_hi)
        SELECT a.id,b.id,TRUE FROM users a CROSS JOIN delta
        JOIN users b ON b.id=a.id+delta.n
        WHERE a.id>=(SELECT id FROM users WHERE username='bench-user-3') AND b.id<=(SELECT id FROM users WHERE username='bench-user-4098')"""
    yield """INSERT INTO repo_access(repo_id,user_id,access_level)
        SELECT r.id,u.id,3 FROM repositories r JOIN users u ON u.username='bench-user-3'
        WHERE r.name LIKE 'dense-%' OR r.name LIKE 'few-%' OR r.name LIKE 'high-%' OR r.name LIKE 'mirror-%'"""
    # Resolve all deferred fixture work before changing indexes.
    if postgres:
        yield 'SET CONSTRAINTS ALL IMMEDIATE'
    yield from config['ddl']
    for name in ['users','repositories','stars','watches','repo_access','social_pairs','organization_blocks','block_cutoffs']+(['social_pair_projections','account_moves'] if postgres else []):
        yield 'ANALYZE '+name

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
    grants=run('SELECT count(*) FROM repo_access WHERE access_level=3')
    result['grants']=int(grants) if postgres else grants[0][0]
    assert result['grants']==28
    pairs=run("SELECT count(*) FROM social_pairs")
    result['pairs']=int(pairs) if postgres else pairs[0][0]
    assert result['pairs']==2051+4096*8-36+(2048 if postgres else 4096)
    result['mirrors']=int(run('SELECT count(*) FROM social_pair_projections')) if postgres else 0
    assert result['mirrors']==(2048 if postgres else 0)
    n=run("SELECT count(*) FROM watches WHERE level='ignoring'")
    result['ignored']=int(n) if postgres else n[0][0]
    assert result['ignored']==16384+4*sum(size//7 for size in sizes)
    result['rows']=2076
    rows=run("SELECT count(*) FROM repositories")
    assert (int(rows) if postgres else rows[0][0])==result['rows']
    n=run("SELECT COUNT(*) FROM scope_denials")
    result['denials']=int(n) if postgres else n[0][0]
    assert result['denials']==(2048*3+3)*2+1365*3+2
    v=run("SELECT id FROM users WHERE username='bench-user-3'")
    actor=int(v) if postgres else v[0][0]
    for owner in sorted(owners,reverse=reverse):
        handle='BENCH-USER-'+str(ids[owner])
        for label in sorted(config['queries'],reverse=reverse):
            sql=config['queries'][label]
            for shape in sorted(sizes,reverse=reverse):
                repo=run(f"SELECT id FROM repositories WHERE name='{owner}-{shape}'")
                rid=int(repo) if postgres else repo[0][0]
                allowed=[i for i in range(1,shape+1) if (owner=='few' and i>6) or (i%2 and i%3)]
                expected=[[len(allowed),sum(i%7!=0 for i in allowed)]]
                item=dict(owner=owner,label=label,shape=shape,expected=expected)
                if postgres:
                    types="text,text,bigint,text,text"
                    vals=f"('{handle}','{owner.upper()}-{shape}',{actor},'session-fixture','unused')"
                    stmt=f"PREPARE q({types}) AS {sql};"
                    selected=run(f"PREPARE confirm({types}) AS SELECT id,native_access,stars_count,watchers_count,starred,watch_level FROM ({sql}) p;EXECUTE confirm{vals}").split('|')
                    assert selected[:2]==[str(rid),'3'] and selected[4:]==(['t','watching'] if shape else ['f','']),selected
                    actual=[list(map(int,selected[2:4]))]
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
                        assert 10<path.stat().st_size<2**22
                        plans.append(json.loads(path.read_bytes())[0])
                        path.unlink()
                    plan=plans[-1]["Plan"]
                    if owner=='few' or shape!=2048:
                        plan={k:plan[k] for k in ['Actual Rows','Shared Hit Blocks','Shared Read Blocks']}
                    item.update(counters=counters,plan=plan,times=[[p["Planning Time"],p["Execution Time"]] for p in plans])
                else:
                    values=(handle,owner.upper()+'-'+str(shape),actor,'session-fixture','unused')
                    bind={str(i+1):v for i,v in enumerate(values)}
                    def fetch():
                        cursor=conn.execute(sql,bind)
                        row,=cursor.fetchmany(2)
                        fields=dict(zip((x[0] for x in cursor.description),row,strict=True))
                        assert fields['id']==rid and fields['native_access']==3
                        assert (fields['starred'],fields['watch_level'])==((1,'watching') if shape else (0,None))
                        return [[fields['stars_count'],fields['watchers_count']]]
                    actual=fetch()
                    plan=conn.execute("EXPLAIN QUERY PLAN "+sql,bind).fetchall()
                    progress=[]
                    conn.set_progress_handler(lambda:progress.append(1),100)
                    assert fetch()==actual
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
        print(engine,owner,len(result['samples']))

    # Untimed controls use fresh edges. Compare each view to known answers after
    # inserts, including canonical/mirror precedence when either endpoint moves.
    def controls():
        yield "INSERT INTO organizations(name) VALUES('control-org')"
        yield "INSERT INTO repositories(owner_kind,owner_org_id,name,disk_path) SELECT 'org',id,'control-org','/ctl/org.git' FROM organizations WHERE name='control-org'"
        for i in range(1,14):
            yield f"INSERT INTO users(username) VALUES('ctl-{i}')"
            yield f"INSERT INTO repositories(owner_user_id,name,disk_path) SELECT id,'control-{i}','/ctl/{i}.git' FROM users WHERE username='ctl-{i}'"
        for i in range(1,12):
            hi=12 if i<=9 else 13
            for table in ('stars','watches'):
                for owner,actor in ((i,hi),(hi,i),('org',i)):
                    yield f"INSERT INTO {table}(repo_id,user_id) SELECT r.id,u.id FROM repositories r JOIN users u ON u.username='ctl-{actor}' WHERE r.name='control-{owner}'"
        yield """INSERT INTO organization_blocks(org_id,user_id) SELECT o.id,u.id FROM organizations o
            JOIN users u ON u.username IN ('ctl-1','ctl-2') WHERE o.name='control-org'"""
        yield """INSERT INTO block_cutoffs(owner_kind,owner_id,owner_org_id,user_id,cutoff)
            SELECT 'org',o.id,o.id,u.id,9223372036854775807 FROM organizations o
            JOIN users u ON u.username IN ('ctl-2','ctl-3') WHERE o.name='control-org'"""
        for i in (1,2,3,4,5,6,7,8,11):
            hi=12 if i<=9 else 13
            yield f"""INSERT INTO social_pairs(lo_id,hi_id,block_lo_hi,block_hi_lo)
                SELECT a.id,b.id,{i%2==0},{i%2==1 and i!=7} FROM users a JOIN users b
                ON b.username='ctl-{hi}' WHERE a.username='ctl-{i}'"""
        if postgres:
            for i in (6,7,8,9,10):
                hi=12 if i<=9 else 13
                yield f"""INSERT INTO social_pair_projections(lo_id,hi_id,home_epoch,pair_seq,
                    follow_lo_hi,follow_hi_lo,block_lo_hi,block_hi_lo)
                    SELECT a.id,b.id,0,1,FALSE,FALSE,{i!=6},FALSE FROM users a JOIN users b
                    ON b.username='ctl-{hi}' WHERE a.username='ctl-{i}'"""
            for i,state in [(1,'pending'),(2,'frozen'),(3,'receiving'),(4,'switched'),(5,'released'),(8,'released'),(13,'switched')]:
                yield f"""INSERT INTO account_moves(account_kind,account_id,target_cell,state,origin,attempt_id,expires_at)
                    SELECT 'user',id,1,'{state}','manual',gen_random_uuid(),clock_timestamp()+interval '1 hour'
                    FROM users WHERE username='ctl-{i}'"""
    if postgres:
        run("BEGIN;"+";".join(controls())+";COMMIT")
    else:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            for sql in controls():run(sql)
    blocked={1,2,6,8,9,11} if postgres else {1,2,3,4,5,6,8,11}
    expected={'control-'+str(i):int(i not in blocked) for i in range(1,12)}
    expected.update({'control-12':9-len(blocked-{11}),'control-13':1,'control-org':8})
    result['controls']={}
    for label in sorted(config['queries']):
        sql=f"SELECT name,stars_count,watchers_count FROM {label}_engagement WHERE name LIKE 'control-%' ORDER BY name"
        rows=run(sql)
        if postgres:rows=[line.split('|') for line in rows.splitlines()]
        assert len(rows)==14
        got={name:[int(a),int(b)] for name,a,b in rows}
        assert got=={k:[v,v] for k,v in expected.items()},(label,got)
        result['controls'][label]=got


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