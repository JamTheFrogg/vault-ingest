"""Local HTTP check: are connections to a freshly started local server reset, and is a chunked download slow?

Starts a small server the way the tests do, many times in a row, in several socket and protocol modes, and times
a 1 MB download written in 4096-byte pieces. Run from the project folder with the project's Python:

    python scripts/diag_local_http.py
"""
import socket
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

STARTS = 40
BODY = b"x" * 1_000_000


class Handler(BaseHTTPRequestHandler):
    buffered = False

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = BODY if self.path == "/big" else b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        out = self.wfile
        if self.buffered:
            out = self.connection.makefile("wb", buffering=65536)
        for i in range(0, len(body), 4096):
            out.write(body[i:i + 4096])
        out.flush()

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.do_GET()


def make_server(reuse: bool, nodelay: bool = False, buffered: bool = False, http11: bool = False) -> ThreadingHTTPServer:
    class Server(ThreadingHTTPServer):
        allow_reuse_address = reuse

        def server_bind(self):
            if not reuse and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address[:2]

        def get_request(self):
            conn, addr = super().get_request()
            if nodelay:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return conn, addr

    handler = type("H", (Handler,), {"buffered": buffered, "protocol_version": "HTTP/1.1" if http11 else "HTTP/1.0"})
    server = Server(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    return server


def starts(**kw) -> dict:
    """One GET and one POST against each freshly started server; failures are counted per method."""
    errors: dict[str, int] = {}
    ok = 0
    for _ in range(STARTS):
        server = make_server(**kw)
        url = f"http://127.0.0.1:{server.server_address[1]}"
        for method in ("GET", "POST"):
            try:
                with httpx.Client(trust_env=False, timeout=10) as c:
                    c.request(method, url + "/", content=b"{}" if method == "POST" else None).raise_for_status()
                ok += 1
            except Exception as e:                     # noqa: BLE001 - every kind counts
                key = f"{method} {type(e).__name__}: {str(e)[:60]}"
                errors[key] = errors.get(key, 0) + 1
        server.shutdown()
        server.server_close()
    return {"ok": ok, "errors": errors}


def download(**kw) -> str:
    server = make_server(False, **kw)
    t = time.perf_counter()
    try:
        with httpx.Client(trust_env=False, timeout=15) as c:
            n = len(c.get(f"http://127.0.0.1:{server.server_address[1]}/big").content)
        return f"{time.perf_counter() - t:6.2f} s ({n:,} bytes)"
    except Exception as e:                             # noqa: BLE001
        return f"failed after {time.perf_counter() - t:.2f} s: {type(e).__name__}: {e}"
    finally:
        server.shutdown()
        server.server_close()


def main() -> None:
    print(f"Python {sys.version.split()[0]} on {sys.platform}, httpx {httpx.__version__}")
    modes = (("as http.server (HTTP/1.0, address reuse)", dict(reuse=True)),
             ("exclusive port", dict(reuse=False)),
             ("exclusive port, TCP_NODELAY", dict(reuse=False, nodelay=True)),
             ("exclusive port, TCP_NODELAY, HTTP/1.1 keep-alive", dict(reuse=False, nodelay=True, http11=True)),
             ("exclusive port, HTTP/1.1 keep-alive", dict(reuse=False, http11=True)))
    for label, kw in modes:
        t = time.perf_counter()
        r = starts(**kw)
        failed = sum(r["errors"].values())
        print(f"\n{STARTS} starts, {label}: {r['ok']} ok, {failed} failed ({time.perf_counter() - t:.1f} s)")
        for what, count in sorted(r["errors"].items(), key=lambda kv: -kv[1]):
            print(f"  {count:4d} x {what}")
    print("\n1 MB download in 4096-byte pieces:")
    print("  unbuffered, one send per piece:", download())
    print("  unbuffered, TCP_NODELAY:       ", download(nodelay=True))
    print("  buffered writes:               ", download(buffered=True))
    print("  buffered, HTTP/1.1:            ", download(buffered=True, http11=True))


if __name__ == "__main__":
    main()
