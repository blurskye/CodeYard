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
    assert row["prepared_clients"] == row["clients"]
    assert on_time == row["completed"] and late == row["drain"].get("ok", 0)
    assert not row["unverified"] and not row["queue_pending_after_drain"]
    assert row["queue_dead_after"] == row["queue_dead_before"] == 0
    settings, totals, ranked = row["plans"]
    assert settings[0] == 'auto' and settings[2:5] == ['on','top','160016']
    assert settings[6:] == ['8','100000','500000','500000']
    assert settings[1] == ('off' if os.environ['ARM']=='off' else 'on')
    if os.environ['ARM']=='off':
        assert not settings[5] and totals[4:6]==[0,0]
    else:
        assert settings[5], settings
    assert not row['errors'] and set(row['drain']) <= {'ok'}
    assert totals[0] > 0 and totals[1] > 0 and ranked
    print("calls plans plan_ms exec_ms jit_functions jit_ms wal_bytes blocks_read")
    print("plan counters", settings, "per ACK", [round(v/(on_time+late), 2) for v in totals])
    for stat in ranked:
        if stat not in ranked[:5] and stat[0] != "direct_git_grant":
            continue
        print(stat[:2], stat[-1], [round(v/(on_time+late), 2) for v in stat[2:-1]])
expected = ["http", "ssh"]
if os.environ["WIRE_ORDER"] == "ssh-first":
    expected.reverse()
assert [row["transport"] for row in data["rows"]] == expected
