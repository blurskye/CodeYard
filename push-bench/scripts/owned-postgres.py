#!/usr/bin/env python3
"""Bind physical PostgreSQL operations to the private builder-test fixture."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from urllib.parse import urlsplit

IDENTITY = """SELECT json_build_array(current_setting('data_directory'),
    (SELECT system_identifier::text FROM pg_control_system()),
    host(inet_server_addr()), inet_server_port(),
    current_setting('max_connections'), current_setting('max_locks_per_transaction'))"""


def connect(url, socket_dir=None):
    parsed = urlsplit(url)
    if (parsed.scheme != "postgres" or parsed.hostname != "127.0.0.1" or not parsed.port
            or parsed.fragment or parsed.query or not re.fullmatch(r"/[a-z0-9_]+", parsed.path)
            or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]*", parsed.username or "")
            or not re.fullmatch(r"[0-9a-f]{64}", parsed.password or "")):
        raise ValueError("expected a private builder-test loopback URL")
    # No libpq service, alternate host/target, or per-user psql configuration.
    env = {name: value for name, value in os.environ.items() if not name.startswith("PG")}
    env.update(PGHOST=str(socket_dir or parsed.hostname), PGPORT=str(parsed.port),
               PGDATABASE=parsed.path[1:], PGUSER=parsed.username, PGPASSWORD=parsed.password,
               PGCONNECT_TIMEOUT="5", PGOPTIONS="-c statement_timeout=10000")
    return parsed.port, env


def query(psql, env):
    result = subprocess.run([psql, "-XAtw", "-v", "ON_ERROR_STOP=1", "-c", IDENTITY], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=20)
    result = json.loads(result.stdout)
    if not (isinstance(result, list) and len(result) == 6 and isinstance(result[0], str)
            and isinstance(result[1], str) and re.fullmatch(r"[0-9]+", result[1])
            and all(isinstance(setting, str) and re.fullmatch(r"[1-9][0-9]{0,6}", setting)
                    for setting in result[4:])):
        raise ValueError("malformed fixture server identity")
    return result


def private(path, kind):
    info = path.lstat()
    if not kind(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("fixture path is not private and owned")


def run(action, psql, *args):
    data = Path(os.environ["GITSERV_TEST_POSTGRES_DATA"])
    if not data.is_absolute() or data.name != "data" or data.resolve(strict=True) != data:
        raise ValueError("expected canonical fixture data directory")
    private(data.parent, stat.S_ISDIR)
    private(data, stat.S_ISDIR)
    record = data.parent / ".codeyard-owned-postgres"
    marker = os.environ["GITSERV_TEST_POSTGRES_MARKER"]
    if not re.fullmatch(r"[0-9a-f]{64}", marker):
        raise ValueError("expected the run's PostgreSQL marker")
    port, tcp = connect(os.environ["OWNED_PG_URL"])
    # This socket lives in a private directory only the owned postmaster could bind.
    _, unix = connect(os.environ["OWNED_PG_URL"], data.parent)
    local = query(psql, unix)
    if local[0] != str(data) or local[2:4] != [None, None]:
        raise ValueError("private socket does not identify the owned postmaster")
    identity = {"marker": marker, "data": str(data), "system": local[1], "port": port,
                "user": tcp["PGUSER"]}
    if action != "register":
        private(record, stat.S_ISREG)
        with record.open("rb") as file:
            if json.loads(file.read(8193)) != identity:
                raise ValueError("stale or mismatched fixture ownership record")
    live = query(psql, tcp)
    if live[:2] != local[:2] or live[2:4] != ["127.0.0.1", port]:
        raise ValueError("TCP endpoint does not identify the owned loopback postmaster")
    if action == "register":
        with record.open("x") as file:  # builder-test invokes with umask 077
            json.dump(identity, file)
        return
    if action == "backup":
        backup, target = args
        # Use the verified private socket, not a new connection to a TCP port
        # that could be rebound after verification.
        unix.pop("PGOPTIONS")
        subprocess.run([backup, "-w", "-D", target, "-R", "-X", "stream", "--checkpoint=fast"],
                       env=unix, check=True, timeout=300)
        print(*live[4:])
    elif action == "crash-restart":
        ctl, = args
        # Reuse the verified postmaster's saved startup options.
        subprocess.run([ctl, "-D", data, "-l", data.parent / "restart.log",
                        "-m", "immediate", "-w", "-t", "60", "restart"],
                       check=True, timeout=125)
    elif action != "check":
        raise ValueError("unknown physical fixture operation")


if __name__ == "__main__":
    try:
        run(*sys.argv[1:])
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"Owned PostgreSQL fixture check failed: {error}")
