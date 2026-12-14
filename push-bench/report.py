"""Require exact Git and workflow receipts, including the tail after each window."""
import json
import os
from pathlib import Path
import sys

data = json.loads(Path(sys.argv[1]).read_text())
c = data["configuration"]
assert __debug__ and sys.flags.isolated
assert c["database"] == os.environ["ENGINE"] and c["topology"] == os.environ["LAYOUT"]
assert c["users"] == 3 and c["available_cpus"] == 4 and c["window_seconds"] == 60
assert c["statement_cache"] == "server-default"
assert c["replay_workers"] == c["started_workers"] == {"w2": 2, "w4": 4}[c["build"]]
assert c["postgres_pool"] is c["receive_slots"] is None
if c["database"] == "postgres":
    print("postgres settings", c["settings"])
    assert c["settings"] == ["190000", "auto", "off", "on", "on", "on"]
    print("JIT available and cost thresholds", c["jit"])
    assert c["jit"] == ["f", "100000", "500000", "500000"]
else:
    assert c["journal"] == "wal"
assert c["build"] == os.environ["BUILD"]
assert c["role"] == "mixed" and c["membership"] == "8|0|4|4"
assert c["db_order"] == os.environ["DB_ORDER"]
for r in data["rows"]:
    on, late, n = r["verified"], r["verified_late"], r["clients"]
    elapsed = r["wall_seconds"] + r["queue_drain_seconds"]
    print(f"Preview {c['build']} {c['database']} {r['transport']} C{n} verified={on} late={late} verified/s={on/60:.3f} "
          f"batch/s={(on+late)/elapsed:.3f} p95_ms={r['ms'][1]} pending={r['queue_pending']} "
          f"drain_s={r['queue_drain_seconds']:.3f} errors={r['errors']} tail={r['drain']} "
          f"reads={r['reads']} workflow={r['workflow']}")
for label, api in [("serial", data["serial"]), *((r["transport"], r["api"]) for r in data["rows"])]:
    print(label, api["samples"], api["errors"])
    assert api["writes"] == {"ack:once": api["samples"]["create"]["n"]}
    assert not api["errors"]
    counts = {v["n"] for v in api["samples"].values()}
    assert len(counts) == 1 and min(counts) > 0
    if label == "serial":
        assert counts == {48}
assert [(r["transport"], r["clients"]) for r in data["rows"]] == [
    (wire, n) for wire in (["http", "ssh"] if os.environ["FIRST"] == "http" else ["ssh", "http"])
    for n in (8,)]
for r in data["rows"]:
    n = r["clients"]
    assert r["prepared_clients"] == n and not r["errors"] and set(r["drain"]) <= {"ok"}
    assert len(r["receipts"]) == r["verified"] + r["verified_late"]
    assert r["verified"] == r["completed"] > 0 and r["verified_late"] == r["drain"].get("ok", 0) <= n
    assert not r["unverified"] and not r["queue_pending_after_drain"]
    assert r["queue_dead_after"] == r["queue_dead_before"] == 0
    assert r["reads"]["ok"] > 0 and not r["reads"]["errors"]
    w = r["workflow"]
    assert w["expected"] == w["found"] > 0 and not w["missing"] and not w["unexpected"]
    assert w["states"] == {"queued": w["found"]}

    assert r["seed_state"][1:] == r["index_states"][-1][1:] == [0, 9, 0, 0, 0, 0, 0]
    assert len(r["histories"]) == n and all(v and v["exact"] for v in r["histories"])
first, second = data["rows"]
assert all(a["tip"] == b["anchor"] for a,b in zip(first["histories"], second["histories"], strict=True))

assert all(v["anchor"] == c["seed"] for v in first["histories"])
