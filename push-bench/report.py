"""Summarize independently verified ACKs; show failed attempts and late ACKs separately."""
import json
import os
from pathlib import Path
import sys

path = Path(sys.argv[1])
data = json.loads(path.read_text())
seconds = data["configuration"]["window_seconds"]
for row in data["rows"]:
    on_time, late = row["verified"], row["verified_late"]
    elapsed = row["wall_seconds"] + row["queue_drain_seconds"]
    print(f"{row['transport']} C{row['clients']} verified={on_time} late={late} "
          f"verified/s={on_time / seconds:.3f} batch/s={(on_time + late) / elapsed:.3f} "
          f"p95_ms={row['ms'][1]} pending={row['queue_pending']} "
          f"drain_s={row['queue_drain_seconds']:.3f} errors={row['errors']} tail={row['drain']}")
    assert data["configuration"]["replay_workers"] == int(os.environ["REPLAY_WORKERS"])
    assert not row["errors"] and set(row["drain"]) <= {"ok"}
    assert row["prepared_clients"] == row["clients"] == 8
    assert on_time == row["completed"] > 0 and late == row["drain"].get("ok", 0) <= 8
    assert not row["unverified"] and not row["queue_pending_after_drain"]
    assert row["queue_dead_after"] == row["queue_dead_before"] == 0
    if data["configuration"]["database"] == "sqlite":
        assert not row["plans"] and row["cpu_per_accepted"]["postgres"] is None
        continue
    states = row["queue_stages"]
    print("seconds prepared staged replay search profiles leased delayed repeated")
    print("boundary", states[11], "after clients", states[12], "final", states[-1])
    assert all(sum(s[1:6]) == point[2] for s, point in zip(states, row["queue_series"]))
    assert sum(states[12][1:6]) == row["queue_pending"]
    assert sum(states[-1][1:6]) == row["queue_pending_after_drain"]
    settings, totals, ranked = row["plans"]
    assert int(settings[4]) // 10000 == int(os.environ["PG_MAJOR"])
    assert data["configuration"]["statement_cache"] == int(os.environ["CACHE_CAP"])
    assert settings[7] > 0 and settings[8] > 0
    mode = os.environ["PLAN_MODE"]
    assert settings[0] == ("force_generic_plan" if mode == "generic" else "auto")
    assert settings[1:4] == ["off", "on", "top"]
    assert settings[6] == ("1" if mode == "ordered" else "8")
    assert totals[0] > 0 and totals[1] > 0 and ranked
    print("calls plans plan_ms exec_ms jit_functions jit_ms generic custom wal_bytes blocks_read")
    print("plan counters", settings, "per ACK", [round(v/(on_time+late), 2) for v in totals])
    for stat in ranked:
        if stat not in ranked[:5] and stat[0] != "direct_git_grant":
            continue
        print(stat[:2], [round(v/(on_time+late), 2) for v in stat[2:]])
expected = ["http", "ssh"]
if os.environ["WIRE_ORDER"] == "ssh-first":
    expected.reverse()
assert [row["transport"] for row in data["rows"]] == expected
