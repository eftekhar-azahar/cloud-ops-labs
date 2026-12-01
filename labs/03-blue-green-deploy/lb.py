#!/usr/bin/env python3
"""A minimal HTTP load balancer: round robin over healthy backends, active health
checks, and an admin API to swap the backend pool atomically (blue/green).

  python3 lb.py --port 8080 --backend http://127.0.0.1:8081

Admin API (on the same port):
  GET /lb/status                     pool and health of every backend, as JSON
  PUT /lb/pool   body: one URL per line
      Every backend not already HEALTHY is health-checked once, right now. If all pass,
      the new pool replaces the old one in a single step and 200 is returned; otherwise
      nothing changes and 409 is returned. Backends removed from the pool get no new
      requests; requests already in flight finish normally.

Responses with no healthy backend are 503; a backend that fails mid-request is 502.
Standard library only.
"""
from __future__ import annotations

import argparse
import http.client
import itertools
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade",
              "proxy-authorization", "proxy-authenticate"}


class Backend:
    def __init__(self, url: str) -> None:
        u = urlparse(url)
        if u.scheme != "http" or not u.hostname or not u.port:
            raise ValueError(f"backend must look like http://host:port, got {url!r}")
        self.url = f"http://{u.hostname}:{u.port}"
        self.host, self.port = u.hostname, u.port
        self.healthy = False
        self.passes = 0
        self.fails = 0


class Pool:
    def __init__(self, check_path: str, timeout: float, healthy_threshold: int, unhealthy_threshold: int) -> None:
        self.lock = threading.Lock()
        self.backends: list[Backend] = []
        self.rr = itertools.count()
        self.check_path = check_path
        self.timeout = timeout
        self.healthy_threshold = healthy_threshold
        self.unhealthy_threshold = unhealthy_threshold

    def check(self, b: Backend) -> bool:
        try:
            conn = http.client.HTTPConnection(b.host, b.port, timeout=self.timeout)
            conn.request("GET", self.check_path)
            ok = conn.getresponse().status == 200
            conn.close()
            return ok
        except OSError:
            return False

    def record(self, b: Backend, ok: bool) -> None:
        with self.lock:
            if ok:
                b.passes, b.fails = b.passes + 1, 0
                if not b.healthy and b.passes >= self.healthy_threshold:
                    b.healthy = True
                    log(f"{b.url} HEALTHY")
            else:
                b.fails, b.passes = b.fails + 1, 0
                if b.healthy and b.fails >= self.unhealthy_threshold:
                    b.healthy = False
                    log(f"{b.url} UNHEALTHY")

    def pick(self) -> Backend | None:
        with self.lock:
            healthy = [b for b in self.backends if b.healthy]
            return healthy[next(self.rr) % len(healthy)] if healthy else None

    def replace(self, urls: list[str]) -> tuple[bool, str]:
        """Atomic swap. New backends must pass one immediate health check."""
        try:
            wanted = [Backend(u) for u in urls]
        except ValueError as exc:
            return False, str(exc)
        if not wanted:
            return False, "empty pool"
        with self.lock:
            current = {b.url: b for b in self.backends}
        new_pool, failed = [], []
        for w in wanted:
            b = current.get(w.url)
            if b is None or not b.healthy:
                b = b or w
                if self.check(b):
                    b.healthy, b.passes, b.fails = True, self.healthy_threshold, 0
                else:
                    failed.append(b.url)
            new_pool.append(b)
        if failed:
            return False, f"not healthy: {', '.join(failed)}"
        with self.lock:
            old = [b.url for b in self.backends]
            self.backends = new_pool
        log(f"pool {old} -> {[b.url for b in new_pool]}")
        return True, "ok"

    def status(self) -> list[dict]:
        with self.lock:
            return [{"url": b.url, "healthy": b.healthy} for b in self.backends]

    def health_loop(self, interval: float) -> None:
        while True:
            with self.lock:
                backends = list(self.backends)
            for b in backends:
                self.record(b, self.check(b))
            time.sleep(interval)


def log(msg: str) -> None:
    sys.stderr.write(f"{time.strftime('%H:%M:%S')} [lb] {msg}\n")
    sys.stderr.flush()


class Handler(BaseHTTPRequestHandler):
    pool: Pool
    backend_timeout: float

    def _reply(self, code: int, body: dict) -> None:
        data = (json.dumps(body) + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _proxy(self) -> None:
        b = self.pool.pick()
        if b is None:
            self._reply(503, {"error": "no healthy backend"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
        headers["X-Forwarded-For"] = self.client_address[0]
        try:
            conn = http.client.HTTPConnection(b.host, b.port, timeout=self.backend_timeout)
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
        except OSError as exc:
            self._reply(502, {"error": f"backend {b.url} failed: {exc.__class__.__name__}"})
            return
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() not in HOP_BY_HOP and k.lower() not in ("content-length", "server", "date"):
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Backend", b.url)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/lb/status":
            self._reply(200, {"pool": self.pool.status()})
        else:
            self._proxy()

    def do_POST(self) -> None:  # noqa: N802
        self._proxy()

    def do_PUT(self) -> None:  # noqa: N802
        if self.path != "/lb/pool":
            self._proxy()
            return
        length = int(self.headers.get("Content-Length") or 0)
        lines = self.rfile.read(length).decode().split()
        ok, msg = self.pool.replace(lines)
        self._reply(200 if ok else 409, {"result": msg, "pool": self.pool.status()})

    def log_message(self, fmt: str, *args) -> None:
        pass


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--backend", action="append", default=[], help="http://host:port (repeatable)")
    p.add_argument("--check-path", default="/readyz")
    p.add_argument("--interval", type=float, default=1, help="health check interval in seconds (default 1)")
    p.add_argument("--timeout", type=float, default=0.5, help="health check timeout in seconds (default 0.5)")
    p.add_argument("--healthy-threshold", type=int, default=2)
    p.add_argument("--unhealthy-threshold", type=int, default=2)
    p.add_argument("--backend-timeout", type=float, default=5, help="seconds to wait for a proxied response")
    a = p.parse_args()

    pool = Pool(a.check_path, a.timeout, a.healthy_threshold, a.unhealthy_threshold)
    try:
        pool.backends = [Backend(u) for u in a.backend]
    except ValueError as exc:
        p.error(str(exc))
    threading.Thread(target=pool.health_loop, args=(a.interval,), daemon=True).start()

    handler = type("BoundHandler", (Handler,), {"pool": pool, "backend_timeout": a.backend_timeout})
    server = ThreadingHTTPServer((a.host, a.port), handler)
    log(f"listening on http://{a.host}:{a.port}, backends {[b.url for b in pool.backends]}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
