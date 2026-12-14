"""Owned loopback HTTP fixtures and a hard deadline for connected sockets."""
import contextlib
import hashlib
import http.client
import http.server
import re
import secrets
import socket
import ssl
import threading

from client_process import run

HOST = "codeyard-e2e.test"


def shutdown(connection, how=socket.SHUT_RDWR):
    with contextlib.suppress(OSError):
        connection.shutdown(how)


@contextlib.contextmanager
def socket_deadline(seconds, abort):
    # A socket timeout alone is reset by each successful read, including header reads.
    expired = threading.Event()

    def expire():
        expired.set()
        abort()

    timer = threading.Timer(max(0, seconds), expire)
    timer.start()
    try:
        yield expired
    finally:
        timer.cancel()
        timer.join()
        if expired.is_set():
            raise TimeoutError("HTTP exchange exceeded its total deadline")


class OwnedHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = False
    request_queue_size = 32
    max_handlers = 32

    def __init__(self, handler, port=0):
        self.connections = {}
        self.connection_lock = threading.Lock()
        self.closing = False
        self.trace = None
        self.strict_origin = False
        self.log_trace_key = secrets.token_bytes(32)
        super().__init__(("127.0.0.1", port), handler)

    def handle_error(self, request, client_address):
        if self.trace is None:
            super().handle_error(request, client_address)
        else:
            self.trace.transport_error("proxy_handler_error")

    def process_request(self, request, address):
        with self.connection_lock:
            if self.closing or len(self.connections) >= self.max_handlers:
                self.shutdown_request(request)
                return
            self.connections[request] = {request}
        try:
            super().process_request(request, address)
        except BaseException:
            with self.connection_lock:
                self.connections.pop(request)
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            with self.connection_lock:
                self.connections.pop(request)

    def abort(self, request):
        with self.connection_lock:
            for connection in self.connections.get(request, ()):
                shutdown(connection)

    def server_close(self):
        with self.connection_lock:
            self.closing = True
            for connections in self.connections.values():
                for connection in connections:
                    shutdown(connection)
        super().server_close()  # joins all non-daemon request handlers


@contextlib.contextmanager
def serving(server):
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    started = False
    try:
        worker.start()
        started = True
        yield server
    finally:
        try:
            if started:
                server.shutdown()
        finally:
            try:
                server.server_close()
            finally:
                if started:
                    worker.join(timeout=10)
                    assert not worker.is_alive(), "test listener did not stop"


class Tunnel(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def trace_origin(self, detail):
        if self.server.strict_origin:
            print(f"forge_proxy client_port={self.client_address[1]} {detail}", flush=True)

    def send_error(self, code, message=None, explain=None):
        if self.close_reason == "http_complete":
            self.close_reason = "http_request_refused"
        self.trace_origin(f"event=http_error status={code}")
        super().send_error(code, message, explain)

    def handle(self):
        self.close_reason = "http_complete"
        self.connection.settimeout(10)
        try:
            with socket_deadline(120, lambda: self.server.abort(self.request)) as self.expired:
                super().handle()
        except OSError:
            if self.close_reason == "http_complete":
                self.close_reason = "socket_or_deadline"
        finally:
            self.trace_origin(f"event=close reason={self.close_reason}")

    def do_CONNECT(self):
        if self.path != HOST + ":443":
            self.close_reason = "connect_origin_denied"
            self.trace_origin("event=connect target=denied outcome=refused")
            if self.server.trace is not None:
                self.server.trace.transport_error("connect_refused")
            self.send_error(403)
            return
        self.trace_origin(f"event=connect target={HOST}:443 outcome=accepted")
        self.send_response(200, "Connection established")
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True
        connections = self.server.connections[self.request]
        with contextlib.ExitStack() as owner:
            with self.server.connection_lock:
                if self.server.closing or self.expired.is_set():
                    return
                client = owner.enter_context(self.server.tls.wrap_socket(
                    self.connection, server_side=True, do_handshake_on_connect=False))
                connections.add(client)
            try:
                try:
                    client.do_handshake()
                    self.trace_origin(f"event=tls outcome=established version={client.version()}")
                except OSError:
                    self.close_reason = "tls_handshake_failed"
                    self.trace_origin("event=tls outcome=refused")
                    if self.server.trace is not None:
                        self.server.trace.transport_error("tls_error")
                    raise
                client.settimeout(60)
                if self.server.forwarded_https:
                    ForwardedRequest(client, self.client_address, self.server, self)
                    return
                upstream = owner.enter_context(socket.create_connection(self.server.upstream, timeout=5))
                upstream.settimeout(60)
                with self.server.connection_lock:
                    if self.server.closing or self.expired.is_set():
                        return
                    connections.add(upstream)

                def upload():
                    try:
                        while data := client.recv(65536):
                            upstream.sendall(data)
                    except OSError:
                        pass
                    finally:
                        shutdown(upstream, socket.SHUT_WR)

                worker = threading.Thread(target=upload)
                worker.start()
                try:
                    while data := upstream.recv(65536):
                        client.sendall(data)
                finally:
                    shutdown(client)
                    shutdown(upstream)
                    worker.join()
            finally:
                with self.server.connection_lock:
                    connections.discard(client)
                    if "upstream" in locals():
                        connections.discard(upstream)


class ForwardedRequest(http.server.BaseHTTPRequestHandler):
    """One small request from a client whose TLS the owned proxy just terminated."""
    protocol_version = "HTTP/1.1"
    body_limit = 16384
    log_upload_limit = 4 * 1024 * 1024
    report_limit = 16 * 1024 * 1024
    completion = "/api/runner/stock/v2/run-service/completejob"
    timeline = "/twirp/github.actions.results.api.v1.WorkflowStepUpdateService/WorkflowStepsUpdate"

    def __init__(self, request, address, server, tunnel):
        self.tunnel = tunnel
        super().__init__(request, address, server)

    def log_message(self, *_):
        pass

    def handle_one_request(self):
        self.trace_ticket = None
        self.trace_status = None
        self.trace_phase = "request"
        self.trace_payload = None
        try:
            super().handle_one_request()
        finally:
            if self.server.trace is not None:
                self.server.trace.finish(self.trace_ticket, self.trace_status, self.trace_phase,
                                         self.trace_payload)

    def parse_request(self):
        accepted = super().parse_request()
        if accepted and self.server.trace is not None:
            self.trace_ticket = self.server.trace.begin(self.command, self.path)
        return accepted

    def send_response_only(self, code, message=None):
        self.trace_status = code
        self.tunnel.trace_origin(f"event=https_response status={code}")
        super().send_response_only(code, message)

    def chunked_body(self, body_limit):
        body = bytearray()
        framing_left = 128 * 1024
        while framing_left > 0:
            line = self.rfile.readline(1025)
            if not line.endswith(b"\r\n"):
                raise ValueError("invalid chunk header")
            framing_left -= len(line) + 2
            size = line[:-2].split(b";", 1)[0]
            if not 1 <= len(size) <= 16 or any(c not in b"0123456789abcdefABCDEF" for c in size):
                raise ValueError("invalid chunk size")
            count = int(size, 16)
            if count > body_limit - len(body):
                raise OverflowError("chunked body limit exceeded")
            if not count:
                # Consume bounded trailers without forwarding them to the forge.
                while framing_left > 0:
                    trailer = self.rfile.readline(1025)
                    framing_left -= len(trailer)
                    if trailer == b"\r\n":
                        return body
                    if not trailer.endswith(b"\r\n") or b":" not in trailer:
                        raise ValueError("invalid chunk trailer")
                break
            chunk = self.rfile.read(count)
            if len(chunk) != count or self.rfile.read(2) != b"\r\n":
                raise ValueError("truncated chunk")
            body.extend(chunk)
        raise ValueError("chunk framing budget exceeded")

    def trace_log_put(self, status, size):
        # The SDK can prepend comp to the signed query. Never print the URL
        # or capability; correlate only within this proxy's lifetime.
        path, _, query = self.path.partition("?")
        target = path.rsplit("/", 1)[-1]
        if target not in ("job", "step"):
            return
        fields = {}
        for pair in query.split("&"):
            name, _, value = pair.partition("=")
            if name in fields:
                return
            fields[name] = value
        signature = fields.pop("sig", "")
        block = fields.pop("blk", "")
        if not re.fullmatch("[0-9a-f]{64}", signature) or not re.fullmatch("0|[1-9][0-9]{0,4}", block):
            return
        if not fields and not size and self.headers.get_all("x-ms-blob-type") == ["AppendBlob"]:
            event = f"log_create status={status}"
        elif fields in ({"comp": "appendblock"}, {"comp": "appendblock", "seal": "true"}):
            sealed = int(fields.get("seal") == "true")
            event = f"log_append status={status} sealed={sealed}"
        elif fields == {"comp": "seal"}:
            event = f"log_sdk_seal status={status}"
        else:
            return
        stream = hashlib.blake2s(
            f"{path}?sig={signature}".encode(), key=self.server.log_trace_key, digest_size=16,
        ).hexdigest()
        self.tunnel.trace_origin(
            f"event={event} bytes={size} target={target} stream={stream} blk={block}"
        )

    def forward(self):
        self.close_connection = True
        if self.server.strict_origin and self.headers.get_all("Host") not in ([HOST], [HOST + ":443"]):
            self.tunnel.close_reason = "https_host_denied"
            self.tunnel.trace_origin("event=https outcome=host_denied")
            self.send_error(421)
            return
        lengths = self.headers.get_all("Content-Length", [])
        codings = self.headers.get_all("Transfer-Encoding", [])
        chunked = bool(codings)
        if (chunked and (lengths or [value.lower().strip() for value in codings] != ["chunked"]
                         or self.request_version != "HTTP/1.1")
                or len(lengths) > 1
                or (lengths and (not lengths[0].isascii() or not lengths[0].isdigit()
                                 or len(lengths[0]) > 10))):
            self.send_error(400)
            return
        size = int(lengths[0]) if lengths else 0
        if (len(self.path) > 2048 or not self.path.startswith("/")
                or self.path.startswith("//")):
            self.send_error(400)
            return
        # Only the two job reports can contain a full step inventory.
        body_limit = self.body_limit
        if self.command == "PUT":
            body_limit = self.log_upload_limit
        elif self.command == "POST" and self.path in (self.timeline, self.completion):
            body_limit = self.report_limit
        self.trace_phase = "read_body"
        try:
            if size > body_limit:
                raise OverflowError("request body limit exceeded")
            data = self.chunked_body(body_limit) if chunked else self.rfile.read(size)
        except OverflowError:
            self.tunnel.close_reason = "request_body_limit"
            self.send_error(413, "Fixture proxy request body limit exceeded")
            self.wfile.flush()
            # Closing with unread upload data can reset the connection and
            # discard the response in the channel relay. Send FIN before
            # discarding a bounded amount of the already-started upload.
            shutdown(self.request, socket.SHUT_WR)
            discarded = 0
            with contextlib.suppress(OSError), socket_deadline(
                2, lambda: shutdown(self.request, socket.SHUT_RD),
            ):
                while discarded < 64 * 1024:
                    data = self.request.recv(min(8192, 64 * 1024 - discarded))
                    if not data:
                        break
                    discarded += len(data)
            self.tunnel.trace_origin(f"event=body_limit_close discarded_bytes={discarded}")
            return
        except ValueError:
            self.send_error(400)
            return
        if not chunked and len(data) != size:
            self.send_error(400)
            return
        # Own both the TLS assertion and the upstream connection lifetime.
        upstream = http.client.HTTPConnection(*self.server.upstream, timeout=5)
        connected = None
        try:
            self.trace_phase = "upstream"
            upstream.connect()
            connected = upstream.sock
            is_completion = (
                self.command == "POST"
                and self.path == self.completion
            )
            connected.settimeout(100 if is_completion or self.command == "PUT" else 60)
            with self.server.connection_lock:
                if self.server.closing or self.tunnel.expired.is_set():
                    return
                self.server.connections[self.tunnel.request].add(connected)
            upstream.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
            for name, value in self.headers.items():
                if name.lower() not in ("connection", "expect", "x-forwarded-proto",
                                        "x-forwarded-host", "x-forwarded-for", "proxy-authorization",
                                        "transfer-encoding", "trailer"):
                    upstream.putheader(name, value)
            upstream.putheader("Connection", "close")
            upstream.putheader("X-Forwarded-Proto", "https")
            if chunked:
                upstream.putheader("Transfer-Encoding", "chunked")
                upstream.endheaders(data, encode_chunked=True)
            else:
                upstream.endheaders(data)
            response = upstream.getresponse()
            if self.command == "PUT" and self.server.strict_origin:
                self.trace_log_put(
                    response.status, len(data),
                )
            payload = response.read(self.server.max_response + 1)
            if len(payload) > self.server.max_response:
                self.send_error(502)
                return
            self.trace_payload = payload
            try:
                self.trace_phase = "send_response"
                self.send_response_only(response.status)
                for name, value in response.getheaders():
                    if name.lower() not in ("connection", "transfer-encoding", "content-length"):
                        self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                self.trace_phase = "client_write_error"
                raise
        finally:
            with self.server.connection_lock:
                self.server.connections[self.tunnel.request].discard(connected)
            upstream.close()

    do_GET = do_POST = do_DELETE = forward

    def do_PUT(self):
        if not self.path.startswith("/api/runner/stock/v2/logs/"):
            self.send_error(405)
            return
        self.forward()


@contextlib.contextmanager
def tls_proxy(directory, origin, *, forwarded_https=False, trace=None, strict_origin=False,
              max_response=65536):
    from urllib.parse import urlsplit

    target = urlsplit(origin)
    if target.scheme != "http" or target.hostname != "127.0.0.1" or target.username:
        raise ValueError("TLS fixture upstream must be the owned loopback HTTP origin")
    cert, key = directory / "certificate.pem", directory / "key.pem"
    run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=" + HOST, "-addext", "subjectAltName=DNS:" + HOST,
         "-addext", "basicConstraints=critical,CA:TRUE", "-keyout", key, "-out", cert],
        check=True, timeout=30)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    if strict_origin:
        def require_origin(_socket, name, _context):
            if name != HOST:
                return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME

        tls.set_servername_callback(require_origin)
    server = OwnedHTTPServer(Tunnel)
    server.tls = tls
    server.strict_origin = strict_origin
    server.forwarded_https = forwarded_https
    server.trace = trace
    # A forwarded response is read whole, within this bound.
    server.max_response = max_response
    server.upstream = ("127.0.0.1", target.port or 80)
    with serving(server):
        yield f"http://127.0.0.1:{server.server_port}", cert
