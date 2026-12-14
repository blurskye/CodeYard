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
sizes=[0,1,8,32,128,2048]
owners=['few','dense']

def fixtures():
    yield """WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<4098)
        INSERT INTO users(username) SELECT 'bench-user-'||i FROM n ORDER BY i"""
    yield """INSERT INTO sessions(id,user_id,expires_at)
        SELECT 'session-fixture',id,'2099-01-01T00:00:00.000000Z' FROM users WHERE username='bench-user-3'"""
    for owner in owners:
        for n in sizes:
            yield f"""INSERT INTO repositories(owner_user_id,name,disk_path)
                SELECT id,'{owner}-{n}','/fixture/{owner}-{n}.git' FROM users
                WHERE username='bench-user-{owners.index(owner)+1}'"""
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
        WHERE r.name IN ('dense-1','few-1','dense-32','few-32')"""
    yield """WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<2048)
        INSERT INTO repositories(owner_user_id,name,disk_path)
        SELECT u.id,'other-'||i,'/other-'||i||'.git' FROM n JOIN users u ON u.username='bench-user-1' ORDER BY i"""
    # Unrelated follows should not mask the blocked-pair indexes.
    yield """WITH RECURSIVE delta(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM delta WHERE n<8)
        INSERT INTO social_pairs(lo_id,hi_id,follow_lo_hi)
        SELECT a.id,b.id,TRUE FROM users a CROSS JOIN delta
        JOIN users b ON b.id=a.id+delta.n
        WHERE a.id>=(SELECT id FROM users WHERE username='bench-user-3')"""
    yield """INSERT INTO repo_access(repo_id,user_id,access_level)
        SELECT r.id,u.id,3 FROM repositories r JOIN users u ON u.username='bench-user-3'
        WHERE r.name LIKE 'dense-%' OR r.name LIKE 'few-%'"""
    # Unequal rosters. Add one near-endpoint denial and one allowed edge
    # to either the stars or the watches, never both, on each new repo.
    for owner in owners:
        yield f"""WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<8)
            INSERT INTO repositories(owner_user_id,name,disk_path)
            SELECT u.id,'asym-{owner}-'||i,'/asym-{owner}-'||i||'.git' FROM n JOIN users u
            ON u.username='bench-user-{owners.index(owner)+1}' ORDER BY i"""
        for table,nums in [('stars',[1,3,5,7]),('watches',[2,4,6,8])]:
            names=','.join(f"'asym-{owner}-{n}'" for n in nums)
            yield f"""INSERT INTO {table}(repo_id,user_id)
                SELECT r.id,u.id FROM repositories r JOIN users u ON u.username IN ('bench-user-3','bench-user-4')
                WHERE r.name IN ({names})"""
    for owner in owners:
        bound=6 if owner=='few' else 4096
        pair=f"""FROM users a JOIN users b ON b.username='bench-user-2'
             JOIN users u ON u.id BETWEEN b.id+1 AND b.id+{bound}
             WHERE a.username='bench-user-{owners.index(owner)+1}'"""
        yield f"""INSERT INTO social_pairs(lo_id,hi_id,block_lo_hi,block_hi_lo)
                SELECT a.id,u.id,((u.id-b.id)%4<>2),TRUE {pair} AND (u.id-b.id)%2=0"""
        yield f"""INSERT INTO block_cutoffs(owner_kind,owner_id,owner_user_id,user_id,cutoff)
                SELECT 'user',a.id,a.id,u.id,(SELECT MAX(block_gen) FROM watches)
                {pair} AND (u.id-b.id)%3=0"""
    # Resolve all deferred fixture work before changing indexes.
    if postgres:
        yield 'SET CONSTRAINTS ALL IMMEDIATE'
    yield from config['ddl']
    for name in ['users','repositories','stars','watches','repo_access','social_pairs','organization_blocks','block_cutoffs']+(['social_pair_projections'] if postgres else []):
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
    assert result['grants']==12
    pairs=run("SELECT count(*) FROM social_pairs")
    result['pairs']=int(pairs) if postgres else pairs[0][0]
    assert result['pairs']==2051+4096*8-36
    n=run("SELECT count(*) FROM watches WHERE level='ignoring'")
    result['ignored']=int(n) if postgres else n[0][0]
    assert result['ignored']==8192+2*sum(size//7 for size in sizes)
    result['rows']=2076
    rows=run("SELECT count(*) FROM repositories")
    assert (int(rows) if postgres else rows[0][0])==result['rows']
    n=run("SELECT COUNT(*) FROM scope_denials")
    result['denials']=int(n) if postgres else n[0][0]
    assert result['denials']==(2048+3)*2+1365+2
    for owner in sorted(owners,reverse=reverse):
        v=run("SELECT id FROM users WHERE username='bench-user-"+str(owners.index(owner)+1)+"'")
        actor=int(v) if postgres else v[0][0]
        for label in sorted(config['variants'],reverse=reverse):
            for shape in sorted(config['queries'],reverse=reverse):
                template,fields,limit=config['queries'][shape]
                sql=template.replace('@view',label+'_engagement')
                item=dict(owner=owner,label=label,shape=shape)
                if postgres:
                    vals=f"({actor})"
                    stmt=f"PREPARE q(bigint) AS {sql};"
                    cols=','.join(fields)
                    rows=run(f"PREPARE confirm(bigint) AS SELECT {cols} FROM ({sql}) p;EXECUTE confirm{vals}")
                    actual=[line.split('|') for line in rows.splitlines()]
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
                    if owner!='dense' or shape not in ['statistics','sorted','all']:
                        plan={k:plan[k] for k in ['Actual Rows','Shared Hit Blocks','Shared Read Blocks']}
                    item.update(counters=counters,plan=plan,times=[[p["Planning Time"],p["Execution Time"]] for p in plans])
                else:
                    bind={'1':actor}
                    def fetch():
                        cursor=conn.execute(sql,bind)
                        columns=[x[0] for x in cursor.description]
                        return [[str(row[columns.index(f)]) for f in fields] for row in cursor.fetchmany(33)]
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
                        assert len(rows)==len(actual)
                    item.update(plan=plan,steps=len(progress),times=times)
                assert len(actual)<=limit and bool(actual)==(shape!='empty')
                item['actual']=sorted(actual)
                actual=item['actual']
                if postgres:
                    assert plan['Actual Rows']==len(actual)
                item['digest']=hashlib.sha256(json.dumps(actual).encode()).hexdigest()
                result['samples'].append(item)
        print(engine,owner,len(result['samples']))

    answers={}
    for item in result['samples']:
        assert answers.setdefault((item['owner'],item['shape']),item['actual'])==item['actual']
    assert len(answers)==16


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