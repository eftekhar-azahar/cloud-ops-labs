# Lab 02: SLOs, error budgets and burn-rate alerts

"Page when the error rate goes above 0.1%" sounds reasonable and is one of the noisiest alerts you can write. This lab takes a month of traffic for one service with three very different incidents and compares that naive alert with the multi-window, multi-burn-rate alerts from Google's [SRE Workbook](https://sre.google/workbook/alerting-on-slos/).

**You will see:**

- how an availability SLO turns into an error budget you can spend and run out of
- why alerting on *burn rate* catches a 30-minute outage in 3 minutes and a 3-day slow leak within a day
- why the naive alert spent more than four days of the month firing while missing nothing the burn-rate alerts didn't also catch

## Run it

```bash
cd labs/02-slo-burn-rate
python3 gen_traffic.py --out traffic.csv     # 43,200 rows: minute,requests,errors
python3 slo_report.py traffic.csv --slo 99.9
```

`gen_traffic.py` uses a fixed seed, so you get the same numbers as below. The traffic follows a daily cycle (peak 14:00 UTC, quieter weekends) with a 0.02% background error rate, plus three incidents:

```
Injected incidents (UTC):
  2026-11-09 14:05  for 0:30:00  bad deploy: 25% of requests fail
  2026-11-18 01:00  for 8:00:00  degraded dependency: 1% errors overnight
  2026-11-24 09:00  for 3 days, 0:00:00  slow burn: 0.25% errors after a config change
```

The report only sees the CSV, not this list. Any per-minute export with the same three columns works, for example from load balancer access logs or `5xx` metrics.

## Result

```
SLO 99.9% availability, 2026-11-01 .. 2026-11-30 (30 days)
Requests 25,094,627   errors 22,286   availability 99.911%
Error budget 25,095 errors   used 88.8%   remaining 11.2%

Worst 5 days
DAY            REQUESTS   ERRORS   ERROR %  BUDGET USED
2026-11-09      950,930    9,229    0.971%        36.8%
2026-11-25      948,921    2,435    0.257%         9.7%
2026-11-26      949,327    2,377    0.250%         9.5%
2026-11-24      951,959    2,021    0.212%         8.1%
2026-11-18      951,251    1,831    0.192%         7.3%

Burn-rate alerts (long window AND short window above threshold)
SEVERITY  RULE            FIRED             RESOLVED            DURATION  PEAK BURN
page      1h/5m > 14.4    2026-11-09 14:08  2026-11-09 14:39         31m     126.0x
ticket    3d/6h > 1       2026-11-09 14:10  2026-11-09 20:34      6h 24m       4.5x
page      6h/30m > 6      2026-11-09 14:12  2026-11-09 15:04         52m      24.1x
page      6h/30m > 6      2026-11-18 04:52  2026-11-18 09:12      4h 20m      10.3x
ticket    3d/6h > 1       2026-11-25 06:14  2026-11-27 11:55   2d 5h 41m       2.5x

Naive alert (5m error rate > 0.1%): fired 441 times, 4d 4h 55m in alert in total

Status: WARN - 11.2% of error budget left
```

The month still met 99.9% (99.911%), but with 11% of the budget left a team following an error budget policy would slow down risky releases until the window rolls forward. The exit code is `1` (WARN at 25% or less remaining, `2` when exhausted), so the report can gate a release pipeline.

## Reading the alerts

**Burn rate** is how fast the budget is being spent compared with "exactly on budget". At 99.9%, 0.1% errors is a burn rate of 1 and would use the whole 30-day budget in 30 days. A burn rate of 14.4 uses 2% of the budget in one hour.

| Incident | Burn rate | What fired | Time to alert |
|---|---|---|---|
| Bad deploy (25% errors, 30 min) | ~250× | `1h/5m` page | **3 minutes** |
| Degraded dependency (1%, 8 h) | ~10× | `6h/30m` page | 3 h 52 min |
| Slow burn (0.25%, 3 days) | ~2.5× | `3d/6h` ticket | 21 h 14 min |

Each incident was caught by the rule sized for it. The slower ones take longer to detect *on purpose*: at 10× burn, waiting a few hours costs about 5% of the budget, and paging someone at 01:00 for every brief blip would cost far more in alert fatigue. The 0.25% leak never justifies waking anyone up, so it becomes a ticket.

**Why two windows per rule?** The long window decides whether enough budget has been spent to matter. The short window confirms it is *still* happening, so the alert resolves soon after recovery. The `1h/5m` page above cleared at 14:39, four minutes after the bad deploy was rolled back. With the 1-hour window alone it would have stayed open until 15:31, almost an hour of a "firing" page for an incident that was already over.

The ticket on 9 November is expected: a large outage also pushes the slower rules over their thresholds. In Alertmanager or PagerDuty you would let the page suppress (inhibit) the lower-severity alert for the same SLO.

**Why the naive alert is so noisy:** at night this service handles about 120 requests a minute, so a 5-minute window holds roughly 600 requests. One error in that window is already above 0.1%. The background error rate alone tripped it 441 times, and its 4 days of "firing" were mostly noise around the three real incidents.

## The alert rules

| Severity | Long window | Short window | Burn rate | Budget spent before it fires |
|---|---|---|---|---|
| page | 1 hour | 5 minutes | 14.4 | 2% |
| page | 6 hours | 30 minutes | 6 | 5% |
| ticket | 3 days | 6 hours | 1 | 10% |

As a Prometheus rule, the first one looks like this (with recording rules for the error ratios):

```yaml
- alert: ErrorBudgetBurnFast
  expr: |
    job:slo_errors_per_request:ratio_rate1h{job="api"} > (14.4 * 0.001)
    and
    job:slo_errors_per_request:ratio_rate5m{job="api"} > (14.4 * 0.001)
  labels:
    severity: page
```

## Try it yourself

1. Run the report with `--slo 99.95` and then `--slo 99.5`. The same traffic uses 178% of the tighter budget and 18% of the looser one, which is why choosing the target is a business decision, not a technical one. At 99.95% the overnight incident burns at about 20×, just above the 14.4 threshold, and the `1h/5m` page flaps open and closed more than twenty times. In production you would add a `for:` duration or group notifications to absorb that.
2. Change `BASELINE_ERROR_RATE` in `gen_traffic.py` to `0.0008`, so background errors alone use 80% of the budget. The month now fails its SLO (140% used) although no single minute looks dramatic, the ticket rule starts firing for a few minutes at a time in the days after the outage, and the naive alert is in alert for almost 12 days. A high baseline is a reliability problem in its own right: it leaves no room for incidents.
3. Make the second incident 3% instead of 1%. The fast `1h/5m` page now catches it 29 minutes in, instead of the `6h/30m` page after almost four hours.

Note: the first rows of the file have less history than the longest window (3 days); the report uses whatever data is available, as a real system does right after a new SLO is created. That is why a tighter SLO can raise a short ticket on the first night.
