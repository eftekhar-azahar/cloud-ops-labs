# Lab 03: Zero-downtime deploys, recreate vs blue/green

Most "the site was down for a few seconds during the release" incidents come from the deploy strategy, not from the new code. This lab deploys v2 over v1 twice while steady traffic flows through a load balancer, once by stopping and replacing the app (recreate) and once blue/green, and counts what users actually received.

**You will see:**

- exactly where the outage in a recreate deploy comes from (drain, process start, warm-up, health check thresholds)
- how blue/green removes it: start the new version alongside, gate on readiness, switch traffic in one step, then drain the old one
- why graceful shutdown (stop being ready, finish in-flight requests, then exit) matters on both sides of the switch

## Pieces

| File | Role |
|---|---|
| [`lb.py`](lb.py) | Load balancer: round robin over healthy backends, health checks on `/readyz` every second (healthy after 2 passes, unhealthy after 2 failures), `PUT /lb/pool` for an atomic pool switch |
| [`../../app/demo_app.py`](../../app/demo_app.py) | The app. v2 takes 3 seconds to warm up; on SIGTERM it reports not-ready, keeps serving for 2 seconds, then exits |
| [`loadgen.py`](loadgen.py) | 20 requests per second for 20 seconds, then a timeline of what came back |
| [`run_demo.sh`](run_demo.sh) | Starts everything, deploys at second 5, prints the result |

Everything runs on localhost ports 8080–8082 with Python 3 and curl.

## Recreate: stop v1, start v2

```bash
./labs/03-blue-green-deploy/run_demo.sh recreate
```

```
12:57:16 [deploy] stopping v1
12:57:16 [v1:8081] SIGTERM: draining for 2s
12:57:17 [lb] http://127.0.0.1:8081 UNHEALTHY
12:57:18 [v1:8081] stopped
12:57:18 [deploy] starting v2 on :8081 (warm-up 3s)
12:57:18 [v2:8081] listening on http://127.0.0.1:8081
12:57:22 [lb] http://127.0.0.1:8081 HEALTHY

Sent 400 requests in 20.0s (20/s) to http://127.0.0.1:8080/
    0.0s -   6.8s   136 x 200 v1
    6.8s -  11.8s   100 x 503
   11.8s -  20.0s   164 x 200 v2
Errors: 100 of 400 (25.0%), longest error streak 5.0s
```

**One in four requests failed** during a 20-second window, and the outage lasted 5 seconds. It adds up from parts that all look reasonable on their own:

| Phase | Time |
|---|---|
| v1 stops being ready, LB notices after 2 failed checks | ~1 s |
| v1 drains, exits | 2 s (after which there is nothing to route to) |
| v2 process starts and warms up | 3 s |
| LB needs 2 passing checks before sending traffic | ~1–2 s |

Every phase grows in production: a JVM or a large container image can take 30–60 seconds to become ready, and health check intervals are often 10–30 seconds. With `WARMUP=10` the same deploy fails 48% of requests over a 12-second outage.

The drain did its job, though: the LB had already stopped routing to v1 when it exited, so users got clean `503`s instead of connection resets on half-finished requests.

## Blue/green: start v2 next to v1, switch, drain

```bash
./labs/03-blue-green-deploy/run_demo.sh blue-green
```

```
12:57:40 [deploy] starting v2 on :8082 (warm-up 3s), v1 keeps serving
12:57:40 [v2:8082] listening on http://127.0.0.1:8082
12:57:43 [deploy] v2 ready, switching pool to :8082
12:57:43 [lb] pool ['http://127.0.0.1:8081'] -> ['http://127.0.0.1:8082']
12:57:43 [deploy] draining v1
12:57:43 [v1:8081] SIGTERM: draining for 2s
12:57:45 [v1:8081] stopped

Sent 400 requests in 20.0s (20/s) to http://127.0.0.1:8080/
    0.0s -   8.1s   163 x 200 v1
    8.2s -  20.0s   237 x 200 v2
Errors: 0 of 400 (0.0%), longest error streak 0.0s
```

**Zero errors**, and a clean cut-over: every request before 8.1 s was served by v1, every one after 8.2 s by v2, never a mix. The three rules that make it work:

1. **v1 keeps serving until v2 is ready.** The warm-up still happens, but nobody waits for it.
2. **The switch is gated and atomic.** `PUT /lb/pool` health-checks the new backend first and refuses with `409` if it is not ready, so a broken v2 can never receive traffic:

   ```
   $ curl -X PUT --data "http://127.0.0.1:8082" http://127.0.0.1:8080/lb/pool
   {"result": "not healthy: http://127.0.0.1:8082", "pool": [{"url": "http://127.0.0.1:8081", "healthy": true}]}
   ```
3. **v1 is drained, not killed.** Requests that were already in flight to v1 when the pool changed finish normally.

Rollback is the same switch in the other direction, as long as v1 is kept running for a while instead of being stopped straight away.

## The same pattern on real platforms

| This lab | AWS | Azure | Kubernetes |
|---|---|---|---|
| Pool switch | ALB listener rule / target group swap, CodeDeploy blue/green | App Service deployment slot swap | Service selector change (`version: v2`) or Argo Rollouts |
| Readiness gate | Target group health check must pass | Slot warm-up (`applicationInitialization`) | `readinessProbe` |
| Drain | Target group deregistration delay | (handled by the swap) | `terminationGracePeriodSeconds`, `preStop` hook |

## Trade-offs

Blue/green needs room for two full copies of the service for a short time, and it does not by itself solve anything stateful: a database migration has to work with both v1 and v2 (expand first, contract in a later release) or rollback will not be safe. Rolling and canary deploys use less spare capacity but run both versions side by side for longer.

## Try it yourself

1. `WARMUP=10 ./run_demo.sh recreate` and then `WARMUP=10 ./run_demo.sh blue-green`. The recreate outage grows with the warm-up time; blue/green stays at zero.
2. In `run_demo.sh`, change the recreate branch to `kill -KILL` instead of `kill -TERM`. With no drain, v1 vanishes and v2 starts on the same port within a second. One request gets a `502`, then something worse happens: the LB still believes `:8081` is the healthy backend it knew, so it sends about 40 requests to v2 *while v2 is still warming up*, before its health checks notice and turn the rest of the warm-up into `503`s. A load balancer tracks addresses, not processes, so reusing an address can hide a restart from it.

   ```
       0.0s -   4.9s    99 x 200 v1
       5.0s -   5.0s     1 x 502
       5.0s -   6.9s    39 x 200 v2
       7.0s -   9.9s    60 x 503
      10.0s -  20.0s   201 x 200 v2
   ```
3. In `run_demo.sh`, delete the `wait_for ... GREEN_PORT/readyz` line so the pool switch is attempted before v2 is ready. The load balancer refuses (`409`), the script aborts the deploy and stops v2, and users see 400 out of 400 successful responses from v1. The script exits `2` (deploy aborted), so a pipeline marks the release as failed while users never noticed anything.
