# Lab 01: Health checks, liveness and readiness

A load balancer or orchestrator only knows an instance is broken because a probe told it so. This lab runs the demo app and probes it the way a cloud load balancer does, then breaks the app in three different ways and shows what the probes see.

**You will see:**

- why liveness and readiness are different endpoints, and why liveness must never check a dependency
- how thresholds, interval and timeout decide how long traffic keeps going to a broken instance
- why a slow-starting app needs a grace period

## Setup

Two terminals, from the repository root:

```bash
# terminal 1: app that takes 4 seconds to warm up
python3 app/demo_app.py --port 8081 --startup-delay 4

# terminal 2: probe readiness and liveness every second
python3 labs/01-health-checks/healthcheck.py \
    http://127.0.0.1:8081/readyz http://127.0.0.1:8081/healthz \
    --interval 1 --timeout 0.5
```

Faults are injected with plain HTTP calls:

```bash
curl -X POST "http://127.0.0.1:8081/admin/fault?dependency=down"   # database "goes away"
curl -X POST "http://127.0.0.1:8081/admin/fault?dependency=up"
curl -X POST "http://127.0.0.1:8081/admin/fault?latency_ms=800"    # app becomes slow
curl -X POST "http://127.0.0.1:8081/admin/reset"
```

## Step 1: Warm-up without a grace period

Restart the app and probe only `/readyz`:

```
Probing 1 target(s) every 1s, timeout 0.5s, HEALTHY after 2 passes, UNHEALTHY after 3 failures
12:50:33  http://127.0.0.1:8081/readyz  503         10 ms  FAIL x1       INITIAL
12:50:34  http://127.0.0.1:8081/readyz  503          2 ms  FAIL x2       INITIAL
12:50:35  http://127.0.0.1:8081/readyz  503          1 ms  FAIL x3       UNHEALTHY   <- was INITIAL
12:50:36  http://127.0.0.1:8081/readyz  503          2 ms  FAIL x4       UNHEALTHY
12:50:37  http://127.0.0.1:8081/readyz  200          2 ms  pass x1       UNHEALTHY
12:50:38  http://127.0.0.1:8081/readyz  200          2 ms  pass x2       HEALTHY   <- was UNHEALTHY
```

The app was never broken, only starting. Behind a load balancer this is harmless (it just waits). Behind an Auto Scaling group or a Kubernetes liveness probe it is not: an instance marked unhealthy during warm-up gets replaced, the replacement also needs warm-up, and the group never becomes healthy. That is what a health check grace period (`--grace`) or a Kubernetes `startupProbe` is for.

## Step 2: Dependency down, then slow responses

With `--grace 5 --quiet` (state changes only), then injecting the faults in turn:

```
Probing 2 target(s) every 1s, timeout 0.5s, HEALTHY after 2 passes, UNHEALTHY after 3 failures, grace 5s
12:50:44  http://127.0.0.1:8081/healthz  200          1 ms  pass x2       HEALTHY   <- was INITIAL
12:50:48  http://127.0.0.1:8081/readyz   200          2 ms  pass x2       HEALTHY   <- was INITIAL
>>> dependency down
12:50:53  http://127.0.0.1:8081/readyz   503          2 ms  FAIL x3       UNHEALTHY   <- was HEALTHY
>>> dependency up
12:50:57  http://127.0.0.1:8081/readyz   200          2 ms  pass x2       HEALTHY   <- was UNHEALTHY
>>> latency 800ms
12:51:03  http://127.0.0.1:8081/readyz   timeout    502 ms  FAIL x3       UNHEALTHY   <- was HEALTHY
Summary: http://127.0.0.1:8081/readyz=UNHEALTHY  http://127.0.0.1:8081/healthz=HEALTHY
```

`/healthz` stayed HEALTHY the whole time, and that is correct:

- **Dependency down:** the instance cannot serve useful traffic, so readiness takes it out of rotation. Restarting it would not bring the database back. If liveness also checked the database, a single database outage would make the orchestrator restart *every* replica at once: a restart storm that fixes nothing and adds cold starts on top of the outage.
- **Slow responses:** a probe that does not answer within the timeout is a failure, even though the app would eventually answer. The instance is pulled from rotation before users hit the slowness, while liveness keeps it running so it can recover.

The checker exits `2` because one target ended UNHEALTHY (`0` all healthy, `1` any still INITIAL).

## How long until a broken instance stops getting traffic?

The first failing probe arrives up to one interval after the fault, and the target flips after `unhealthy-threshold` failures in a row:

```
detection time  ≈  interval × unhealthy_threshold  (+ timeout, if the failure is a timeout)
```

In the run above, 1 s × 3 = about 3 seconds. With a 30-second interval and a threshold of 2, a broken instance can keep receiving traffic for up to a minute. Lower values detect faster but make a target flap on a single slow response; this is the trade-off you tune per service.

## The same knobs on real platforms

| This lab | AWS ALB target group | Kubernetes probe |
|---|---|---|
| `--interval` | `HealthCheckIntervalSeconds` | `periodSeconds` |
| `--timeout` | `HealthCheckTimeoutSeconds` | `timeoutSeconds` |
| `--healthy-threshold` | `HealthyThresholdCount` | `successThreshold` |
| `--unhealthy-threshold` | `UnhealthyThresholdCount` | `failureThreshold` |
| `--grace` | Auto Scaling `HealthCheckGracePeriod` | `startupProbe` / `initialDelaySeconds` |
| `/readyz` | the target group health check path | `readinessProbe` |
| `/healthz` | (EC2/ASG status checks) | `livenessProbe` |

## Try it yourself

1. Probe `/` instead of `/readyz` with `?error_rate=0.3` injected. Compare `--unhealthy-threshold 1` (flaps constantly) with `--unhealthy-threshold 3` (a run of three random failures happens about 3% of the time).
2. Set `--timeout 2 --interval 1` and inject `latency_ms=1500`. The checker warns you: each round now takes longer than the interval, so detection slows down too.
3. Send `kill -TERM` to the app. Readiness fails immediately (`draining`) while the app keeps serving for `--drain` seconds. Lab 03 uses exactly this for zero-downtime deploys.
