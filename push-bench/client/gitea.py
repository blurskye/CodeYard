"""Run a pinned upstream Gitea release with disposable loopback services only."""
from contextlib import contextmanager
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import time
import urllib.parse
import urllib.error

import bench


class User(bench.Account):
    def rest(self, base, method, path, data=None, expected=(200,)):
        if method == "PUT" and "/collaborators/" in path:
            data = {"permission": {"pull": "read", "push": "write"}[data["permission"]]}
        code, text = bench.request(bench.local_opener(), base, "/api/v1" + path, method=method,
                                  headers={"Authorization": "token " + self.token,
                                           "Content-Type": "application/json"},
                                  data=json.dumps(data).encode() if data is not None else None,
                                  expected=expected)
        return code, json.loads(text) if text else None


def config(work, url, http, ssh):
    db = f"DB_TYPE = sqlite3\nPATH = {work}/gitea.db"
    if url:
        u = urllib.parse.urlsplit(url)
        assert u.hostname == "127.0.0.1" and re.fullmatch(r"/codeyard_bench_[0-9a-f]{32}", u.path)
        db = f"""DB_TYPE = postgres
HOST = 127.0.0.1:{u.port}
USER = {u.username}
PASSWD = {u.password}
NAME = {u.path[1:]}
SSL_MODE = disable"""
    ini = work / "app.ini"
    ini.write_text(f"""RUN_USER = {getpass.getuser()}
RUN_MODE = prod
WORK_PATH = {work}
[server]
DOMAIN = 127.0.0.1
HTTP_ADDR = 127.0.0.1
HTTP_PORT = {http}
ROOT_URL = http://127.0.0.1:{http}/
LOCAL_ROOT_URL = http://127.0.0.1:{http}/
APP_DATA_PATH = {work}/data
START_SSH_SERVER = true
SSH_DOMAIN = 127.0.0.1
SSH_LISTEN_HOST = 127.0.0.1
SSH_PORT = {ssh}
SSH_LISTEN_PORT = {ssh}
BUILTIN_SSH_SERVER_USER = git
SSH_CREATE_AUTHORIZED_KEYS_FILE = false
[repository]
ROOT = {work}/repos
DEFAULT_BRANCH = main
[database]
{db}
[security]
INSTALL_LOCK = true
SECRET_KEY = {secrets.token_hex(32)}
INTERNAL_TOKEN = {secrets.token_hex(48)}
[service]
DISABLE_REGISTRATION = true
ENABLE_NOTIFY_MAIL = false
[picture]
DISABLE_GRAVATAR = true
ENABLE_FEDERATED_AVATAR = false
[cron.update_checker]
ENABLED = false
[log]
MODE = console
LEVEL = Warn
""")
    return ini


@contextmanager
def serve(work, url, stage):
    http, ssh = bench.ports()
    base = f"http://127.0.0.1:{http}"
    env = {k: os.environ[k] for k in ("LANG", "PATH", "TZ", "USER") if k in os.environ}
    env.update(HOME=str(work), GITEA_WORK_DIR=str(work), GITEA_CUSTOM=str(work / "custom"))
    cli = [os.environ["GITEA_BIN"], "--work-path", str(work), "--config", str(config(work, url, http, ssh))]

    def run(*args):
        code, body = bench.command(cli + list(args), env=env, timeout=110)
        if code:
            raise bench.BenchError(f"Gitea CLI {args[0]} exited {code}")
        return body

    stage("migrate")
    run("migrate")
    auth = {}
    for index in range(-1, 3):
        stage("create-user")
        name = f"bench{index}" if index >= 0 else "setupbench"
        password = secrets.token_hex(24) + "Aa7!"
        run("admin", "user", "create", "--username", name, "--email", name + "@example.test",
            "--password", password, "--must-change-password=false", *(["--admin"] if index < 0 else []))
        if index >= 0:
            stage("create-token")
            result = run("admin", "user", "generate-access-token", "--username", name,
                         "--token-name", "fixture", "--scopes", "all", "--raw")
            token = result.strip().splitlines()[-1]
            assert re.fullmatch("[0-9a-f]{40}", token)
            auth[name] = password, token

    def account(origin, name, first, key):
        if first:
            return
        password, token = auth[name]
        user = User(name, token, key, local=True)
        user.password = password
        if key:
            status, _ = bench.command(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key])
            assert status == 0
            user.rest(origin, "POST", "/user/keys", {"title": "fixture",
                      "key": key.with_suffix(".pub").read_text().strip()}, (201,))
        return user

    stage("start")
    with (work / "server.log").open("wb") as log:
        proc = subprocess.Popen(cli + ["web"], cwd=work, env=env, stdout=log, stderr=log,
                                start_new_session=True)
        try:
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    _, body = bench.request(bench.local_opener(), base, "/api/v1/version")
                    assert json.loads(body)["version"] == "28.4.0"
                    break
                except (bench.BenchError, OSError):
                    time.sleep(.25)
            else:
                raise bench.BenchError("Gitea not ready")
            yield base, f"ssh://git@127.0.0.1:{ssh}", proc.pid, account, run
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=40)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=10)
