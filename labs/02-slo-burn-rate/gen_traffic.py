#!/usr/bin/env python3
"""Generate 30 days of per-minute request and error counts for one service, with
three injected incidents of different shapes. Output is CSV: minute,requests,errors.

The data is synthetic and reproducible: the same --seed always gives the same file.

  python3 gen_traffic.py --out traffic.csv
"""
from __future__ import annotations

import argparse
import math
import random
import sys
from datetime import datetime, timedelta, timezone

BASELINE_ERROR_RATE = 0.0002          # 0.02% background errors (well inside a 99.9% SLO)

# (name, start offset from window start, duration, error rate)
INCIDENTS = [
    ("bad deploy: 25% of requests fail", timedelta(days=8, hours=14, minutes=5), timedelta(minutes=30), 0.25),
    ("degraded dependency: 1% errors overnight", timedelta(days=17, hours=1), timedelta(hours=8), 0.01),
    ("slow burn: 0.25% errors after a config change", timedelta(days=23, hours=9), timedelta(days=3), 0.0025),
]


def poisson(rng: random.Random, lam: float) -> int:
    """Poisson sample: exact (Knuth) for small means, normal approximation for large."""
    if lam <= 0:
        return 0
    if lam < 30:
        limit, k, p = math.exp(-lam), 0, 1.0
        while True:
            p *= rng.random()
            if p <= limit:
                return k
            k += 1
    return max(0, round(rng.gauss(lam, math.sqrt(lam))))


def requests_per_minute(ts: datetime) -> float:
    """Daily cycle peaking at 14:00 UTC, about 40% lower at weekends."""
    hour = ts.hour + ts.minute / 60
    daily = 0.55 + 0.45 * math.cos((hour - 14) / 24 * 2 * math.pi)     # 0.10 .. 1.00
    weekend = 0.6 if ts.weekday() >= 5 else 1.0
    return 1200 * daily * weekend


def error_rate(offset: timedelta) -> float:
    for _, start, duration, rate in INCIDENTS:
        if start <= offset < start + duration:
            return rate
    return BASELINE_ERROR_RATE


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--start", default="2026-11-01", help="first day, UTC (default 2026-11-01)")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--out", default="-", help="output file (default stdout)")
    a = p.parse_args()
    if a.days < 1:
        p.error("--days must be >= 1")

    rng = random.Random(a.seed)
    start = datetime.strptime(a.start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    out = sys.stdout if a.out == "-" else open(a.out, "w", encoding="utf-8", newline="")
    try:
        out.write("minute,requests,errors\n")
        for m in range(a.days * 1440):
            offset = timedelta(minutes=m)
            ts = start + offset
            reqs = max(1, poisson(rng, requests_per_minute(ts)))
            errs = min(reqs, poisson(rng, reqs * error_rate(offset)))
            out.write(f"{ts:%Y-%m-%dT%H:%M}Z,{reqs},{errs}\n")
    finally:
        if out is not sys.stdout:
            out.close()

    print("Injected incidents (UTC):", file=sys.stderr)
    for name, s, d, _ in INCIDENTS:
        if s < timedelta(days=a.days):
            print(f"  {start + s:%Y-%m-%d %H:%M}  for {d}  {name}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
