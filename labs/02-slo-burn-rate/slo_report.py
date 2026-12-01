#!/usr/bin/env python3
"""SLO report for an availability SLO: error budget used, worst days, and when
multi-window, multi-burn-rate alerts would have fired, compared with a naive
"error rate above the SLO for 5 minutes" alert.

Input: CSV with columns minute,requests,errors (one row per minute, in order),
as written by gen_traffic.py or exported from a load balancer's metrics.

Burn rate = observed error ratio / allowed error ratio. A burn rate of 1 spends exactly
the whole budget over the SLO period; 14.4 spends 2% of a 30-day budget in one hour.
The alert rules are the ones recommended in Google's SRE Workbook ("Alerting on SLOs"):
each needs a long window (enough budget spent to matter) and a short window (it is still
happening), which keeps alerts both early and quick to resolve.

Exit code: 0 budget remaining above --warn-remaining, 1 at or below it, 2 budget exhausted.

  python3 slo_report.py traffic.csv --slo 99.9
"""
from __future__ import annotations

import argparse
import csv
import sys
from dataclasses import dataclass, field

# (severity, long window min, short window min, burn-rate threshold)
RULES = [
    ("page", 60, 5, 14.4),
    ("page", 360, 30, 6.0),
    ("ticket", 4320, 360, 1.0),
]
NAIVE_WINDOW = 5


def fmt_window(minutes: int) -> str:
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def fmt_duration(minutes: int) -> str:
    d, rem = divmod(minutes, 1440)
    h, m = divmod(rem, 60)
    if d:
        return f"{d}d {h}h {m:02d}m"
    if h:
        return f"{h}h {m:02d}m"
    return f"{m}m"


@dataclass
class Alert:
    label: str
    severity: str
    fired: int
    resolved: int | None = None
    peak: float = 0.0


@dataclass
class Series:
    minutes: list[str] = field(default_factory=list)
    req_sum: list[int] = field(default_factory=lambda: [0])   # prefix sums, len n+1
    err_sum: list[int] = field(default_factory=lambda: [0])

    def add(self, minute: str, requests: int, errors: int) -> None:
        self.minutes.append(minute)
        self.req_sum.append(self.req_sum[-1] + requests)
        self.err_sum.append(self.err_sum[-1] + errors)

    def __len__(self) -> int:
        return len(self.minutes)

    def ratio(self, i: int, window: int) -> float:
        """Error ratio over the `window` minutes ending at index i (inclusive)."""
        lo = max(0, i + 1 - window)
        reqs = self.req_sum[i + 1] - self.req_sum[lo]
        return (self.err_sum[i + 1] - self.err_sum[lo]) / reqs if reqs else 0.0


def load(path: str) -> Series:
    s = Series()
    with (sys.stdin if path == "-" else open(path, newline="", encoding="utf-8")) as fh:
        reader = csv.DictReader(fh)
        missing = {"minute", "requests", "errors"} - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"missing column(s): {', '.join(sorted(missing))}")
        for n, row in enumerate(reader, start=2):
            req, err = int(row["requests"]), int(row["errors"])
            if req < 0 or err < 0 or err > req:
                raise ValueError(f"line {n}: need 0 <= errors <= requests")
            s.add(row["minute"], req, err)
    if not len(s):
        raise ValueError("no data rows")
    return s


def evaluate(s: Series, budget_ratio: float) -> tuple[list[Alert], list[Alert]]:
    """Return (burn-rate alerts, naive alerts) as fire/resolve intervals."""
    alerts: list[Alert] = []
    active: list[Alert | None] = [None] * len(RULES)
    naive: list[Alert] = []
    naive_active: Alert | None = None

    for i in range(len(s)):
        for r, (sev, long_w, short_w, threshold) in enumerate(RULES):
            long_burn = s.ratio(i, long_w) / budget_ratio
            firing = long_burn > threshold and s.ratio(i, short_w) / budget_ratio > threshold
            a = active[r]
            if firing and a is None:
                a = active[r] = Alert(f"{fmt_window(long_w)}/{fmt_window(short_w)} > {threshold:g}", sev, i)
                alerts.append(a)
            elif not firing and a is not None:
                a.resolved, active[r] = i, None
            if a is not None and firing:
                a.peak = max(a.peak, long_burn)

        bad = s.ratio(i, NAIVE_WINDOW) > budget_ratio
        if bad and naive_active is None:
            naive_active = Alert("naive", "page", i)
            naive.append(naive_active)
        elif not bad and naive_active is not None:
            naive_active.resolved, naive_active = i, None

    alerts.sort(key=lambda a: a.fired)
    return alerts, naive


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("csv", help="per-minute CSV (minute,requests,errors), or - for stdin")
    p.add_argument("--slo", type=float, default=99.9, help="availability target in percent (default 99.9)")
    p.add_argument("--warn-remaining", type=float, default=25,
                   help="exit 1 when this percent of budget or less remains (default 25)")
    p.add_argument("--top", type=int, default=5, help="worst days to list (default 5)")
    a = p.parse_args()
    if not 0 < a.slo < 100:
        p.error("--slo must be between 0 and 100")

    try:
        s = load(a.csv)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3

    budget_ratio = 1 - a.slo / 100
    total_req, total_err = s.req_sum[-1], s.err_sum[-1]
    budget_errors = total_req * budget_ratio
    used_pct = 100 * total_err / budget_errors if budget_errors else 0.0
    remaining = 100 - used_pct
    days = len(s) / 1440

    print(f"SLO {a.slo:g}% availability, {s.minutes[0][:10]} .. {s.minutes[-1][:10]} ({days:g} days)")
    print(f"Requests {total_req:,}   errors {total_err:,}   availability {100 * (1 - total_err / total_req):.3f}%")
    print(f"Error budget {budget_errors:,.0f} errors   used {used_pct:.1f}%   remaining {remaining:.1f}%")

    # Worst days by budget spent
    per_day: dict[str, list[int]] = {}
    for i, minute in enumerate(s.minutes):
        d = per_day.setdefault(minute[:10], [0, 0])
        d[0] += s.req_sum[i + 1] - s.req_sum[i]
        d[1] += s.err_sum[i + 1] - s.err_sum[i]
    worst = sorted(per_day.items(), key=lambda kv: kv[1][1], reverse=True)[: a.top]
    print(f"\nWorst {len(worst)} days")
    print(f"{'DAY':<12}{'REQUESTS':>11}{'ERRORS':>9}{'ERROR %':>10}{'BUDGET USED':>13}")
    for day, (req, err) in worst:
        print(f"{day:<12}{req:>11,}{err:>9,}{100 * err / req:>9.3f}%{100 * err / budget_errors:>12.1f}%")

    alerts, naive = evaluate(s, budget_ratio)
    print("\nBurn-rate alerts (long window AND short window above threshold)")
    if not alerts:
        print("  none")
    else:
        print(f"{'SEVERITY':<10}{'RULE':<16}{'FIRED':<18}{'RESOLVED':<18}{'DURATION':>10}{'PEAK BURN':>11}")
        for al in alerts:
            end = al.resolved if al.resolved is not None else len(s)
            resolved = s.minutes[al.resolved].replace("T", " ")[:16] if al.resolved is not None else "still firing"
            print(f"{al.severity:<10}{al.label:<16}{s.minutes[al.fired].replace('T', ' ')[:16]:<18}"
                  f"{resolved:<18}{fmt_duration(end - al.fired):>10}{al.peak:>10.1f}x")

    naive_minutes = sum((x.resolved if x.resolved is not None else len(s)) - x.fired for x in naive)
    print(f"\nNaive alert (5m error rate > {100 * budget_ratio:g}%): fired {len(naive)} times, "
          f"{fmt_duration(naive_minutes)} in alert in total")

    if remaining <= 0:
        print("\nStatus: CRIT - error budget exhausted")
        return 2
    if remaining <= a.warn_remaining:
        print(f"\nStatus: WARN - {remaining:.1f}% of error budget left")
        return 1
    print(f"\nStatus: OK - {remaining:.1f}% of error budget left")
    return 0


if __name__ == "__main__":
    sys.exit(main())
