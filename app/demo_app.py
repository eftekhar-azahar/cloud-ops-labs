#!/usr/bin/env python3
"""A small web service that behaves like an app on a PaaS: liveness and readiness
endpoints, a warm-up period, fault injection and graceful shutdown on SIGTERM.

Endpoints
  GET  /          {"version": ..., "port": ...}; slowed or failed by injected faults
  GET  /healthz   liveness: 200 while the process can answer at all (never checks dependencies)
  GET  /readyz    readiness: 200 only when warmed up, the dependency is up and not draining
  POST /admin/fault?latency_ms=N&error_rate=0.2&dependency=down   (omitted values stay as they are)
  POST /admin/reset

Injected latency applies to / and /readyz, not to /healthz, so a slow app fails its
readiness probe and is taken out of rotation without being restarted.

On SIGTERM the app stops reporting ready, keeps serving for --drain seconds so load
balancers notice, lets in-flight requests finish, then exits 0.

Standard library only. Example:
  python3 app/demo_app.py --port 8081 --version v1 --startup-delay 3
"""
from __future__ import annotations

import argparse
import json
import random
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


class State:
    def __init__(self, version: str, startup_delay: float) -> None:
        self.lock = threading.Lock()
        self.version = version
        self.ready_at = time.monotonic() + startup_delay
        self.draining = False
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.latency_ms = 0
            self.error_rate = 0.0
            self.dependency_up = True

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "version": self.version,
                "latency_ms": self.latency_ms,
                "error_rate": self.error_rate,
                "dependency": "up" if self.dependency_up else "down",
                "draining": self.draining,
                "warming_up": time.monotonic() < self.ready_at,
            }

    def not_ready_reason(self) -> str | None:
        with self.lock:
            if self.draining:
                return "draining"
            if time.monotonic() < self.ready_at:
                return "warming up"
            if not self.dependency_up:
                return "dependency down"
        return None


class Handler(BaseHTTPRequestHandler):
    server_version = "demo-app"
    state: State
    port: int
    quiet: bool

    def _send(self, code: int, body: dict) -> None:
        data = (json.dumps(body) + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _delay(self) -> None:
        ms = self.state.latency_ms
        if ms > 0:
            time.sleep(ms / 1000)

    def do_GET(self) -> None:  # noqa: N802 (http.server naming)
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send(200, {"status": "alive"})
        elif path == "/readyz":
            self._delay()
            reason = self.state.not_ready_reason()
            if reason:
                self._send(503, {"ready": False, "reason": reason})
            else:
                self._send(200, {"ready": True})
        elif path == "/":
            self._delay()
            if random.random() < self.state.error_rate:
                self._send(500, {"error": "injected failure", "version": self.state.version})
            else:
                self._send(200, {"version": self.state.version, "port": self.port})
        elif path == "/admin/state":
            self._send(200, self.state.snapshot())
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        if url.path == "/admin/reset":
            self.state.reset()
            self._send(200, self.state.snapshot())
            return
        if url.path != "/admin/fault":
            self._send(404, {"error": "not found"})
            return
        q = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            latency = int(q["latency_ms"]) if "latency_ms" in q else None
            rate = float(q["error_rate"]) if "error_rate" in q else None
            dep = q.get("dependency")
            if latency is not None and latency < 0:
                raise ValueError("latency_ms must be >= 0")
            if rate is not None and not 0 <= rate <= 1:
                raise ValueError("error_rate must be between 0 and 1")
            if dep is not None and dep not in ("up", "down"):
                raise ValueError("dependency must be up or down")
        except (ValueError, KeyError) as exc:
            self._send(400, {"error": str(exc)})
            return
        with self.state.lock:
            if latency is not None:
                self.state.latency_ms = latency
            if rate is not None:
                self.state.error_rate = rate
            if dep is not None:
                self.state.dependency_up = dep == "up"
        self._send(200, self.state.snapshot())

    def log_message(self, fmt: str, *args) -> None:
        if not self.quiet:
            sys.stderr.write(f"{time.strftime('%H:%M:%S')} [{self.state.version}:{self.port}] {fmt % args}\n")


class Server(ThreadingHTTPServer):
    daemon_threads = False      # server_close() waits for in-flight requests
    allow_reuse_address = True


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--port", type=int, default=8081)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--version", default="v1", help="label returned by / (default v1)")
    p.add_argument("--startup-delay", type=float, default=0, help="seconds before /readyz passes (warm-up)")
    p.add_argument("--drain", type=float, default=2, help="seconds to keep serving after SIGTERM (default 2)")
    p.add_argument("--quiet", action="store_true", help="no access log")
    args = p.parse_args()

    state = State(args.version, args.startup_delay)
    handler = type("BoundHandler", (Handler,), {"state": state, "port": args.port, "quiet": args.quiet})
    server = Server((args.host, args.port), handler)

    def on_sigterm(_signum, _frame) -> None:
        with state.lock:
            if state.draining:
                return
            state.draining = True
        sys.stderr.write(f"{time.strftime('%H:%M:%S')} [{args.version}:{args.port}] SIGTERM: draining for {args.drain:g}s\n")
        # shutdown() must run outside the thread that is inside serve_forever()
        threading.Timer(args.drain, server.shutdown).start()

    signal.signal(signal.SIGTERM, on_sigterm)
    signal.signal(signal.SIGINT, on_sigterm)
    sys.stderr.write(f"{time.strftime('%H:%M:%S')} [{args.version}:{args.port}] listening on http://{args.host}:{args.port}\n")
    server.serve_forever()
    server.server_close()
    sys.stderr.write(f"{time.strftime('%H:%M:%S')} [{args.version}:{args.port}] stopped\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
