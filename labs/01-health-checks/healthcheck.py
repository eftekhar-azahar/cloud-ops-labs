#!/usr/bin/env python3
"""Probe HTTP endpoints the way a cloud load balancer does.

Each target starts INITIAL. It becomes HEALTHY after --healthy-threshold consecutive
passes and UNHEALTHY after --unhealthy-threshold consecutive failures. A probe fails on
a wrong status code, a connection error, or no answer within --timeout. These are the
same knobs as an AWS ALB target group, an Azure Load Balancer probe or a Kubernetes
readinessProbe (periodSeconds, timeoutSeconds, successThreshold, failureThreshold).

--grace ignores failures for the first N seconds, like an Auto Scaling health check grace
period or a Kubernetes startupProbe, so a slow-starting app is not marked UNHEALTHY
before it has had a chance to warm up.

Exit code when done (--count): 0 all HEALTHY, 1 any still INITIAL, 2 any UNHEALTHY.

  python3 healthcheck.py http://127.0.0.1:8081/readyz --interval 2 --timeout 1
"""
from __future__ import annotations

import argparse
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

INITIAL, HEALTHY, UNHEALTHY = "INITIAL", "HEALTHY", "UNHEALTHY"
EXIT = {HEALTHY: 0, INITIAL: 1, UNHEALTHY: 2}


@dataclass
class Target:
    url: str
    state: str = INITIAL
    passes: int = 0     # consecutive
    fails: int = 0      # consecutive

    def record(self, ok: bool, healthy_threshold: int, unhealthy_threshold: int) -> str | None:
        """Update counters; return the new state if it changed."""
        if ok:
            self.passes, self.fails = self.passes + 1, 0
            if self.state != HEALTHY and self.passes >= healthy_threshold:
                self.state = HEALTHY
                return HEALTHY
        else:
            self.fails, self.passes = self.fails + 1, 0
            if self.state != UNHEALTHY and self.fails >= unhealthy_threshold:
                self.state = UNHEALTHY
                return UNHEALTHY
        return None


def probe(url: str, timeout: float, expect: int) -> tuple[bool, str, float]:
    """Return (passed, detail, elapsed_ms)."""
    start = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            code = resp.status
    except urllib.error.HTTPError as exc:      # 4xx/5xx still answer
        code = exc.code
    except (TimeoutError, OSError) as exc:     # URLError is an OSError
        reason = getattr(exc, "reason", exc)
        detail = "timeout" if "timed out" in str(reason) else f"error: {reason}"
        return False, detail, (time.monotonic() - start) * 1000
    elapsed = (time.monotonic() - start) * 1000
    return code == expect, str(code), elapsed


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("urls", nargs="+", metavar="URL")
    p.add_argument("--interval", type=float, default=2, help="seconds between probe rounds (default 2)")
    p.add_argument("--timeout", type=float, default=1, help="seconds to wait for an answer (default 1)")
    p.add_argument("--healthy-threshold", type=int, default=2, help="consecutive passes to become HEALTHY (default 2)")
    p.add_argument("--unhealthy-threshold", type=int, default=3, help="consecutive failures to become UNHEALTHY (default 3)")
    p.add_argument("--grace", type=float, default=0, help="ignore failures for the first N seconds (default 0)")
    p.add_argument("--expect", type=int, default=200, help="status code that counts as a pass (default 200)")
    p.add_argument("--count", type=int, default=0, help="stop after N rounds (default: run until Ctrl-C)")
    p.add_argument("--quiet", action="store_true", help="print state changes only")
    a = p.parse_args()
    if a.interval <= 0 or a.timeout <= 0 or a.healthy_threshold < 1 or a.unhealthy_threshold < 1 or a.count < 0 or a.grace < 0:
        p.error("interval and timeout must be > 0, thresholds >= 1, count and grace >= 0")
    if a.timeout >= a.interval:
        print("note: timeout >= interval, so a hung target slows every round", file=sys.stderr)

    targets = [Target(u) for u in a.urls]
    width = max(len(u) for u in a.urls)
    print(f"Probing {len(targets)} target(s) every {a.interval:g}s, timeout {a.timeout:g}s, "
          f"HEALTHY after {a.healthy_threshold} passes, UNHEALTHY after {a.unhealthy_threshold} failures"
          + (f", grace {a.grace:g}s" if a.grace else ""), flush=True)
    t0 = time.monotonic()
    rounds = 0
    try:
        while True:
            started = time.monotonic()
            for t in targets:
                ok, detail, ms = probe(t.url, a.timeout, a.expect)
                before = t.state
                in_grace = not ok and time.monotonic() - t0 < a.grace
                if in_grace:
                    changed, verdict = None, "fail (grace)"
                else:
                    changed = t.record(ok, a.healthy_threshold, a.unhealthy_threshold)
                    verdict = f"pass x{t.passes}" if ok else f"FAIL x{t.fails}"
                line = (f"{time.strftime('%H:%M:%S')}  {t.url:<{width}}  {detail:<8} {ms:5.0f} ms  "
                        f"{verdict:<12}  {t.state}")
                if changed:
                    line += f"   <- was {before}"
                if changed or not a.quiet:
                    print(line, flush=True)
            rounds += 1
            if a.count and rounds >= a.count:
                break
            time.sleep(max(0.0, a.interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        print()

    summary = "  ".join(f"{t.url}={t.state}" for t in targets)
    print(f"Summary: {summary}")
    return max(EXIT[t.state] for t in targets)


if __name__ == "__main__":
    sys.exit(main())
