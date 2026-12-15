"""HTTP/1.1 loopback diagnostic. Use browser sessions, never export cookies or bodies."""
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from socket import MSG_PEEK
from time import monotonic_ns
from urllib.parse import urlsplit
import json
import os
import zlib

LIMIT = 4 * 1024 * 1024
MODEL = "application/vnd.codeyard.page+json"


def visit(conn, path, cookie, agent, slot, repo, title, mode, fresh):
    mime = MODEL if mode == "model" else "text/html"
    headers = {"Cookie": cookie, "User-Agent": agent, "Accept": mime,
               "Accept-Encoding": "gzip" if mode == "gzip" else "identity"}
    if mode == "model":
        headers["X-Codeyard-Navigation"] = "navigate"
    previous = conn.sock
    assert (previous is None) == fresh
    start = monotonic_ns()
    conn.request("GET", path, headers=headers)
    sent = monotonic_ns()
    sock = conn.sock
    assert sock is not None and (fresh or sock is previous)
    # Timestamp the first readable byte before http.client parses any headers.
    assert sock.recv(1, MSG_PEEK)
    first = monotonic_ns()
    with conn.getresponse() as response:
        head = monotonic_ns()
        if response.status != 200:
            raise ValueError(f"HTTP {response.status}")
        length = response.length
        raw = response.read(LIMIT + 1)
        end = monotonic_ns()
        assert 0 < len(raw) <= LIMIT and (length is None or length == len(raw))
        assert response.version == 11 and conn.sock is sock and not response.will_close
        assert response.getheader("Content-Type").split(";")[0] == mime
        encoding = response.getheader("Content-Encoding", "identity")
    assert encoding == "identity" or (mode == "gzip" and encoding == "gzip")
    body = raw
    if encoding == "gzip":
        decoder = zlib.decompressobj(31)
        body = decoder.decompress(raw, LIMIT + 1)
        assert decoder.eof and not decoder.unused_data and len(body) <= LIMIT
    text = body.decode()
    assert repo in text
    if mode == "model":
        result = json.loads(text)
        assert result["location"] == path and result["page"]["model"]
        assert result["page"]["lane"] == ("Collaboration" if title else "Repositories")
    else:
        assert "<body" in text and "</html>" in text
    if title is not None:
        assert title in text
    else:
        assert "payload" in text and "src" in text and "docs" in text
    verified = monotonic_ns()
    return [slot, encoding, len(raw), len(body),
            *[t - start for t in (sent, first, head, end, verified)]]


def measure(browser, signed_in, fixture, profile, titles, forge):
    base = urlsplit(fixture.base)
    assert base.scheme == "http" and base.hostname == "127.0.0.1" and base.port
    cookies = []
    agent = signed_in[0].evaluate("navigator.userAgent")
    for page in signed_in:
        jar = page.context.cookies([fixture.base + "/"])
        assert jar and all(c["path"] == "/" and not c["secure"] for c in jar)
        cookies.append("; ".join(c["name"] + "=" + c["value"] for c in jar))
        page.context.close()
    assert len(set(cookies)) == 3 and len(set(titles)) == 8
    order = list(range(8))
    reverse = os.environ["DB_ORDER"] == "reverse"
    if reverse:
        order.reverse()

    def client():
        return HTTPConnection(base.hostname, base.port, timeout=20)

    def sample(conn, n, route, mode, fresh):
        _, url, repo = forge.documents(fixture, 5*n + route)
        path = urlsplit(url).path
        return visit(conn, path, cookies[n % 3], agent, n, repo,
                     titles[n] if route == 4 else None, mode, fresh)

    # First pass: fresh TCP, warmed fixture (login, issue writes and Git setup).
    # Subsequent passes distinguish repeat connections from a reused socket.
    blocks = [("new", "identity"), ("reuse", "identity"), ("reuse", "gzip")]
    if reverse:
        blocks.reverse()
    if not forge.upstream:
        blocks.append(("reuse", "model"))
    for phase, mode in [("first", "identity"), *blocks]:
        with ExitStack() as stack:
            clients = [stack.enter_context(closing(client())) for _ in range(3)]
            for route in (0, 4):
                name = f"{phase}-{mode}-" + forge.documents(fixture, route)[0]
                forge.stage(name)
                if phase == "reuse":
                    for n, conn in enumerate(clients):
                        if conn.sock is None:
                            sample(conn, n, route, mode, True)
                profile.start(name)
                rows = profile.row["pages"] = []
                for _ in range(1 if phase == "first" else 8):
                    for n in order:
                        if phase != "reuse":
                            with closing(client()) as conn:
                                rows.append(sample(conn, n, route, mode, True))
                        else:
                            conn = clients[n % 3]
                            rows.append(sample(conn, n, route, mode, False))
                profile.end()
                forge.checkpoint()
