#!/usr/bin/env python3
"""Two native PostgreSQL cells behind the real HTTP/SSH router, for the push benchmark."""
import argparse
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
from client_process import diagnostic_tail, run

ROOT = Path(__file__).resolve().parents[2]


def fixture_environment(home):
    home.mkdir(mode=0o700)
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ") if key in os.environ}
    return dict(env, HOME=str(home))


def ports(count):
    with contextlib.ExitStack() as owner:
        sockets = [owner.enter_context(socket.socket()) for _ in range(count)]
        for connection in sockets:
            connection.bind(("127.0.0.1", 0))
        return [connection.getsockname()[1] for connection in sockets]


class Deployment:
    def __init__(self, args, database_urls):
        self.args = args
        self.root = args.run
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.processes = {}
        self.logs = []
        self.keys = {}
        self.settings = {}
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        values = ports(10)
        self.directory_address = f"127.0.0.1:{values[0]}"
        # A second directory listener on the same database serves search, so it can stop alone.
        self.search_address = f"127.0.0.1:{values[9]}"
        self.base = f"http://127.0.0.1:{values[1]}"
        self.ssh = values[2]
        self.native = [(f"http://127.0.0.1:{values[3]}", values[4], values[5]),
                       (f"http://127.0.0.1:{values[6]}", values[7], values[8])]
        self.fixture_env = fixture_environment(self.root / "home")
        tmp = self.root / "tmp"
        tmp.mkdir(mode=0o700)
        self.env = dict(self.fixture_env, TMPDIR=str(tmp), WEBUI_DIST=str(args.webui_dist))
        self.env.update(COOKIE_SECURE="false", PUBLIC_URL=self.base,
                        PUBLIC_HTTP_CLONE_BASE=self.base,
                        PUBLIC_SSH_CLONE_BASE=f"ssh://git@127.0.0.1:{self.ssh}",
                        RUST_LOG="warn", SSH_MODE="builtin", SECRETS_MASTER_KEY=secrets.token_hex(32))
        for name in ("directory", "search", "zero", "one", "router"):
            directory = self.root / name
            directory.mkdir(mode=0o700)
            (directory / ".env").write_text("")
            environment = dict(self.env, GITSERV_STATE_DIR=str(directory / "state"),
                               REPOS_PATH=str(directory / "repos"), HOST_KEY_PATH=str(directory / "host_key"))
            result = self.command(name, "cluster", "keygen", env=environment)
            key = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
            self.keys[name] = key
            environment["NODE_KEY"] = key["NODE_KEY"]
            self.settings[name] = environment
        for name in ("directory", "search"):
            self.settings[name]["DIRECTORY_DATABASE_URL"] = database_urls["directory"]
        for name in ("zero", "one"):
            self.settings[name]["DATABASE_URL"] = database_urls[name]

    def operator(self, name, *arguments, env=None, timeout=60):
        return run([self.args.binary, *arguments], env=self.settings[name] if env is None else env,
                   cwd=self.root / name, timeout=timeout)

    def command(self, name, *arguments, env=None):
        result = self.operator(name, *arguments, env=env)
        secrets = [value for key, value in (self.settings[name] if env is None else env).items()
                   if key.endswith(("DATABASE_URL", "_KEY"))]
        if result.returncode:
            print("Operator failed", name, result.returncode, flush=True)
        assert result.returncode == 0, f"{name} operator failed: {diagnostic_tail(result.stderr, secrets, 3000)}"
        return result

    def diagnose(self, name):
        if name not in self.processes:
            return
        code = self.processes[name].poll()
        text = self.diagnostic(name).lower()
        vocabulary = """error warning panic panicked failed invalid missing required requires already
        unsupported initialization denied key registration public private directory database postgres
        lookup configuration version schema migration checksum sqlx permissions binding locked file
        state runtime address refused cluster node connection timeout conflict network serve secret
        router search cell range generation storage publication prefix server cannot must owner
        identity not found stale mismatch unavailable listen ssh role setup pool filesystem
        unavailable schema webui binary listener task column constraint null unique exists table
        relation duplicate syntax type ambiguous prepared cache limit memory install path worker
        initialize source codeyard command argument builtin unavailable permission space disk
        writable startup read only expired malformed host reject url bind config transport
        tls secure http localhost loopback local remote trusted fatal authentication
        quorum node_key environment too long socket unix automatic shared credentials
        pg_catalog transaction aborted overflow signature verify windows deadlock""".split()
        words = set(vocabulary)
        for line in text.splitlines()[-12:]:
            labels = [k for k in re.findall(r"[a-z_]+", line) if k in words]
            states = re.findall(r"\b(?:22|23|40|42|53|55)[a-z0-9]{3}\b", line)
            if labels or states:
                print("Startup", name, code, *labels[:25], *states[:3], flush=True)

    def start(self, name, *arguments):
        print("Launch", name, flush=True)
        assert name not in self.processes
        log = (self.root / name / "server.log").open("a")
        self.logs.append(log)
        binary = self.args.router_binary if name == "router" and self.args.router_binary else self.args.binary
        self.processes[name] = subprocess.Popen([str(binary), *map(str, arguments)],
                                              env=self.settings[name], cwd=self.root / name,
                                              stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                              start_new_session=True)

    @staticmethod
    def signal_process(process, signum):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signum)

    def reap(self, name, *, signum, graceful, hard):
        process = self.processes[name]
        failures = []
        if signum is not None:
            try:
                self.signal_process(process, signum)
            except OSError as error:
                failures.append(f"{name} signal failed: {error}")
        try:
            result = process.wait(timeout=graceful)
        except subprocess.TimeoutExpired:
            if signum != signal.SIGKILL:
                failures.append(f"{name} exceeded its shutdown deadline")
            try:
                self.signal_process(process, signal.SIGKILL)
            except OSError as error:
                failures.append(f"{name} SIGKILL failed: {error}")
            try:
                result = process.wait(timeout=hard)
            except subprocess.TimeoutExpired:
                return failures + [f"{name} could not be reaped after SIGKILL"]
        print("Shutdown", name, result, flush=True)
        if result:
            self.diagnose(name)
        del self.processes[name]
        expected = -signal.SIGKILL if signum == signal.SIGKILL else 0
        if result != expected:
            failures.append(f"{name} exited {result}, expected {expected}; see {self.root / name / 'server.log'}")
        return failures

    def stop(self, name):
        failures = self.reap(name, signum=signal.SIGTERM, graceful=45, hard=10)
        assert not failures, "; ".join(failures)

    def crash(self, name):
        failures = self.reap(name, signum=signal.SIGKILL, graceful=10, hard=0)
        assert not failures, "; ".join(failures)

    def close(self):
        failures = []
        owned = list(reversed(self.processes))
        try:
            for name in owned:
                try:
                    self.signal_process(self.processes[name], signal.SIGTERM)
                except OSError as error:
                    failures.append(f"{name} signal failed: {error}")
            deadline = time.monotonic() + 20
            for name in owned:
                try:
                    failures.extend(self.reap(name, signum=None, graceful=max(0.01, deadline - time.monotonic()), hard=5))
                except Exception as error:
                    failures.append(f"{name} reap failed: {error}")
        finally:
            for log in self.logs:
                try:
                    log.close()
                except OSError as error:
                    failures.append(f"log close failed: {error}")
        assert not failures, "; ".join(failures)

    def diagnostic(self, name):
        path = self.root / name / "server.log"
        with path.open("rb") as log:
            log.seek(0, 2)
            log.seek(max(0, log.tell() - 4096))
            return log.read(4096).decode("utf-8", errors="replace")

    def wait(self, name, url):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            assert self.processes[name].poll() is None, f"{name} stopped: {self.diagnostic(name)}"
            try:
                with self.http.open(url + "/health", timeout=2) as response:
                    if response.status == 200:
                        return
            except (OSError, urllib.error.HTTPError):
                pass
            threading.Event().wait(0.1)
        raise AssertionError(f"{name} did not become ready: {self.diagnostic(name)}")

    def register(self, index, opened=True):
        name = ("zero", "one")[index]
        web, ssh, rpc = self.native[index]
        host_key = self.root / name / "host_key.pub"
        wire = base64.b64decode(host_key.read_text().split()[1], validate=True)
        pins = self.keys[name]["NODE_PUBLIC_KEY"] + "," + hashlib.sha256(wire).hexdigest()
        arguments = ["cell", "directory", "register", "--prefix", str(index), "--name", name,
                     "--region", "a", "--web-url", web, "--ssh-address", f"127.0.0.1:{ssh}",
                     "--rpc-address", f"127.0.0.1:{rpc}", "--node-key", pins]
        if opened:
            arguments.append("--open")
        self.command("directory", *arguments)

    def prepare(self):
        for name in ("zero", "one"):
            run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", self.root / name / "host_key"],
                check=True, env=self.fixture_env, timeout=20)
        self.seed_existing_zero()
        self.command("directory", "cell", "directory", "initialize")
        for index, name in enumerate(("zero", "one")):
            self.command(name, "cell", "initialize", "--prefix", index)
            self.command(name, "cell", "search-enable")
            self.register(index, opened=index == 0)
        self.command("directory", "cell", "directory", "router-key", "--public-key", self.keys["router"]["NODE_PUBLIC_KEY"])
        self.start("directory", "cell", "directory", "serve", "--address", self.directory_address)
        self.listening("directory", self.directory_address)
        self.start_search()
        for name in ("zero", "one"):
            for kind in ("user", "organization", "repository", "gist-retirement"):
                args = ("cell", "publish", "--directory-address", self.directory_address,
                        "--directory-key", self.keys["directory"]["NODE_PUBLIC_KEY"],
                        "--kind", kind, "--limit", "250")
                first = json.loads(self.command(name, *args).stdout)
                assert first["count"] == (1 if name == "zero" and kind in ("user", "repository") else 0)
                if first["count"]:
                    last = self.command(name, *args, "--after", first["after"])
                    assert json.loads(last.stdout)["count"] == 0
        for index, name in enumerate(("zero", "one")):
            web, ssh, rpc = self.native[index]
            self.settings[name].update(DIRECTORY_ADDRESS=self.directory_address,
                DIRECTORY_PUBLIC_KEY=self.keys["directory"]["NODE_PUBLIC_KEY"],
                SEARCH_ADDRESS=self.search_address, SEARCH_PUBLIC_KEY=self.keys["search"]["NODE_PUBLIC_KEY"],
                CELL_RPC_ADDRESS=f"127.0.0.1:{rpc}", GITSERV_NODE_ROLES="server", IROH_BIND="127.0.0.1:0",
                HTTP_ADDR=web.removeprefix("http://"), SSH_ADDR=f"127.0.0.1:{ssh}", HTTP_TRUSTED_PROXY_IPS="127.0.0.1")
            self.start(name, "serve")
            self.wait(name, web)
        self.settings["router"].update(DIRECTORY_ADDRESS=self.directory_address,
            DIRECTORY_PUBLIC_KEY=self.keys["directory"]["NODE_PUBLIC_KEY"], CELL_REGION="a",
            GITSERV_NODE_ROLES="router", HTTP_ADDR=self.base.removeprefix("http://"), SSH_ADDR=f"127.0.0.1:{self.ssh}")
        self.start("router", "serve")
        self.wait("router", self.base)

    def listening(self, name, address):
        deadline = time.monotonic() + 60
        while True:
            assert self.processes[name].poll() is None, self.diagnostic(name)
            try:
                host, port = address.rsplit(":", 1)
                with socket.create_connection((host, int(port)), timeout=1):
                    return
            except OSError:
                assert time.monotonic() < deadline, self.diagnostic(name)
                threading.Event().wait(0.1)

    def start_search(self):
        self.start("search", "cell", "directory", "serve", "--address", self.search_address)
        self.listening("search", self.search_address)

    def web(self, who, command, *arguments, base=None):
        result = run([sys.executable, "-I", ROOT / "tests/e2e/e2e-web.py", command,
                      "--base", base or self.base, "--jar", self.root / (who + ".json"), "--who", who, *arguments],
                     timeout=80, env=self.fixture_env)
        assert result.returncode == 0, f"{who} native HTTP failed: {result.stderr[-3000:]}"
        return result.stdout.strip()

    def account(self, who, setup=False, expected="303", base=None):
        route = "/setup" if setup else "/register"
        arguments = [route, "--action", route, "--has", "username", "--set", "username=" + who,
                     "--set", "email=" + who + "@example.test", "--set", "password=cell-acceptance-password",
                     "--set", "confirm_password=cell-acceptance-password", "--status", expected]
        if setup:
            arguments += ["--set", "node_mode=public"]
        self.web(who, "form", *arguments, base=base)

    def seed_existing_zero(self):
        original = self.settings["zero"].copy()
        web, ssh, _ = self.native[0]
        self.settings["zero"].update(HTTP_ADDR=web.removeprefix("http://"), SSH_ADDR=f"127.0.0.1:{ssh}",
            PUBLIC_URL=web, PUBLIC_HTTP_CLONE_BASE=web, GITSERV_NODE_ROLES="server", IROH_BIND="127.0.0.1:0")
        try:
            self.start("zero", "serve")
            self.wait("zero", web)
            self.account("alice", setup=True, base=web)
            self.existing = json.loads(self.web("alice", "req", "POST", "/api/repos", "--accept", "json",
                "--status", "201", "--json", json.dumps({"name": "existing", "description": "Before cell enrollment", "is_private": True}),
                "--print", "body", base=web))
            self.existing_sha = self.web("alice", "req", "POST", "/api/repos/alice/existing/contents/README.md",
                "--accept", "json", "--status", "201", "--json", json.dumps({
                    "content": base64.b64encode(b"Before cell enrollment\n").decode(), "message": "Before cell enrollment",
                    "branch": "main", "expected_revision": "unborn"}), "--print", "json:sha", base=web)
            self.existing_token = self.token("alice", base=web)
            self.ssh_key("alice", base=web)
            self.existing_session = json.loads((self.root / "alice.json").read_text())["session_id"]
        finally:
            try:
                if "zero" in self.processes:
                    self.stop("zero")
            finally:
                self.settings["zero"] = original

    def token(self, who, base=None):
        value = self.web(who, "form", "/settings?tab=tokens", "--action", "/settings/tokens", "--has", "name",
                         "--set", "name=cells acceptance", "--set", "scope=write", "--set", "expiry=never", "--status", "200",
                         "--print", r"re:(?s)Copy this token now.*?(cy_pat_(?:[0-9]{1,5}_)?[0-9a-f]{64})", base=base)
        assert re.fullmatch(r"cy_pat_(?:[0-9]{1,5}_)?[0-9a-f]{64}", value)
        return value

    def ssh_key(self, who, base=None):
        key = self.root / (who + "-key")
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key],
            check=True, env=self.fixture_env, timeout=20)
        self.web(who, "form", "/settings?tab=keys", "--action", "/settings/keys", "--has", "public_key",
                 "--set", "name=cells SSH", "--set", "public_key=" + key.with_suffix(".pub").read_text().strip(),
                 "--status", "303", base=base)
