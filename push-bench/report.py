"""Summarize independently verified ACKs; show failed attempts and late ACKs separately."""
import json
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
assert [row["transport"] for row in data["rows"]] == ["http", "ssh"]
