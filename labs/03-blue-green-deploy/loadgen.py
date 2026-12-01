#!/usr/bin/env python3
"""Send steady traffic to a URL and report what users saw: a timeline of responses
grouped by status and version, the error count and the longest run of errors.

Exit code: 0 if every request succeeded, 1 if any failed.

  python3 loadgen.py http://127.0.0.1:8080/ --rps 20 --duration 20
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def hit(url: str, timeout: float) -> str:
    """Return a short outcome label such as '200 v1', '503' or 'timeout'."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = resp.read()
            try:
                version = json.loads(body).get("version", "")
            except ValueError:
                version = ""
            return f"{resp.status} {version}".strip()
    except urllib.error.HTTPError as exc:
        return str(exc.code)
    except (TimeoutError, OSError) as exc:
        reason = str(getattr(exc, "reason", exc))
        return "timeout" if "timed out" in reason else "conn error"


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("url")
    p.add_argument("--rps", type=float, default=20, help="requests per second (default 20)")
    p.add_argument("--duration", type=float, default=20, help="seconds (default 20)")
    p.add_argument("--timeout", type=float, default=2, help="per-request timeout (default 2)")
    a = p.parse_args()
    if a.rps <= 0 or a.duration <= 0:
        p.error("--rps and --duration must be > 0")

    results: list[tuple[float, str]] = []
    start = time.monotonic()
    n = 0
    while True:
        due = start + n / a.rps
        if due - start >= a.duration:
            break
        time.sleep(max(0.0, due - time.monotonic()))
        results.append((time.monotonic() - start, hit(a.url, a.timeout)))
        n += 1
    elapsed = time.monotonic() - start

    # Group consecutive identical outcomes into timeline segments
    segments: list[list] = []      # [first_t, last_t, label, count]
    for t, label in results:
        if segments and segments[-1][2] == label:
            segments[-1][1] = t
            segments[-1][3] += 1
        else:
            segments.append([t, t, label, 1])

    print(f"Sent {len(results)} requests in {elapsed:.1f}s ({a.rps:g}/s) to {a.url}")
    for first, last, label, count in segments:
        print(f"  {first:5.1f}s - {last:5.1f}s  {count:4d} x {label}")

    errors = [(t, lbl) for t, lbl in results if not lbl.startswith("2")]
    longest, run_start, prev_ok = 0.0, None, True
    for t, label in results:
        ok = label.startswith("2")
        if not ok and prev_ok:
            run_start = t
        if not ok and run_start is not None:
            longest = max(longest, t - run_start + 1 / a.rps)
        prev_ok = ok
    pct = 100 * len(errors) / len(results) if results else 0.0
    print(f"Errors: {len(errors)} of {len(results)} ({pct:.1f}%), longest error streak {longest:.1f}s")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
