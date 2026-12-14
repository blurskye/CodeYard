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


# All layouts admit identical total inputs, isolate credentials by the
# profile handoff and retire the plan at done. The synthetic rule input
# models changing payload size, not actual rule execution.
widths=(8,8,30,30,120,120,640,640)

def detach(label, seq, repo=37):
    return label=="detached" or (label=="large" and len(encode(documents(seq,repo)[1]))>4096)

def documents(seq,repo):
    def oid(k):return hashlib.sha256(f"{seq}/{repo}/{k}".encode()).hexdigest()[:40]
    inv={"required_objects":[oid(i) for i in range(4)]}
    width=widths[min(seq-hist-1,7)]
    update=dict(reference="refs/heads/main",old=oid(1),new=oid(2))
    plan=dict(repo_id=repo,owner_kind="user",owner="bench0",is_private=False,
              updates=[update],default_branch="main",rule_snapshot={"inputs":[oid(i) for i in range(4,4+width)]})
    private=dict(credential={"subject":"fixture","salt":oid(900)},browser_session=oid(901))
    return inv,plan,private,[update]

def encode(doc):return json.dumps(doc,separators=(',',':'),sort_keys=True)

def batches(seq,repo,label):
    inv,plan,private,accepted=documents(seq,repo)
    side=detach(label,seq,repo)
    clean=inv if side else {**inv,**plan}
    context=encode({**clean,**private} if label=="current" else clean)
    reserve=4096+2+len(encode({**inv,**plan,**private}))
    assert reserve<40000
    identifier=f"10000000-0{seq}-4000-8000-{repo:012}"
    selection=f" WHERE id='{identifier}' AND sequence={seq}"
    def change(assign,condition):return f"UPDATE {table} SET {assign}{selection} AND {condition}"
    extra="" if label=="current" else ",private_input"
    val="" if label=="current" else f",'{encode(private)}'"
    stage=[f"UPDATE repositories SET post_receive_sequence={seq},contribution_version=contribution_version+1 WHERE id={repo}",
        f"""INSERT INTO {table}{cols}{extra}) SELECT '{identifier}',
            r.id,r.owner_user_id,FALSE,{seq},'{context}',{reserve},4096,{now},{now},'staged',TRUE{val}
            FROM repositories r WHERE r.id={repo}""",
        f"UPDATE post_receive_repo_capacity SET pending=pending+1 WHERE repo_id={repo}",
        f"UPDATE post_receive_push_capacity SET pending=pending+1,bytes=bytes+{reserve} WHERE id={repo%16}"]
    if side:stage.append(f"INSERT INTO post_receive_plans(push_id,body) VALUES('{identifier}','{encode(plan)}')")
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
    redact=f"context='{encode(clean)}'" if label=="current" else "private_input=NULL"
    yield "redact",[change(f"state='profiles',{redact},attempts=0,error_code=NULL,{release}",f"state='ready' AND lease_token='{prefix}'||id")]
    yield "profiles",[change(claim,"state='profiles' AND lease_token IS NULL")]
    done=[change(f"state='done',context='{{}}',accepted='[]',reserved_bytes=1,{release}","state='profiles' AND lease_token='claim-'||id")]
    if side:done.append(f"DELETE FROM post_receive_plans WHERE push_id='{identifier}' AND EXISTS(SELECT 1 FROM {table} WHERE id='{identifier}' AND state='done')")
    yield "done",done

def observe(run,seq,label,phase):
    side=label in ("detached","large")
    auth="p.private_input" if label!="current" else "NULL"
    payload="s.body" if side else "NULL"
    join=" LEFT JOIN post_receive_plans s ON s.push_id=p.id" if side else ""
    if side:assert int(run("SELECT count(*) FROM post_receive_plans"))==(64 if phase!="done" and detach(label,seq) else 0)
    if label!="current":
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

def wal_frame(path):
    # One connection after the server stopped. Require matching WAL-index
    # headers and account for checkpoint resets via salt, not file size.
    with open(str(path) + "-shm", "rb") as f:
        b = f.read(96)
    assert b[:48] == b[48:] and b[12] == 1 and struct.unpack_from("=I", b)[0] == 3007000
    size, frame = struct.unpack_from("=HI", b, 14)
    assert size == 4096 and frame > 0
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

    def batch(stmts):
        if postgres:
            stats = "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'0/0')"
            data = run(stats + "; BEGIN;" + ";".join(stmts) + "; COMMIT;" + stats)
            a, b = map(int, data.splitlines())
            return b - a
        a = wal_frame(path)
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
    initial = batch([history])
    run("ANALYZE post_receive_pushes")
    if conn:
        conn.commit()

    split = label in ("detached", "large")
    def footprint():
        if postgres:
            return list(map(int, run(f"""SELECT pg_table_size('{table}'),pg_indexes_size('{table}'),
                COALESCE(pg_total_relation_size(to_regclass('post_receive_plans')),0)""").split("|")))
        return list(map(int, run(f"""SELECT sum(pgsize) FILTER (WHERE name='{table}'),
             sum(pgsize) FILTER (WHERE name<>'{table}' AND name NOT LIKE '%post_receive_plans%'),
             COALESCE(sum(pgsize) FILTER (WHERE name LIKE '%post_receive_plans%'),0) FROM dbstat
             WHERE name IN (SELECT name FROM sqlite_master WHERE tbl_name IN ('{table}','post_receive_plans'))""").split("|")))

    reads = list(probes)
    fields="p.context,p.accepted"+("" if label=="current" else ",p.private_input")+(",s.body" if split else "")
    join=" LEFT JOIN post_receive_plans s ON s.push_id=p.id" if split else ""
    reads.append(f"SELECT {fields} FROM {table} p{join} WHERE p.repo_id=37 AND p.sequence=129")
    def plans():
        if postgres:
            return [json.loads(run("EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) " + sql))[0] for sql in reads]
        return [conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall() for sql in reads]

    record = dict(variant=label, version=version, history=initial, before=footprint(), wal=[])
    assert (record["before"][2] > 0) == split
    record['observed'] = []
    record['live'] = []
    for step in range(1, rounds + 1):
        row = {}
        transactions = [dict(batches(hist + step, repo, label)) for repo in range(1, repos+1)]
        for phase in transactions[0]:
            if postgres:
                stats = "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'0/0')"
                sql = "".join("BEGIN;" + ";".join(t[phase]) + ";COMMIT;\n" for t in transactions)
                a,b = map(int, run(stats + ";\n" + sql + stats).splitlines())
                row[phase] = b-a
            else:
                row[phase] = sum(batch(t[phase]) for t in transactions)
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
                assert run("SELECT count(*),sum(CASE WHEN length(oid)=40 THEN 1 ELSE 0 END) FROM post_receive_object_pins") == "256|256"
                if step == 1 and phase == "seal":
                    record["plans"] = plans()
        assert min(row.values()) > 0
        assert run("SELECT count(*) FROM post_receive_push_capacity WHERE pending<>0 OR bytes<>0")=="0"
        actual = list(map(int, run(check).split("|")))
        assert actual == [(hist + step) * repos, 0, 0, 0, 0, 15 * step * repos, 0], actual
        record["wal"].append(row)
    record.update(after=footprint(), final=actual)
    if postgres:
        record["updates"] = list(map(int, run("SELECT n_tup_upd,n_tup_hot_upd,n_tup_newpage_upd FROM pg_stat_user_tables WHERE relname='post_receive_pushes'").split("|")))
    else:
        assert not run("PRAGMA foreign_key_check") and run("PRAGMA integrity_check(1)") == "ok"
    # Failed stage leaves no new occurrence, private input, plan, pins or charge.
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
        assert run("SELECT oid FROM post_receive_object_pins WHERE repo_id=37 AND sequence=129") == want
        assert run("SELECT count(*) FROM post_receive_object_pins WHERE repo_id=37 AND sequence=129")=="1"
        run(f"UPDATE {table} SET state='done',context='{{}}' WHERE repo_id=37 AND sequence=129")
    for objects, want in [(['a'*40],'a'*40), (['b'*40],'b'*40), (json.dumps(['a'*40],separators=(',',':')), ''), (False, ''), ([None], '')]:
        before=json.dumps(dict(required_objects=['a'*40], credential='fixture'),separators=(',',':'))
        run(f"UPDATE {table} SET state='ready',context='{before}' WHERE repo_id=37 AND sequence=129")
        pins(json.dumps(dict(required_objects=objects)),want)
    if conn:conn.commit()
    # Cancel one unsealed occurrence and cascade-delete another while live.
    stage=dict(batches(hist+rounds+1,37,label))["stage"]
    batch(stage)
    if split:assert run("SELECT count(*) FROM post_receive_plans")==str(int(detach(label, hist+rounds+1)))
    clear="" if label=="current" else ",private_input=NULL"
    cancel=[f"UPDATE {table} SET state='cancelled',context='{{}}',reserved_bytes=1{clear} WHERE repo_id=37 AND state='staged'"]
    if split:cancel.append(f"DELETE FROM post_receive_plans WHERE push_id IN (SELECT id FROM {table} WHERE repo_id=37 AND state='cancelled')")
    batch(cancel)
    assert run("SELECT count(*) FROM post_receive_object_pins")=="0"
    assert run("SELECT sum(pending) FROM post_receive_repo_capacity")=="0"
    assert run("SELECT sum(pending),sum(bytes) FROM post_receive_push_capacity")=="0|0"
    if split:assert run("SELECT count(*) FROM post_receive_plans")=="0"
    batch(dict(batches(hist+rounds+2,37,label))["stage"])
    if split:assert run("SELECT count(*) FROM post_receive_plans")=="1"
    run("DELETE FROM repositories WHERE id=37")
    if conn:
        conn.commit()
    assert run("SELECT count(*) FROM post_receive_pushes WHERE repo_id=37") == "0"
    assert run("SELECT count(*) FROM post_receive_effects WHERE repo_id=37") == "0"
    if split:assert run("SELECT count(*) FROM post_receive_plans")=="0"
    assert run("SELECT count(*) FROM post_receive_object_pins")=="0"
    assert run("SELECT sum(pending),sum(bytes) FROM post_receive_push_capacity")=="0|0"
    record["cascade"]=True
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
