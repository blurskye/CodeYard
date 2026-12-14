"""Write and plan diagnostics on disposable full schemas, never a server throughput score."""
from contextlib import closing
from pathlib import Path
import hashlib
import json
import os
import re
import sqlite3
import struct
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
out = Path(os.environ["out"])
config = json.loads(Path(__file__).with_name("page-sql.json").read_bytes())
result = dict(engine=engine, order=order, revision=os.environ["GITHUB_SHA"],
              run=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
              samples=[])
table = "post_receive_pushes"
index = "post_receive_repository_all"
now = "'2026-08-01T10:00:00.000000Z'"
hist = 128
repos = 64
rounds = 8
cols = "(id,repo_id,actor_id,quorum,sequence,context,reserved_bytes,accepted_limit,created_at,next_attempt_at,state,native_receive"
history = f"""WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<{hist})
    INSERT INTO {table}{cols},accepted,accepted_at)
    SELECT '00000000-0000-4000-8000-' || substr('000000000000'||(i*1000+r.id),-12),
        r.id,r.owner_user_id,FALSE,i,'{{}}',1,4096,{now},{now},'done',TRUE,'[]',{now}
    FROM n CROSS JOIN repositories r ORDER BY i,r.id""".replace("substr('000000000000'||(i*1000+r.id),-12)",
                                                                "right('000000000000'||(i*1000+r.id),12)" if postgres
                                                                else "substr('000000000000'||(i*1000+r.id),-12)")
check = """SELECT (SELECT count(*) FROM post_receive_pushes),
   (SELECT count(*) FROM post_receive_object_pins),
   (SELECT sum(pending) FROM post_receive_repo_capacity),
   (SELECT sum(pending) FROM post_receive_push_capacity),
   (SELECT sum(bytes) FROM post_receive_push_capacity),
   (SELECT count(*) FROM post_receive_effects),
   (SELECT count(*) FROM post_receive_pushes WHERE state<>'done' OR lease_token IS NOT NULL OR context<>'{}' OR accepted<>'[]')"""
probes = ["SELECT count(*) FROM post_receive_pushes WHERE repo_id=37",
          "SELECT id FROM post_receive_pushes WHERE repo_id=37 AND sequence=128",
          "SELECT id FROM post_receive_pushes WHERE repo_id=37 AND state IN ('prepared','staged','ready','profiles','dead') ORDER BY created_at,id LIMIT 32",
          "SELECT oid FROM post_receive_object_pins WHERE repo_id=37 ORDER BY oid,sequence LIMIT 4097"]


# Same native-push field shape, no matched rule, one accepted update.
# Inventory includes (n-1) existing tips and the proposed new commit.
# Each width runs both with and without retry. The old tip is the
# preceding occurrence's new tip; other retained refs are unchanged.
widths=(4,4,32,32,128,128,512,512)

def detach(label, seq, repo=37):
    if postgres or label not in ("split","combined"):return False
    inv,plan,_,_=documents(seq,repo)
    return len(encode({**inv,**plan}))>4096

def documents(seq,repo):
    def oid(k):return hashlib.sha256(f"{repo}/{k}".encode()).hexdigest()[:40]
    n=widths[min(seq-hist-1,7)]
    old,new=oid(-seq+1),oid(-seq)
    inv={"required_objects":[old]+[oid(i) for i in range(n-2)]+[new]}
    update=dict(reference="refs/heads/main",old=old,new=new)
    plan=dict(version=1,repo_id=repo,actor_id=actor,owner="bench0",owner_kind="user",
              owner_user_id=actor,owner_org_id=None,is_private=False,disk_path=f"/fixture-{repo}.git",
              updates=[update],previous_tips=dict(profile=0,webhook=n-1),
              default_commit=old,default_reference="refs/heads/main",bypasses=[],
              rule_snapshot=False,replog=False)
    private=dict(credential={"Token":1})
    return inv,plan,private,[update]

def encode(doc):return json.dumps(doc,separators=(',',':'),sort_keys=True)

def batches(seq,repo,label):
    inv,plan,private,accepted=documents(seq,repo)
    side=detach(label,seq,repo)
    clean={} if side else {**inv,**plan}
    context=encode({**clean,**private} if label in ("compact","current") else clean)
    limit=len(encode(accepted))
    reserve=limit+len(encode({**inv,**plan,**private})) + (3 if side else int(label in ("split","combined")))
    assert reserve<40000
    identifier=f"10000000-0{seq}-4000-8000-{repo:012}"
    selection=f" WHERE id='{identifier}' AND sequence={seq}"
    def change(assign,condition):return f"UPDATE {table} SET {assign}{selection} AND {condition}"
    extra="" if label in ("compact","current") else ",private_input"
    val="" if label in ("compact","current") else f",'{encode(private)}'"
    if side:
        extra+=",plan_id"
        val+=f",'{identifier}'"
    stage=[f"UPDATE repositories SET post_receive_sequence={seq},contribution_version=contribution_version+1 WHERE id={repo}",
        f"""INSERT INTO {table}{cols}{extra}) SELECT '{identifier}',
            r.id,r.owner_user_id,FALSE,{seq},'{context}',{reserve},{limit},{now},{now},'staged',TRUE{val}
            FROM repositories r WHERE r.id={repo}""",
        f"UPDATE post_receive_repo_capacity SET pending=pending+1 WHERE repo_id={repo}",
        f"UPDATE post_receive_push_capacity SET pending=pending+1,bytes=bytes+{reserve} WHERE id={repo%16}"]
    if side:stage.insert(1,f"INSERT INTO post_receive_plans(push_id,body) VALUES('{identifier}','{encode({**inv,**plan})}')")
    yield "stage",stage
    yield "publish",[change(f"publication_generation={seq},publication_shared_generation=1","state='staged'")]
    yield "seal",[change(f"accepted='{encode(accepted)}',accepted_at={now},state='ready',next_attempt_at={now}","state='staged'")]
    claim="attempts=attempts+1,lease_token='claim-'||id,lease_until='2026-08-01T10:05:00.000000Z'"
    yield "claim",[change(claim,"state='ready' AND lease_token IS NULL")]
    prefix='claim-'
    release=f"lease_token=NULL,lease_until=NULL,next_attempt_at={now}"
    if seq%2==0:
        yield "retry",[change(f"state='ready',error_code='replay_failed',{release}","state='ready' AND lease_token='claim-'||id")]
        yield "reclaim",[change(claim.replace("claim-","retry-"),"state='ready' AND lease_token IS NULL AND attempts=1")]
        prefix='retry-'
    yield "effects",[f"""WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<15)
            INSERT INTO post_receive_effects(push_id,repo_id,kind,subject,created_at)
            SELECT p.id,p.repo_id,'step-'||i,'repository',{now}
            FROM {table} p CROSS JOIN n WHERE p.repo_id={repo} AND p.sequence={seq} AND p.state='ready'"""]
    redact=f"context='{encode(clean)}'" if label in ("compact","current") else "private_input=NULL"
    yield "redact",[change(f"state='profiles',{redact},attempts=0,error_code=NULL,{release}",f"state='ready' AND lease_token='{prefix}'||id")]
    yield "profiles",[change(claim,"state='profiles' AND lease_token IS NULL")]
    unlink=",plan_id=NULL" if side else ""
    done=[change(f"state='done',context='{{}}',accepted='[]',reserved_bytes=1{unlink},{release}","state='profiles' AND lease_token='claim-'||id")]
    if side:done.append(f"DELETE FROM post_receive_plans WHERE push_id='{identifier}' AND EXISTS(SELECT 1 FROM {table} WHERE id='{identifier}' AND state='done')")
    yield "done",done

def observe(run,seq,label,phase):
    side=not postgres and label in ("split","combined")
    auth="p.private_input" if label in ("split","combined") else "NULL"
    payload="s.body" if side else "NULL"
    join=" LEFT JOIN post_receive_plans s ON s.push_id=p.plan_id" if side else ""
    if side:assert int(run("SELECT count(*) FROM post_receive_plans"))==(64 if phase!="done" and detach(label,seq) else 0)
    if label in ("split","combined"):
        assert int(run(f"SELECT count(*) FROM {table} WHERE private_input IS NOT NULL"))==(64 if phase in ("seal","retry") else 0)
    context,private,body,sealed=run(f"""SELECT p.context,COALESCE({auth},'{{}}'),COALESCE({payload},'{{}}'),p.accepted
        FROM {table} p{join} WHERE p.repo_id=37 AND p.sequence={seq}""").split('|')
    sections=list(map(json.loads,[context,private,body]))
    doc={k:v for section in sections for k,v in section.items()}
    assert sum(map(len,sections))==len(doc)
    inv,plan,credentials,accepted=documents(seq,37)
    expected={**inv,**plan,**credentials}
    if phase=="redact":expected={**inv,**plan}
    if phase=="done":expected,accepted={},[]
    assert doc==expected and json.loads(sealed)==accepted
    return [seq,phase,len(encode(doc)),hashlib.sha256((encode(doc)+sealed).encode()).hexdigest()]

def wal_frame(path, after_refusal=False):
    # One connection after the server stopped. Require matching WAL-index
    # headers and account for checkpoint resets via salt, not file size.
    with open(str(path) + "-shm", "rb") as f:
        b = f.read(100)
    assert len(b)==100 and b[:48] == b[48:96] and b[12] == 1 and struct.unpack_from("=I", b)[0] == 3007000
    size, frame = struct.unpack_from("=HI", b, 14)
    assert size==4096, (size,frame)
    if not frame:
        # A writer can restart a fully checkpointed log and then roll
        # back without publishing any frames. Only accept an empty start
        # after the three deliberate constraint failures, never at commit.
        assert after_refusal and struct.unpack_from("=I",b,96)[0]==0
        a=c=0
        for x,y in struct.iter_unpack("=II",b[:40]):
            a=(a+x+c)&0xffffffff
            c=(c+y+a)&0xffffffff
        assert (a,c)==struct.unpack_from("=II",b,40)
        print("validated empty WAL before dead transition",flush=True)
    return b[32:40], frame


def sample(label, url, path, conn):
    pg = bench.Postgres(url) if postgres else None

    def run(sql):
        if postgres:
            code, text = pg.query(script="SET statement_timeout='60s';\n" + sql + ";\n", timeout=95)
            if code:
                print(re.findall(r'ERROR:\s+([0-9A-Z]{5}): ([^\n]{1,180})', text)[:2])
                raise ValueError("SQL diagnostic failed")
            return text.strip()
        return "|".join(str(v) for row in conn.execute(sql).fetchmany(2) for v in row)

    def batch(stmts, *, after_refusal=False):
        if postgres:
            stats = "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'0/0')"
            data = run(stats + "; BEGIN;" + ";".join(stmts) + "; COMMIT;" + stats)
            a, b = map(int, data.splitlines())
            return b - a
        a = wal_frame(path,after_refusal)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for stmt in stmts:
                conn.execute(stmt)
        b = wal_frame(path)
        frames = b[1] - (a[1] if a[0] == b[0] else 0)
        assert frames > 0
        return frames * (4096 + 24)

    if postgres:
        version = run("SELECT current_setting('server_version_num'),current_setting('fsync'),"
                      "current_setting('synchronous_commit'),current_setting('full_page_writes'),"
                      "current_setting('plan_cache_mode'),current_setting('jit')")
        assert re.fullmatch(r"19\d{4}\|on\|on\|on\|auto\|off", version)
    else:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=FULL")
        assert [run("PRAGMA " + k) for k in ("journal_mode", "foreign_keys", "synchronous")] == ["wal", "1", "2"]
        version = sqlite3.sqlite_version
    assert run("SELECT count(*) FROM repositories") == "0"
    for sql in config[engine][label]:
        run(sql)
    run(f"""WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<{repos})
        INSERT INTO repositories(owner_user_id,name,disk_path,post_receive_sequence)
        SELECT u.id,'fixture-'||i,'/fixture-'||i||'.git',{hist} FROM n JOIN users u ON u.username='bench0'""")
    assert run("SELECT count(*),min(id),max(id) FROM repositories") == "64|1|64"
    run("INSERT INTO post_receive_repo_capacity(repo_id,pending) SELECT id,0 FROM repositories")
    if conn:
        conn.commit()
    global actor
    actor=int(run("SELECT id FROM users WHERE username='bench0'"))
    assert actor>0
    initial = batch([history])
    run("INSERT INTO lfs_inventory_epochs(repo_id) SELECT id FROM repositories ON CONFLICT(repo_id) DO NOTHING" if postgres
        else "INSERT OR IGNORE INTO lfs_inventory_epochs(repo_id) SELECT id FROM repositories")
    def epochs():
        return list(map(int,run("SELECT count(*),min(lfs_publication_seq),max(lfs_publication_seq) FROM lfs_inventory_epochs").split("|")))
    assert epochs()==[64,1,1]
    run("ANALYZE post_receive_pushes")
    if conn:
        conn.commit()

    compact=label in ("combined","compact")
    split=not postgres and label in ("split","combined")
    size=20 if compact else 40
    decode=("encode(oid,'hex')" if postgres else "lower(hex(oid))") if compact else "oid"
    def footprint():
        if postgres:
            return list(map(int,run("""SELECT pg_table_size('post_receive_object_pins'),
                pg_indexes_size('post_receive_object_pins')""").split("|")))
        return list(map(int,run("""SELECT sum(pgsize) FILTER(WHERE name='post_receive_object_pins'),
            sum(pgsize) FILTER(WHERE name<>'post_receive_object_pins') FROM dbstat
            WHERE name IN (SELECT name FROM sqlite_master WHERE tbl_name='post_receive_object_pins')""").split("|")))

    reads=list(probes[:3])+[f"SELECT {decode} FROM post_receive_object_pins WHERE repo_id=37 ORDER BY oid,sequence LIMIT 4097",
        f"SELECT {decode} FROM (SELECT DISTINCT oid FROM post_receive_object_pins WHERE repo_id=37 ORDER BY oid LIMIT 70001) t ORDER BY oid",
        f"SELECT {decode} FROM post_receive_object_pins WHERE repo_id=37 AND sequence=129"]
    def plans():
        if postgres:
            return [json.loads(run("EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) " + sql))[0] for sql in reads]
        return [conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall() for sql in reads]

    record = dict(variant=label, version=version, history=initial, before=footprint(), wal=[])
    record['observed'] = []
    record['live'] = []
    record['inventory'] = []
    record['elapsed'] = []
    record['epochs'] = []
    for step in range(1, rounds + 1):
        row,times = {},{}
        transactions = [dict(batches(hist + step, repo, label)) for repo in range(1, repos+1)]
        for phase in transactions[0]:
            if postgres:
                stats = "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'0/0')"
                sql = "".join("BEGIN;" + ";".join(t[phase]) + ";COMMIT;\n" for t in transactions)
                # One psql process for the phase. Server clock bracketing
                # includes sending the SQL and all individual durable commits.
                tick="SELECT EXTRACT(EPOCH FROM clock_timestamp())"
                a,start,stop,b=run(stats+";\n"+tick+";\n"+sql+tick+";\n"+stats).splitlines()
                row[phase]=int(b)-int(a)
                times[phase]=(float(stop)-float(start))*1000/repos
            else:
                start=time.monotonic_ns()
                row[phase] = sum(batch(t[phase]) for t in transactions)
                times[phase]=(time.monotonic_ns()-start)/1e6/repos
            expected = {"stage": "state='staged'", "publish": "publication_generation IS NOT NULL",
                        "seal": "state='ready' AND accepted IS NOT NULL", "claim": "state='ready' AND lease_token IS NOT NULL",
                        "retry": "state='ready' AND attempts=1 AND lease_token IS NULL AND error_code='replay_failed'",
                        "reclaim": "state='ready' AND attempts=2 AND lease_token='retry-'||id",
                        "effects": "state='ready'", "redact": "state='profiles' AND lease_token IS NULL AND attempts=0",
                        "profiles": "state='profiles' AND lease_token IS NOT NULL AND attempts=1",
                        "done": "state='done' AND lease_token IS NULL AND attempts=1"}
            assert run(f"SELECT count(*) FROM {table} WHERE sequence={hist + step} AND {expected[phase]}") == "64"
            if phase in ("seal","retry","redact","done"):
                record["observed"].append(observe(run, hist+step, label, phase))
            if phase=="seal":
                record["live"].append(footprint())
            if phase in ("seal", "redact"):
                n=widths[step-1]
                assert run(f"SELECT count(*),sum(CASE WHEN length(oid)={size} THEN 1 ELSE 0 END) FROM post_receive_object_pins")==f"{64*n}|{64*n}"
                aggregate="string_agg(oid,',' ORDER BY oid)" if postgres else "group_concat(oid,',')"
                actual=run(f"SELECT {aggregate} FROM (SELECT {decode} AS oid FROM post_receive_object_pins p WHERE repo_id=37 ORDER BY p.oid LIMIT 513) pins")
                assert actual==','.join(sorted(documents(hist+step,37)[0]['required_objects']))
                record['inventory'].append([step,phase,n,hashlib.sha256(actual.encode()).hexdigest()])
                if step == 1 and phase == "seal":
                    record["plans"] = plans()
        assert min(row.values()) > 0
        assert run("SELECT count(*) FROM post_receive_push_capacity WHERE pending<>0 OR bytes<>0")=="0"
        actual = list(map(int, run(check).split("|")))
        assert actual == [(hist + step) * repos, 0, 0, 0, 0, 15 * step * repos, 0], actual
        assert min(times.values())>0
        record["elapsed"].append(times)
        record["wal"].append(row)
        epoch=1+4*step+step//2
        assert epochs()==[64,epoch,epoch]
        record['epochs'].append(epoch)
    record.update(after=footprint(), final=actual)
    if postgres:
        record["updates"] = list(map(int, run("SELECT n_tup_upd,n_tup_hot_upd,n_tup_newpage_upd FROM pg_stat_user_tables WHERE relname='post_receive_pushes'").split("|")))
    else:
        assert not run("PRAGMA foreign_key_check") and run("PRAGMA integrity_check(1)") == "ok"
    # Rolled-back stage leaves no new occurrence, pins or charge.
    before=run(check)
    stage=dict(batches(hist+rounds+1,37,label))["stage"]
    if postgres:
        run("BEGIN;"+";".join(stage)+";ROLLBACK")
    else:
        conn.execute("BEGIN IMMEDIATE")
        for sql in stage:conn.execute(sql)
        conn.rollback()
    assert run(check)==before
    if split:assert run("SELECT count(*) FROM post_receive_plans")=="0"
    record["rollback"]=True
    # Exercise both changed projections and invalid-inventory handling.
    def pins(body, want):
        run(f"UPDATE {table} SET state='profiles',context='{body}' WHERE repo_id=37 AND sequence=129")
        assert run(f"SELECT {decode} FROM post_receive_object_pins WHERE repo_id=37 AND sequence=129") == want
        assert run("SELECT count(*) FROM post_receive_object_pins WHERE repo_id=37 AND sequence=129")=="1"
        run(f"UPDATE {table} SET state='done',context='{{}}' WHERE repo_id=37 AND sequence=129")
    for objects, want in [(['a'*40],'a'*40), (['b'*40],'b'*40), (json.dumps(['a'*40],separators=(',',':')), ''), (False, ''), ([None], '')]:
        before=json.dumps(dict(required_objects=['a'*40], credential='fixture'),separators=(',',':'))
        run(f"UPDATE {table} SET state='ready',context='{before}' WHERE repo_id=37 AND sequence=129")
        pins(json.dumps(dict(required_objects=objects)),want)
    pins(json.dumps(dict(required_objects=['Ab'*20,'ab'*20])),'ab'*20)
    if compact:
        for bad in ['0'*40,'z'*40,'f'*39+' ','f'*39+'\x00','é'*20,'A'*39,'f'*41]:
            if postgres and '\x00' in bad:continue  # jsonb rejects this document before projection
            pins(json.dumps(dict(required_objects=[bad])),'')
    if conn:conn.commit()
    # Cancel one unsealed occurrence and cascade-delete another while live.
    stage=dict(batches(hist+rounds+1,37,label))["stage"]
    batch(stage)
    if split:assert run("SELECT count(*) FROM post_receive_plans")==str(int(detach(label, hist+rounds+1)))
    clear="" if label in ("compact","current") else ",private_input=NULL"
    if split:clear+=",plan_id=NULL"
    cancel=[f"UPDATE {table} SET state='cancelled',context='{{}}',reserved_bytes=1{clear} WHERE repo_id=37 AND state='staged'"]
    if split:cancel.append(f"DELETE FROM post_receive_plans WHERE push_id IN (SELECT id FROM {table} WHERE repo_id=37 AND state='cancelled')")
    batch(cancel)
    assert run("SELECT count(*) FROM post_receive_object_pins")=="0"
    assert run("SELECT sum(pending) FROM post_receive_repo_capacity")=="0"
    assert run("SELECT sum(pending),sum(bytes) FROM post_receive_push_capacity")=="0|0"
    if split:assert run("SELECT count(*) FROM post_receive_plans")=="0"
    batch(dict(batches(hist+rounds+2,37,label))["stage"])
    if split:
        assert run("SELECT count(*) FROM post_receive_plans")=="1"
        assert run(f"SELECT count(*) FROM {table} p JOIN post_receive_plans s ON s.push_id=p.plan_id WHERE p.repo_id=37 AND p.state='staged'")=="1"
    assert run("SELECT count(*) FROM post_receive_object_pins")=="512"
    run("DELETE FROM repositories WHERE id=37")
    if conn:
        conn.commit()
    assert run("SELECT count(*) FROM post_receive_pushes WHERE repo_id=37") == "0"
    assert run("SELECT count(*) FROM post_receive_effects WHERE repo_id=37") == "0"
    assert run("SELECT count(*) FROM post_receive_object_pins")=="0"
    assert run("SELECT sum(pending),sum(bytes) FROM post_receive_push_capacity")=="0|0"
    if conn:assert not run("PRAGMA foreign_key_check") and run("PRAGMA integrity_check(1)")=="ok"
    if split:assert run("SELECT count(*) FROM post_receive_plans")=="0"
    record["cascade"]=True
    # A backlog of eight overlapping active receipts on one repository.
    # Check that LFS keeps multiplicity while backup/copy sees distinct OIDs.
    held=[]
    for seq in range(hist+rounds+1,hist+rounds+9):
        tx=dict(batches(seq,38,label))
        held.append([batch(tx[k]) for k in ('stage','publish','seal')])
    run("ANALYZE post_receive_object_pins")
    if conn:conn.commit()
    expected=sorted(x for seq in range(137,145) for x in documents(seq,38)[0]["required_objects"])
    assert len(expected)==4096 and len(set(expected))==519
    assert run("SELECT count(*),count(DISTINCT oid) FROM post_receive_object_pins WHERE repo_id=38")=="4096|519"
    reads=[q.replace("repo_id=37","repo_id=38").replace("sequence=129","sequence=144") for q in reads[3:]]
    for query,oids in zip(reads[:2],[expected,sorted(set(expected))]):
        if postgres:
            # The fixture subprocess retains only its final 64 KiB.
            values=[]
            for offset in range(0,len(oids)+1,1024):
                values.extend(run(f"SELECT * FROM ({query}) q LIMIT 1024 OFFSET {offset}").splitlines())
        else:
            values=[r[0] for r in conn.execute(query).fetchmany(4097)]
        assert values==oids
    record["overlap"]=[held,plans(),footprint(),hashlib.sha256(','.join(expected).encode()).hexdigest()]
    run("DELETE FROM repositories WHERE id=38")
    if conn:conn.commit()
    assert run("SELECT count(*) FROM post_receive_object_pins")=="0"
    assert run("SELECT sum(pending),sum(bytes) FROM post_receive_push_capacity")=="0|0"
    record["detached"]=split
    # Outside the 512 timed occurrences. Run the same real triggers, but
    # generate the large synthetic inventory directly; never transfer a
    # multi-megabyte result. These are storage, not replay-policy checks.
    assert run("SELECT count(*) FROM post_receive_object_pins")=="0"
    record['dead']=[]
    for seq,n in [(145,70000),(146,70001)]:
        def pin(k):return hashlib.sha256(f"large/{k}".encode()).hexdigest()[:40]
        inventory=[pin(i) for i in range(n)]
        context=encode({"required_objects":inventory})
        charge=len(context)+4096+2*split
        storage="{}" if split else context
        assert charge<4194304
        identifier=f"large-{seq}"
        pred=f" WHERE repo_id=39 AND id='{identifier}'"
        extra=",plan_id" if split else ""
        value=f",'{identifier}'" if split else ""
        stage=[f"UPDATE repositories SET post_receive_sequence={seq} WHERE id=39",
            f"INSERT INTO {table}{cols}{extra}) VALUES('{identifier}',39,{actor},FALSE,{seq},'{storage}',{charge},4096,{now},{now},'staged',TRUE{value})",
            "UPDATE post_receive_repo_capacity SET pending=pending+1 WHERE repo_id=39",
            f"UPDATE post_receive_push_capacity SET pending=pending+1,bytes=bytes+{charge} WHERE id=7"]
        if split:
            assert run("SELECT count(*) FROM post_receive_plans")=="0"
            stage.insert(1,f"INSERT INTO post_receive_plans(push_id,body) VALUES('{identifier}','{context}')")
        costs=[batch(stage)]
        content="(SELECT body FROM post_receive_plans WHERE push_id=plan_id)" if split else "context"
        def retained():
            assert run(f"SELECT length({content}) FROM {table}{pred}")==str(len(context))
            if split:assert run("SELECT count(*) FROM post_receive_plans")=="1"
            assert run("SELECT sum(pending),sum(bytes) FROM post_receive_push_capacity")==f"1|{charge}"
            assert run("SELECT sum(pending) FROM post_receive_repo_capacity")=="1"
            assert run("SELECT count(*),min(length(oid)),max(length(oid)) FROM post_receive_object_pins WHERE repo_id=39")==(
                f"{n}|{size}|{size}" if n<=70000 else "1|0|0")
        retained()
        if split:
            for sql,why in [(f"UPDATE post_receive_plans SET body='{{}}' WHERE push_id='{identifier}'","cannot edit replay plan"),
                            (f"UPDATE {table} SET plan_id=NULL{pred}","invalid plan transition"),
                            (f"DELETE FROM post_receive_plans WHERE push_id='{identifier}'","FOREIGN KEY constraint failed")]:
                try:
                    with conn:conn.execute(sql)
                except sqlite3.IntegrityError as e:assert str(e)==why
                else:raise AssertionError('lost immutable plan')
                retained()
        costs.append(batch([f"UPDATE {table} SET state='dead',error_code='attempt_limit',attempts=5{pred} AND state='staged'"],after_refusal=split))
        retained()
        assert run(f"SELECT count(*) FROM {table}{pred} AND state='dead' AND accepted IS NULL")=="1"
        # The unique unsealed fence must reject this second staged occurrence.
        run(f"""INSERT INTO {table}{cols}) VALUES('conflict-{seq}',39,{actor},FALSE,{seq+1000},'{{}}',3,1,{now},{now},'staged',TRUE)
            ON CONFLICT DO NOTHING""")
        if conn:conn.commit()
        assert run(f"SELECT count(*) FROM {table} WHERE id='conflict-{seq}'")=="0"
        if n<=70000:
            # A storage-only repair moves through sealed ready and dead.
            costs.append(batch([f"UPDATE {table} SET state='ready',accepted='[]',accepted_at={now},attempts=0,error_code=NULL{pred} AND state='dead' AND accepted IS NULL"]))
            retained()
            costs.append(batch([f"UPDATE {table} SET state='dead',attempts=5,error_code='replay_failed'{pred} AND state='ready'"]))
            retained()
            assert run(f"SELECT count(*) FROM {table}{pred} AND state='dead' AND accepted IS NOT NULL")=="1"
            end="done"
        else:
            end="cancelled"
        unlink=",plan_id=NULL" if split else ""
        terminal=[f"UPDATE {table} SET state='{end}',context='{{}}',reserved_bytes=1{unlink}{pred} AND state='dead'"]
        if split:terminal.append(f"DELETE FROM post_receive_plans WHERE push_id='{identifier}'")
        costs.append(batch(terminal))
        if split:assert run("SELECT count(*) FROM post_receive_plans")=="0"
        assert run(f"SELECT count(*) FROM {table}{pred} AND state='{end}'")=="1"
        assert run("SELECT count(*) FROM post_receive_object_pins")=="0"
        assert run("SELECT sum(pending),sum(bytes) FROM post_receive_push_capacity")=="0|0"
        assert run("SELECT sum(pending) FROM post_receive_repo_capacity")=="0"
        record['dead'].append([n,charge,end,costs])
    record['cleanup']=list(map(int,run(check).split('|')))
    assert record['cleanup'][:6]==[62*136+2,0,0,0,0,62*8*15]
    if conn:assert not run("PRAGMA foreign_key_check") and run("PRAGMA integrity_check(1)")=="ok"
    result["samples"].append(record)
    print(label, record["before"], record["after"], record.get("updates"), actual)


def main():
    args = bench.parse_args()
    pg = os.environ.get("GITSERV_TEST_DATABASE_URL")
    assert bool(pg) == postgres and args.binary and not args.url
    for label in sorted(config[engine], reverse=order == "reverse"):
        print("start", label)
        with tempfile.TemporaryDirectory() as temp, bench.disposable_database(pg) as url:
            work = Path(temp)
            with bench.serving(args, work, url, work) as (base, _, _):
                bench.local_account(base, "bench0", True, None)
            if postgres:
                sample(label, url, None, None)
            else:
                path = work / "state" / "gitserv.db"
                with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)) as conn:
                    sample(label, url, path, conn)
    (out / "plans.json").write_text(json.dumps(result, sort_keys=True) + "\n")


main()
