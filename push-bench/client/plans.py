"""Disposable full-schema Codeyard signed-fork root diagnostic."""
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
    yield """WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<2048)
        INSERT INTO repositories(owner_user_id,name,disk_path)
        SELECT u.id,'other-'||i,'/other-'||i||'.git' FROM n JOIN users u ON u.username='bench-user-1'"""
    # Unrelated follows should not mask the blocked-pair indexes.
    yield """WITH RECURSIVE delta(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM delta WHERE n<8)
        INSERT INTO social_pairs(lo_id,hi_id,follow_lo_hi)
        SELECT a.id,b.id,TRUE FROM users a CROSS JOIN delta
        JOIN users b ON b.id=a.id+delta.n
        WHERE a.id>=(SELECT id FROM users WHERE username='bench-user-3')"""
    yield """INSERT INTO branch_protection_rules(repo_id,pattern)
        SELECT id,'main' FROM repositories WHERE name LIKE 'dense-%'"""
    # Roots are few-0 and dense-2048. Every edge has a different owner.
    for owner,base,root in [('few',10000,1),('dense',20000,12)]:
        for depth in range(1,101):
            parent=root if depth==1 else base+depth-1
            yield f"""INSERT INTO repositories(id,owner_user_id,name,disk_path,is_fork,forked_from_id)
                 SELECT {base+depth},id,'{owner}-child-{depth}','/fork-{base+depth}.git',TRUE,{parent}
                 FROM users WHERE username='bench-user-{depth+10}'"""
    # Resolve all deferred fixture work before changing indexes.
    if postgres:
        yield 'SET CONSTRAINTS ALL IMMEDIATE'
    yield from config['ddl']
    for name in ['users','repositories','stars','watches','social_pairs','organization_blocks','block_cutoffs','git_push_user_authority','git_push_repo_authority','branch_protection_rules']+(['social_pair_projections'] if postgres else []):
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
    pairs=run("SELECT count(*) FROM social_pairs")
    result['pairs']=int(pairs) if postgres else pairs[0][0]
    assert result['pairs']==2051+4096*8-36
    n=run("SELECT count(*) FROM watches WHERE level='ignoring'")
    result['ignored']=int(n) if postgres else n[0][0]
    assert result['ignored']==8192+2*sum(size//7 for size in sizes)
    result['rows']=2260
    rows=run("SELECT count(*) FROM repositories")
    assert (int(rows) if postgres else rows[0][0])==result['rows']
    n=run("SELECT COUNT(*) FROM scope_denials")
    result['denials']=int(n) if postgres else n[0][0]
    assert result['denials']==(2048+3)*2+1365+2
    for owner in sorted(owners,reverse=reverse):
        base,root=(10000,1) if owner=='few' else (20000,12)
        name='few-0' if root==1 else 'dense-2048'
        record=run(f"SELECT id FROM repositories WHERE name='{name}'")
        assert (int(record) if postgres else record[0][0])==root
        def at(d):return base+d if d else root
        for label in sorted(config['queries'],reverse=reverse):
            sql=config['queries'][label]
            chain=label.endswith('chain')
            types='bigint,bigint' if chain else 'bigint'
            if chain:
                # Stale edge, missing child, missing parent and too deep.
                for args in [(base+2,root),(base+123,root),(base+1,base+123),(base+100,base+99)]:
                    if postgres:
                        assert run(f"PREPARE stale({types}) AS {sql};EXECUTE stale{args}")==""
                    else:
                        assert not conn.execute(sql,args).fetchmany(1)
            for depth in sorted([1,4,16,99],reverse=reverse):
                args=[(at(depth),at(depth-1))] if chain else [(at(i),) for i in reversed(range(depth))]
                expected=[[root]] if chain else [[at(i),at(i-1) if i else None] for i in reversed(range(depth))]
                item=dict(owner=owner,label=label,depth=depth)
                if postgres:
                    vals=['('+','.join(map(str,a))+')' for a in args]
                    fields='id' if chain else 'id,forked_from_id'
                    proof=[f"PREPARE confirm({types}) AS SELECT {fields} FROM ({sql}) p;"]
                    output=run('\n'.join(proof+[f'EXECUTE confirm{v};' for v in vals]))
                    actual=[[int(x) if x else None for x in row.split('|')] for row in output.splitlines()]
                    assert actual==expected
                    paths=[work/f'round-{i}' for i in range(12)]
                    batch=[f"PREPARE q({types}) AS {sql};"]
                    for path in paths:
                        assert re.fullmatch(r"[/a-zA-Z0-9._-]+",str(path))
                        batch.append(f"\\o {path}")
                        batch.extend(f"EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) EXECUTE q{v};" for v in vals)
                        batch.append("\\o")
                    batch.append("SELECT generic_plans,custom_plans FROM pg_prepared_statements WHERE name='q'")
                    counters=list(map(int,run("\n".join(batch)).split('|')))
                    assert sum(counters)==12*len(args)
                    samples=[]
                    for path in paths:
                        assert 10<path.stat().st_size<32<<20
                        text=path.read_text()
                        path.unlink()
                        offset=0
                        series=[]
                        decoder=json.JSONDecoder()
                        for i in range(len(args)):
                            while offset<len(text) and text[offset].isspace():offset+=1
                            data,offset=decoder.raw_decode(text,offset)
                            p,=data
                            plan=p['Plan']
                            assert plan['Actual Rows']==1
                            series.append([p['Planning Time'],p['Execution Time'],plan['Shared Hit Blocks'],plan['Shared Read Blocks']])
                        assert not text[offset:].strip()
                        samples.append(series)
                    item.update(counters=counters,plan=plan,times=samples)
                else:
                    def walk():
                        path=[]
                        for a in args:
                            cur=conn.execute(sql,a)
                            row,=cur.fetchmany(2)
                            names=[c[0] for c in cur.description]
                            path.append([row[0]] if chain else [row[names.index('id')],row[names.index('forked_from_id')]])
                        return path
                    actual=walk()
                    assert actual==expected
                    plan=conn.execute("EXPLAIN QUERY PLAN "+sql,args[-1]).fetchall()
                    progress=0
                    def count():
                        nonlocal progress
                        progress+=1
                        return 0
                    conn.set_progress_handler(count,100)
                    assert walk()==expected
                    conn.set_progress_handler(None,0)
                    times=[]
                    for _ in range(20):
                        start=time.perf_counter_ns()
                        got=walk()
                        times.append((time.perf_counter_ns()-start)/1e6)
                        assert got==expected
                    item.update(plan=plan,steps=progress,times=times)
                item['facts']=actual
                result['samples'].append(item)
        print(engine,owner,len(result['samples']))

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