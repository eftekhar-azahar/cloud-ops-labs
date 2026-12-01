# Cloud Ops Labs

![tests](https://github.com/eftekhar-azahar/cloud-ops-labs/actions/workflows/tests.yml/badge.svg)
![python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)

Hands-on labs for the operational side of running services on a cloud platform: health checks, SLOs and error budgets, and zero-downtime deploys. Each lab reproduces a real failure mode on your laptop, measures it, and shows the fix with numbers.

Everything runs locally with Python 3.10+ (standard library only), Bash and curl. No cloud account, no containers, no costs, and every result below comes from an actual run.

| Lab | The question it answers | Headline result |
|---|---|---|
| [01 Health checks](labs/01-health-checks/) | How does a load balancer decide an instance is broken, and why must liveness and readiness differ? | A dependency outage takes the app out of rotation in ~3 s while liveness stays green, so nothing gets needlessly restarted |
| [02 SLOs and burn-rate alerts](labs/02-slo-burn-rate/) | When should an SLO wake someone up? | Over a month with three incidents: 5 burn-rate alerts, each incident caught (a bad deploy within 3 minutes), versus 441 firings of a naive "error rate above SLO" alert |
| [03 Blue/green deploys](labs/03-blue-green-deploy/) | Where does deploy downtime come from, and how do you remove it? | Recreate deploy: 100 of 400 requests failed (5 s outage). Blue/green: 0 of 400 |

## Quick start

```bash
git clone https://github.com/eftekhar-azahar/cloud-ops-labs.git
cd cloud-ops-labs

# Lab 02 runs in one second
python3 labs/02-slo-burn-rate/gen_traffic.py --out labs/02-slo-burn-rate/traffic.csv
python3 labs/02-slo-burn-rate/slo_report.py labs/02-slo-burn-rate/traffic.csv

# Lab 03 runs for about 25 seconds each
./labs/03-blue-green-deploy/run_demo.sh recreate
./labs/03-blue-green-deploy/run_demo.sh blue-green
```

Each lab's README walks through the scenario, the output, what it means, how the same settings are named on AWS and Kubernetes, and a few experiments to try.

## What's inside

```
app/demo_app.py                 the service under test: /healthz, /readyz, warm-up,
                                fault injection (latency, errors, dependency down),
                                graceful shutdown on SIGTERM
labs/01-health-checks/          healthcheck.py: probes with interval, timeout,
                                healthy/unhealthy thresholds and a grace period
labs/02-slo-burn-rate/          gen_traffic.py: 30 days of reproducible traffic with incidents
                                slo_report.py: error budget, worst days, multi-window burn-rate alerts
labs/03-blue-green-deploy/      lb.py: round-robin load balancer with health checks and atomic pool switch
                                loadgen.py: steady traffic and a timeline of what users saw
                                run_demo.sh: recreate vs blue/green, end to end
tests/test_labs.py              22 tests covering the app and all three labs
```

The check tools use the same exit-code convention as my [bash-ops-scripts](https://github.com/eftekhar-azahar/bash-ops-scripts) (`0` OK, `1` WARN, `2` CRIT), so they can be dropped into cron, a monitoring agent or a CI pipeline. Lab 02 pairs with [sql-operations-toolkit](https://github.com/eftekhar-azahar/sql-operations-toolkit) and [sla-calculation-engine](https://github.com/eftekhar-azahar/sla-calculation-engine), which cover SLA reporting on the ticket side.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

22 tests in about 45 seconds: app readiness, fault injection and graceful drain; health check thresholds, timeouts and grace period; SLO maths, alert timing and the exact figures quoted in the lab 02 README; both deploy strategies end to end and the load balancer refusing an unready backend. CI runs them on Python 3.10 and 3.13, plus ShellCheck.

## Author

**Md. Eftekhar Azahar**, Cloud PaaS Engineer (Cloud Managed Services). [GitHub](https://github.com/eftekhar-azahar) · [LinkedIn](https://www.linkedin.com/in/eftekhar-azahar)
