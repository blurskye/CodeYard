"""Local file-transport controls: same commit/push/fetch verifier, no forge or network."""
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench


class Bare:
    postmaster = None
    args = SimpleNamespace(profile=False, process_profile=False, count_db_io=False,
                           count_statements=False, drain_queue=False, verify_push=True,
                           timeout=45, seconds=60, topology="isolated")
    accounts = [None]
    env = staticmethod(lambda account, transport: bench.GIT_ENV)
    remote = staticmethod(lambda repo, transport: repo.as_uri())
    client = bench.Fixture.client

    def __init__(self, root, options):
        self.work = root
        self.repos = []
        seed = root / "seed"
        seed.mkdir()
        bench.require(bench.git("-C", seed, "init", "-q", "-b", "main"), "init seed")
        (seed / "payload").write_text("seed\n")
        bench.require(bench.git("-C", seed, "add", "payload"), "stage seed")
        bench.require(bench.git("-C", seed, "commit", "-qm", "Seed"), "commit seed")
        for i in range(8):
            repo = root / f"push-{i}.git"
            bench.require(bench.git("init", "-q", "--bare", "-b", "main", repo), "init bare")
            for key, value in options.items():
                bench.require(bench.git("-C", repo, "config", key, value), "configure Git")
                status, saved = bench.command(["git", "-C", repo, "config", "--get", key], env=bench.GIT_ENV)
                assert status == 0 and saved.strip() == value
            bench.require(bench.git("-C", seed, "push", "--porcelain", repo.as_uri(),
                                    "HEAD:refs/heads/main"), "seed bare")
            self.repos.append(repo)


def main(mode, path):
    assert __debug__ and mode in ("bare", "packed")
    affinity = sorted(os.sched_getaffinity(0))
    assert len(affinity) == 4 and affinity == bench.cpu_mask("CY_CLIENT") == bench.cpu_mask("CY_SERVER")
    options = {} if mode == "bare" else {
        "core.fsync": "all", "core.fsyncMethod": "batch", "receive.unpackLimit": "1",
    }
    path.mkdir()
    with tempfile.TemporaryDirectory(prefix="cy-file-") as temp:
        root = Path(temp)
        fixture = Bare(root, options)
        (path / "probe").write_text("ready\n")
        # This process owns both Git sides. Account for the Python driver, clients
        # and receive-pack together; there is no separate service or replay queue.
        empty = SimpleNamespace(url=None, pending=lambda: (0, 0, 0))
        row = bench.workload(fixture, "push", "file", 8, os.getpid(), root, empty)
        row["cpu_scope"] = "driver_clients_and_receivers"
        row["combined_seconds"] = row.pop("server_cpu_seconds")
        for key in ("cpu_per_accepted", "active_server_and_database", "queue_series", "queue_stages", "initial"):
            del row[key]
        config = dict(database=None, mode=mode, receiver_options=options, affinity=affinity,
                      topology="isolated", repositories=8, window_seconds=60)
        (path / "results.json").write_text(json.dumps(dict(configuration=config, rows=[row]), indent=2))
        assert row["prepared_clients"] == 8 and row["verified"] == row["completed"] > 0
        assert row["verified_late"] == row["drain"].get("ok", 0) <= 8
        assert not row["errors"] and not row["unverified"] and set(row["drain"]) <= {"ok"}
        print(mode, "on time", row["verified"], "late", row["verified_late"], "rate", row["rate"])


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
