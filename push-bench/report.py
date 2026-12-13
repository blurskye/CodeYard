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
assert c["replay_workers"] is c["postgres_pool"] is c["receive_slots"] is None
if c["database"] == "postgres":
    print("postgres settings", c["settings"])
    assert c["settings"] == ["190000", "auto", "off", "on", "on", "on"]
    assert c["role"] == os.environ["ROLE"]
    assert c["membership"] == ("8|0|8|0" if c["role"] == "owner" else "8|0|0|8")
for r in data["rows"]:
    on, late, n = r["verified"], r["verified_late"], r["clients"]
    elapsed = r["wall_seconds"] + r["queue_drain_seconds"]
    print(f"{r['transport']} C{n} verified={on} late={late} verified/s={on/60:.3f} "
          f"batch/s={(on+late)/elapsed:.3f} p95_ms={r['ms'][1]} pending={r['queue_pending']} "
          f"drain_s={r['queue_drain_seconds']:.3f} errors={r['errors']} tail={r['drain']} "
          f"reads={r['reads']} workflow={r['workflow']}")
assert [(r["transport"], r["clients"]) for r in data["rows"]] == [
    (wire, n) for wire in (["http", "ssh"] if os.environ["FIRST"] == "http" else ["ssh", "http"])
    for n in (8,)]
for r in data["rows"]:
    n = r["clients"]
    settings, totals, queries = r["plans"]
    assert settings[:5] == ["auto", "off", "on", "top", "190000"]
    assert totals[0] > 0 and totals[1] > 0 and totals[2] > 0 and queries
    assert all(len(q[-1]) == len(c["markers"]) for q in queries)
    assert r["prepared_clients"] == n and not r["errors"] and set(r["drain"]) <= {"ok"}
    assert r["verified"] == r["completed"] > 0 and r["verified_late"] == r["drain"].get("ok", 0) <= n
    assert not r["unverified"] and not r["queue_pending_after_drain"]
    assert r["queue_dead_after"] == r["queue_dead_before"] == 0
    assert r["reads"]["ok"] > 0 and not r["reads"]["errors"]
    w = r["workflow"]
    assert w["expected"] == w["found"] > 0 and not w["missing"] and not w["unexpected"]
    assert w["states"] == {"queued": w["found"]}
