"""Disposable benchmark databases and libpq connections to the same PostgreSQL target."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import urllib.parse as u

if __name__ == "__main__":
    # Isolated Python omits the script's own directory from the module path.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from fixture_process import command


class PostgresFixtureError(Exception):
    pass


def libpq(url, *, isolated=False):
    """Translate SQLx spellings and keep passwords out of CLI arguments."""
    parts = u.urlsplit(url)
    if parts.scheme not in ("postgres", "postgresql"):
        raise PostgresFixtureError("expected a PostgreSQL URL")
    env = {k: v for k, v in os.environ.items() if not (isolated and k.startswith("PG"))}
    password = u.unquote(parts.password) if parts.password is not None else None
    netloc = parts.netloc
    if password is not None:
        user, host = netloc.rsplit("@", 1)
        netloc = user.split(":", 1)[0] + "@" + host
    query = []
    host = None
    socket = u.unquote(parts.hostname or "")
    socket = socket if socket.startswith("/") else None
    options = []
    aliases = {"ssl-mode": "sslmode", "ssl-root-cert": "sslrootcert", "ssl-ca": "sslrootcert",
               "ssl-cert": "sslcert", "ssl-key": "sslkey"}
    for key, value in u.parse_qsl(parts.query, keep_blank_values=True):
        if key == "password":
            password = value
        elif key in ("host", "hostaddr") and isolated:
            # SQLx keeps an explicitly selected Unix socket even if a TCP host is also set.
            if key == "host" and value.startswith("/"):
                socket = value
            else:
                host = value
        elif key == "options" and isolated:
            options.append(value)
        elif key.startswith("options[") and key.endswith("]") and isolated:
            param = key[8:-1]
            options.append("-c " + _option_word(f"{param}={value}"))
        elif key != "statement-cache-capacity":
            query.append((aliases.get(key, key), value))
    if isolated:
        # The app is launched without libpq environment overrides. In particular,
        # a service file or PGHOSTADDR must not select a different server for psql.
        if any(k == "service" for k, _ in query):
            raise PostgresFixtureError("benchmark URLs must specify a server, not a libpq service")
        if not socket and host is None and not parts.hostname:
            # SQLx selects its default host before URL port overrides.
            socket = next((str(p) for p in map(Path, ("/var/run/postgresql", "/private/tmp", "/tmp"))
                           if (p / ".s.PGSQL.5432").exists()), None)
            host = "localhost"
        if socket or host is not None:
            query.append(("host", socket or host))
        if not parts.username and not any(k == "user" for k, _ in query):
            # PostgreSQL and the scrubbed Codeyard process use the invoking OS account.
            import pwd
            query.append(("user", pwd.getpwuid(os.getuid()).pw_name))
        if options:
            query.append(("options", " ".join(options)))
    if password is not None:
        env["PGPASSWORD"] = password
    if isolated:
        env.update(LC_ALL="C", PGCONNECT_TIMEOUT="10", PG_COLOR="never")
    return parts._replace(netloc=netloc, query=u.urlencode(query, quote_via=u.quote)).geturl(), env


def _option_word(value):
    return re.sub(r"([\s\\])", r"\\\1", value)


def database_url(url, name):
    parts = u.urlsplit(url)
    query = [(k, v) for k, v in u.parse_qsl(parts.query, keep_blank_values=True) if k != "dbname"]
    return parts._replace(path="/" + name, query=u.urlencode(query, quote_via=u.quote)).geturl()


class Postgres:
    def __init__(self, url):
        self.url, self.env = libpq(url, isolated=True)

    def query(self, *statements, timeout=25, script=None):
        args = ["psql", "--dbname=" + self.url, "-XAtq", "-v", "ON_ERROR_STOP=1",
                "-v", "VERBOSITY=verbose"]
        for statement in statements:
            args.extend(["-c", statement])
        if script is not None:
            args.extend(["-f", "-"])
        return command(args, env=self.env, timeout=timeout,
                       input=script.encode() if script is not None else None)


@contextmanager
def disposable_database(url):
    if not url:
        yield None
        return
    pg = Postgres(url)
    # Never expose the random name before the create, or adopt an existing name.
    nonce = secrets.token_hex(16)
    name = "codeyard_bench_" + nonce
    lookup = f"FROM pg_catalog.pg_database WHERE datname = '{name}'"
    limit = "SET statement_timeout = '12s'; SET search_path = pg_catalog"
    status, result = pg.query(limit, f"SELECT count(*) {lookup}")
    if status or result.strip() != "0":
        raise PostgresFixtureError("could not reserve a fresh benchmark database name")
    # CREATE cannot start unless psql got the session lock back. An independent
    # cleanup session waits for that lock before checking an ambiguous outcome.
    lock = f"SELECT pg_advisory_lock({int(nonce[:15], 16)})"
    collision = False
    failure = None
    try:
        status, result = pg.query(limit, lock, f'CREATE DATABASE "{name}"')
        collision = status is not None and status != 0 and re.search(r"ERROR:\s+42P04:", result) is not None
        if status != 0:
            raise PostgresFixtureError("benchmark database already exists" if collision
                                       else "could not confirm creation of benchmark database")
        candidate = database_url(url, name)
        owned_postgres(Postgres(candidate), candidate)
        yield candidate
    except BaseException as error:
        failure = error
        raise
    finally:
        if not collision:
            try:
                status, result = pg.query(
                    limit, lock,
                    script=f"SELECT format('DROP DATABASE IF EXISTS %I WITH (FORCE)', datname) {lookup} "
                           f"AND pg_get_userbyid(datdba) = current_user\n"
                           f"\\gexec\nSELECT count(*) {lookup};\n",
                )
                if status != 0 or result.strip() != "0":
                    raise PostgresFixtureError("could not verify ownership and remove candidate")
            except (PostgresFixtureError, OSError) as cleanup:
                message = f"{cleanup}: retained or unconfirmed database {name}"
                if failure is None:
                    raise PostgresFixtureError(message) from None
                print(message, file=sys.stderr)


def owned_postgres(pg, url):
    """Confirm SQL is connected to this builder's live, explicitly owned cluster."""
    marker = os.environ.get("GITSERV_TEST_POSTGRES_MARKER")
    location = os.environ.get("GITSERV_TEST_POSTGRES_DATA")
    try:
        if not marker or not location:
            raise ValueError
        data = Path(location).resolve(strict=True)
        # Check the registrar's JSON record against socket and disposable DB.
        psql = shutil.which("psql")
        if not psql:
            raise ValueError
        code, _ = command([sys.executable, "-IB", Path(__file__).with_name("owned-postgres.py"),
                           "check", psql], env=dict(os.environ, OWNED_PG_URL=url), timeout=50,
                          combine_stderr=False)
        if code != 0:
            raise ValueError
        with (data / "postmaster.pid").open() as source:
            pid, directory, started, port = source.read(4096).splitlines()[:4]
        if (Path(directory) != data or not re.fullmatch(r"[1-9][0-9]*", pid)
                or int(pid) <= 1 or not re.fullmatch(r"[1-9][0-9]*", started)):
            raise ValueError
        status, control = command(["pg_controldata", str(data)], env=pg.env, timeout=5)
        match = re.search(r"(?m)^Database system identifier:\s+(\d+)$", control)
        if status != 0 or not match:
            raise ValueError
        expected = (str(data), pid, started, port, match[1], "f")
        status, found = pg.query(IDENTITY_SQL, timeout=10)
        identity = tuple(found.strip().split("|"))
        if (status != 0 or identity[:-1] != expected
                or not re.fullmatch(r"[0-9]+(?:[.][0-9]+)?", identity[-1])):
            raise ValueError
        return data, int(pid), identity
    except (OSError, ValueError, IndexError):
        raise PostgresFixtureError("PostgreSQL profiling requires the connected, owned builder cluster") from None


# The lock file records MyStartTime before the server initializes PgStartTime.
# Compare the owned fixture's PID and lock timestamp with the same fields on
# the server. Pin the independent SQL timestamp across subsequent I/O samples.
IDENTITY_SQL = (
    "SELECT current_setting('data_directory'), split_part(contents, chr(10), 1), "
    "split_part(contents, chr(10), 3), current_setting('port'), system_identifier, "
    "pg_is_in_recovery(), extract(epoch FROM pg_postmaster_start_time()) "
    "FROM pg_control_system() CROSS JOIN "
    "pg_catalog.pg_read_file('postmaster.pid', 0, 4096) AS lock_file(contents)"
)


if __name__ == "__main__":
    dsn, env = libpq(os.environ.pop("E2E_PG_URL"))
    env["E2E_LIBPQ_URL"] = dsn
    argv = ([sys.argv[1], *sys.argv[3:]] if sys.argv[2] == "--fixture-env"
            else [sys.argv[1], sys.argv[2] + "=" + dsn, *sys.argv[3:]])
    timeout = os.environ.get("PG_FIXTURE_TIMEOUT")
    try:
        sys.exit(subprocess.call(
            argv,
            env=env, timeout=float(timeout) if timeout is not None else None,
        ))
    except subprocess.TimeoutExpired:
        print("PostgreSQL fixture command timed out", file=sys.stderr)
        sys.exit(124)
