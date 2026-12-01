"""Tests for the demo app and all three labs. Standard library only.

Run from the repository root:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import csv
import http.client
import io
import json
import os
import random
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app" / "demo_app.py"
LAB1 = ROOT / "labs" / "01-health-checks"
LAB2 = ROOT / "labs" / "02-slo-burn-rate"
LAB3 = ROOT / "labs" / "03-blue-green-deploy"
sys.path[:0] = [str(LAB1), str(LAB2), str(LAB3)]

import healthcheck  # noqa: E402
import slo_report  # noqa: E402


def free_ports(n: int) -> int:
    """Return a base port where n consecutive ports are free."""
    for _ in range(50):
        base = random.randint(20000, 40000)
        socks = []
        try:
            for i in range(n):
                s = socket.socket()
                s.bind(("127.0.0.1", base + i))
                socks.append(s)
            return base
        except OSError:
            continue
        finally:
            for s in socks:
                s.close()
    raise RuntimeError("no free ports")


def request(port: int, method: str, path: str, body: str | None = None, timeout: float = 5) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    conn.request(method, path, body=body)
    resp = conn.getresponse()
    data = json.loads(resp.read() or b"{}")
    conn.close()
    return resp.status, data


def wait_until(fn, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if fn():
                return
        except OSError:
            pass
        time.sleep(0.1)
    raise AssertionError("condition not met in time")


class AppProcess:
    def __init__(self, port: int, *args: str) -> None:
        self.port = port
        self.proc = subprocess.Popen([sys.executable, str(APP), "--port", str(port), "--quiet", *args],
                                     stderr=subprocess.DEVNULL)
        wait_until(lambda: request(port, "GET", "/healthz")[0] == 200)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()


class DemoAppTest(unittest.TestCase):
    def setUp(self) -> None:
        self.app = AppProcess(free_ports(1), "--startup-delay", "1", "--drain", "0.5")
        self.port = self.app.port

    def tearDown(self) -> None:
        self.app.stop()

    def test_warm_up_then_ready(self) -> None:
        self.assertEqual(request(self.port, "GET", "/readyz"), (503, {"ready": False, "reason": "warming up"}))
        wait_until(lambda: request(self.port, "GET", "/readyz")[0] == 200, timeout=3)

    def test_dependency_down_fails_readiness_not_liveness(self) -> None:
        wait_until(lambda: request(self.port, "GET", "/readyz")[0] == 200, timeout=3)
        request(self.port, "POST", "/admin/fault?dependency=down")
        self.assertEqual(request(self.port, "GET", "/readyz")[1]["reason"], "dependency down")
        self.assertEqual(request(self.port, "GET", "/healthz")[0], 200)
        request(self.port, "POST", "/admin/reset")
        self.assertEqual(request(self.port, "GET", "/readyz")[0], 200)

    def test_latency_skips_liveness(self) -> None:
        request(self.port, "POST", "/admin/fault?latency_ms=600")
        t = time.monotonic()
        request(self.port, "GET", "/healthz")
        self.assertLess(time.monotonic() - t, 0.4)
        t = time.monotonic()
        request(self.port, "GET", "/readyz")
        self.assertGreaterEqual(time.monotonic() - t, 0.55)

    def test_error_rate_one_always_fails(self) -> None:
        request(self.port, "POST", "/admin/fault?error_rate=1")
        self.assertEqual(request(self.port, "GET", "/")[0], 500)

    def test_rejects_bad_fault_values(self) -> None:
        for q in ("error_rate=2", "latency_ms=-1", "dependency=maybe", "latency_ms=abc"):
            self.assertEqual(request(self.port, "POST", f"/admin/fault?{q}")[0], 400, q)

    def test_sigterm_drains_and_finishes_in_flight_requests(self) -> None:
        request(self.port, "POST", "/admin/fault?latency_ms=1000")
        result = {}
        t = threading.Thread(target=lambda: result.update(r=request(self.port, "GET", "/")))
        t.start()
        time.sleep(0.2)
        self.app.proc.send_signal(signal.SIGTERM)
        time.sleep(0.1)
        self.assertEqual(request(self.port, "GET", "/healthz")[0], 200)   # still serving while draining
        t.join(5)
        self.assertEqual(result["r"][0], 200)
        self.assertEqual(self.app.proc.wait(5), 0)


class HealthCheckStateTest(unittest.TestCase):
    def test_thresholds(self) -> None:
        t = healthcheck.Target("x")
        self.assertIsNone(t.record(True, 2, 3))
        self.assertEqual(t.record(True, 2, 3), "HEALTHY")
        self.assertIsNone(t.record(True, 2, 3))           # no repeat transition
        self.assertIsNone(t.record(False, 2, 3))
        self.assertIsNone(t.record(True, 2, 3))           # a pass resets the failure streak
        self.assertIsNone(t.record(False, 2, 3))
        self.assertIsNone(t.record(False, 2, 3))
        self.assertEqual(t.record(False, 2, 3), "UNHEALTHY")
        self.assertIsNone(t.record(True, 2, 3))
        self.assertEqual(t.record(True, 2, 3), "HEALTHY")


class HealthCheckCliTest(unittest.TestCase):
    def run_check(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(LAB1 / "healthcheck.py"), *args, "--interval", "0.2",
                               "--timeout", "0.5"], capture_output=True, text=True, timeout=30)

    def test_healthy_app_exits_0(self) -> None:
        app = AppProcess(free_ports(1))
        try:
            r = self.run_check(f"http://127.0.0.1:{app.port}/readyz", "--count", "3")
        finally:
            app.stop()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("HEALTHY   <- was INITIAL", r.stdout)

    def test_closed_port_exits_2(self) -> None:
        r = self.run_check(f"http://127.0.0.1:{free_ports(1)}/readyz", "--count", "3")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("UNHEALTHY", r.stdout)

    def test_grace_period_ignores_failures(self) -> None:
        r = self.run_check(f"http://127.0.0.1:{free_ports(1)}/readyz", "--count", "4", "--grace", "5")
        self.assertEqual(r.returncode, 1, r.stdout)       # still INITIAL
        self.assertEqual(r.stdout.count("fail (grace)"), 4)

    def test_timeout_counts_as_failure(self) -> None:
        app = AppProcess(free_ports(1))
        try:
            request(app.port, "POST", "/admin/fault?latency_ms=800")
            r = self.run_check(f"http://127.0.0.1:{app.port}/readyz", "--count", "3")
        finally:
            app.stop()
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("timeout", r.stdout)


class SloReportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.csv = Path(cls.tmp.name) / "traffic.csv"
        subprocess.run([sys.executable, str(LAB2 / "gen_traffic.py"), "--out", str(cls.csv)],
                       check=True, capture_output=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def report(self, path: Path, *args: str) -> tuple[int, str]:
        buf = io.StringIO()
        old = sys.argv
        sys.argv = ["slo_report.py", str(path), *args]
        try:
            with redirect_stdout(buf):
                code = slo_report.main()
        finally:
            sys.argv = old
        return code, buf.getvalue()

    def write(self, rows: list[tuple[str, int, int]]) -> Path:
        p = Path(self.tmp.name) / f"t{random.random()}.csv"
        with open(p, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["minute", "requests", "errors"])
            w.writerows(rows)
        return p

    def test_generator_is_reproducible(self) -> None:
        out = subprocess.run([sys.executable, str(LAB2 / "gen_traffic.py")], capture_output=True, text=True).stdout
        self.assertEqual(out, self.csv.read_text())

    def test_readme_numbers(self) -> None:
        code, out = self.report(self.csv)
        self.assertEqual(code, 1)
        for expected in (
            "Requests 25,094,627   errors 22,286   availability 99.911%",
            "used 88.8%   remaining 11.2%",
            "page      1h/5m > 14.4    2026-11-09 14:08  2026-11-09 14:39",
            "page      6h/30m > 6      2026-11-18 04:52  2026-11-18 09:12",
            "ticket    3d/6h > 1       2026-11-25 06:14  2026-11-27 11:55",
            "fired 441 times",
        ):
            self.assertIn(expected, out)

    def test_tighter_slo_exhausts_budget(self) -> None:
        self.assertEqual(self.report(self.csv, "--slo", "99.95")[0], 2)
        self.assertEqual(self.report(self.csv, "--slo", "99.5")[0], 0)

    def test_window_ratio(self) -> None:
        s = slo_report.Series()
        for i, (req, err) in enumerate([(100, 0), (100, 10), (100, 20), (100, 30)]):
            s.add(f"m{i}", req, err)
        self.assertAlmostEqual(s.ratio(3, 2), 50 / 200)
        self.assertAlmostEqual(s.ratio(1, 10), 10 / 200)   # window longer than history

    def test_clean_service_no_alerts(self) -> None:
        code, out = self.report(self.write([(f"2026-01-01T00:{m:02d}Z", 100, 0) for m in range(60)]))
        self.assertEqual(code, 0)
        self.assertIn("none", out)
        self.assertIn("fired 0 times", out)

    def test_outage_pages(self) -> None:
        rows = [(f"2026-01-01T00:{m:02d}Z", 1000, 500 if 10 <= m < 20 else 0) for m in range(60)]
        code, out = self.report(self.write(rows))
        self.assertEqual(code, 2)
        self.assertIn("page      1h/5m > 14.4    2026-01-01 00:10", out)

    def test_bad_input(self) -> None:
        bad = Path(self.tmp.name) / "bad.csv"
        bad.write_text("minute,requests\n2026-01-01T00:00Z,5\n")
        self.assertEqual(self.report(bad)[0], 3)
        self.assertEqual(self.report(self.write([("m", 5, 6)]))[0], 3)
        self.assertEqual(self.report(Path(self.tmp.name) / "missing.csv")[0], 3)


class DeployTest(unittest.TestCase):
    def run_demo(self, strategy: str, **env: str) -> subprocess.CompletedProcess:
        e = dict(os.environ, BASE_PORT=str(free_ports(3)), DURATION="12", DEPLOY_AT="3", **env)
        return subprocess.run(["bash", str(LAB3 / "run_demo.sh"), strategy], env=e,
                              capture_output=True, text=True, timeout=60)

    def test_blue_green_has_no_errors(self) -> None:
        r = self.run_demo("blue-green")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Errors: 0 of", r.stdout)
        self.assertRegex(r.stdout, r"x 200 v1\n.*x 200 v2\n")       # one clean cut-over

    def test_recreate_has_an_outage(self) -> None:
        r = self.run_demo("recreate")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("x 503", r.stdout)

    def test_usage(self) -> None:
        self.assertEqual(self.run_demo("yolo").returncode, 3)

    def test_pool_switch_refuses_unready_backend(self) -> None:
        base = free_ports(3)
        blue = AppProcess(base + 1)
        green = AppProcess(base + 2, "--startup-delay", "30")
        lb = subprocess.Popen([sys.executable, str(LAB3 / "lb.py"), "--port", str(base),
                               "--backend", f"http://127.0.0.1:{base + 1}"], stderr=subprocess.DEVNULL)
        try:
            wait_until(lambda: request(base, "GET", "/")[0] == 200)
            code, body = request(base, "PUT", "/lb/pool", f"http://127.0.0.1:{base + 2}")
            self.assertEqual(code, 409)
            self.assertEqual(request(base, "GET", "/")[1]["version"], "v1")
            self.assertEqual(request(base, "PUT", "/lb/pool", "not-a-url")[0], 409)
            self.assertEqual(request(base, "PUT", "/lb/pool", "")[0], 409)
        finally:
            lb.kill()
            lb.wait()
            blue.stop()
            green.stop()


if __name__ == "__main__":
    unittest.main()
