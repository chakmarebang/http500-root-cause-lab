# HTTP 500 Root Cause Analysis — Red Team / Blue Team Lab

A local, deliberately fault-injectable web stack for learning how to distinguish edge/proxy health from origin application health, investigate HTTP 5xx errors, and validate defensive fixes.

**Scope:** only the Docker services in this project, bound to `127.0.0.1:8080`. Do not expose this lab to a public IP or point tests at third-party systems. The lab has intentionally weak debug-error behavior enabled by default and simulated fault endpoints. It uses fake credentials and contains no real secrets.

## 1. Architecture

```text
Browser / curl (127.0.0.1:8080)
        |
        v
Nginx reverse proxy (simulated edge; not Cloudflare)
        |
        v
Flask + Gunicorn origin application
        |
        v
PostgreSQL
```

Nginx records an edge request ID, HTTP status, upstream status, and upstream response time. The Flask app logs the same request ID and structured events. This lets you correlate one request across the proxy and backend.

## 2. Requirements and startup

Install Docker Engine and the Docker Compose plugin. From this directory:

```bash
docker compose up --build -d
docker compose ps
```

The first build needs internet access to fetch container images and Python packages. Open:

- Edge health: http://127.0.0.1:8080/nginx-health
- Backend liveness: http://127.0.0.1:8080/health/live
- Backend readiness (includes DB): http://127.0.0.1:8080/health/ready
- Sample database-backed endpoint: http://127.0.0.1:8080/api/items

Or use curl:

```bash
curl -i http://127.0.0.1:8080/nginx-health
curl -i http://127.0.0.1:8080/health/live
curl -i http://127.0.0.1:8080/health/ready
curl -i http://127.0.0.1:8080/api/items
```

## 3. Your investigation toolkit

Keep these commands in separate terminals while you run tests:

```bash
# Proxy access/error logs: edge status and upstream timing

docker compose logs -f proxy

# Application logs: exception types, request IDs, pool timeouts

docker compose logs -f app

# Database logs

docker compose logs -f db

# Current service state

docker compose ps

# Resource usage

docker stats
```

For every failure, record: timestamp, URL, HTTP status, `X-Request-ID`, Nginx `request_id`, `upstream_status`, `upstream_time`, app event, and likely root cause. Do not conclude “attack” from a 500 alone.

## 4. Red Team exercises (authorized lab only)

The objective is to discover which requests expose a failure mode and provide evidence. This is controlled fault validation, not exploitation of an external target.

### Exercise A — Baseline and attack-surface mapping

```bash
curl -i http://127.0.0.1:8080/health/live
curl -i http://127.0.0.1:8080/health/ready
curl -i http://127.0.0.1:8080/api/items
```

Capture response headers. Note `X-Request-ID` and `X-Lab-Edge`. Compare liveness with readiness: liveness says the process is up; readiness checks whether the DB dependency is usable.

### Exercise B — Trigger an application exception (500)

```bash
curl -i http://127.0.0.1:8080/lab/fault/exception
```

Investigate:

```bash
docker compose logs --tail=80 app
docker compose logs --tail=80 proxy
```

Expected: an origin-generated 500. Match the `X-Request-ID` from curl to the JSON app log and the Nginx access log. Explain why a healthy proxy can still forward an origin 500.

### Exercise C — Trigger a database query failure (500)

```bash
curl -i http://127.0.0.1:8080/lab/fault/db
```

The route intentionally queries a non-existent table. Find the PostgreSQL exception in app logs. State whether the failure is in the edge, app runtime, or DB query layer. Then inspect the normal `/api/items` route to establish that the DB is not entirely unavailable.

### Exercise D — Test bounded connection-pool exhaustion

The demo pool is intentionally small (2 connections) and waits at most 0.5 seconds. Run only three concurrent requests, each holding a DB connection for 1.5 seconds:

```bash
seq 1 3 | xargs -n1 -P3 -I{} sh -c 'curl -sS -i "http://127.0.0.1:8080/lab/fault/db-hold?seconds=1.5"'
```

Expected: some requests complete and a request may receive 503 because the DB pool wait limit is reached. Timing/scheduling may affect which request gets the 503. Correlate the `db_pool_timeout` app event with the proxy log. This is intentionally tiny and bounded; do not increase concurrency or loop it against anything outside this lab.

### Exercise E — Proxy timeout (504)

```bash
curl -i --max-time 8 'http://127.0.0.1:8080/lab/fault/slow?seconds=4'
```

Nginx has a 2-second `proxy_read_timeout`; the backend sleeps for at most 5 seconds. Expected: client receives a 504 while the backend may finish later. Check Nginx error/access logs and app logs. Explain why increasing a timeout alone may hide symptoms while retaining a slow dependency or inefficient handler.

### Exercise F — Upstream unavailable (502)

```bash
docker compose stop app
curl -i http://127.0.0.1:8080/health/live
docker compose start app
```

While the app is stopped, Nginx cannot connect to its upstream and normally returns 502. Restore the app immediately. The edge health endpoint may still return 200 because it is served directly by Nginx.

### Exercise G — Explicit service unavailable (503)

```bash
curl -i http://127.0.0.1:8080/lab/fault/503
```

Compare this intentional 503 with the pool-timeout 503. Same status class, different causes and evidence.

### Exercise H — Debug information disclosure

```bash
curl -i http://127.0.0.1:8080/lab/fault/debug-leak
```

The default lab config intentionally exposes a simulated traceback. Identify what a real traceback could reveal (framework, internal paths, query details, implementation hints). This lab uses no actual secret. Record why stack traces belong in protected server-side logs, not public responses.

### Exercise I — Rate-limit behavior

Nginx applies a small limit to the local lab. Send a short, bounded burst:

```bash
for n in $(seq 1 15); do
  curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/health/live
 done
```

Some requests may return 429. This is a learning check, not a stress test. Inspect the Nginx logs and explain why rate limiting should be tuned by route, user identity, and legitimate traffic patterns.

## 5. Blue Team remediation exercises

Make one change at a time, rebuild/restart, then repeat the matching red-team test. Preserve the before/after evidence.

### Fix 1 — Stop exposing debug details

In `docker-compose.yml`, change:

```yaml
EXPOSE_DEBUG_ERRORS: "1"
```

to:

```yaml
EXPOSE_DEBUG_ERRORS: "0"
```

Apply:

```bash
docker compose up --build -d app
curl -i http://127.0.0.1:8080/lab/fault/debug-leak
```

Expected: generic error response without traceback. Full exception detail remains in protected application logs.

### Fix 2 — Disable intentional fault endpoints

Change:

```yaml
LAB_FAULTS_ENABLED: "1"
```

to:

```yaml
LAB_FAULTS_ENABLED: "0"
```

Recreate the app and confirm `/lab/fault/*` routes return 404. In a real deployment, do not ship diagnostic fault-injection endpoints at all; a feature flag is only a lab convenience.

### Fix 3 — Adjust pool capacity and queue budget responsibly

For an experiment, change `DB_POOL_SIZE` from `2` to `4` and `DB_POOL_WAIT_SECONDS` from `0.5` to `1.5`, then rebuild/recreate the app and repeat Exercise D.

Do not blindly maximize the pool. Calculate the total connection budget across all app replicas/workers and keep it below the database's safe connection capacity, leaving room for migrations, monitoring, and administration. Prefer bounded waits, connection reuse, query optimization, and back-pressure over unlimited connection creation.

### Fix 4 — Investigate and repair the actual slow path

For Exercise E, inspect the app event and handler. In a real service, identify slow DB queries, external API latency, lock contention, or CPU-heavy work; add query plans, timeouts, caching, or asynchronous processing as appropriate. Only adjust Nginx timeouts after defining a consistent end-to-end timeout budget. A larger proxy timeout is not itself a performance fix.

### Fix 5 — Restore dependency health

For Exercise F, start the stopped app and verify readiness:

```bash
docker compose start app
curl -i http://127.0.0.1:8080/health/ready
```

For real systems, use orchestrator health checks, restart policies, graceful shutdown, readiness gates, and deployment rollback. Liveness and readiness should remain distinct.

### Fix 6 — Improve observability

Keep the shared request ID across edge and app; do not log passwords, authorization headers, session cookies, API keys, or sensitive request bodies. Add metrics/alerts for 5xx rate, p95/p99 latency, DB pool wait time, active DB connections, CPU, memory, and restarts. Consider OpenTelemetry traces for multi-service requests.

## 6. Root-cause decision guide

| Evidence | Likely layer | What to verify next |
|---|---|---|
| Nginx 500 with `upstream_status=500` | Origin app | App exception and stack trace by request ID |
| App log shows undefined-table error | DB/query/schema | Migration state and deployed schema version |
| `db_pool_timeout` event | App DB pool | Pool size, query duration, leaked connections, traffic |
| Nginx 504 and slow upstream | Proxy/backend path | App latency, DB/API timing, timeout budget |
| Nginx 502 with upstream connect error | Proxy-to-app | App state, DNS/service name, port, network |
| 503 from readiness | Dependency/app availability | DB health and readiness dependency chain |
| Public traceback | Error handling/config | Disable debug output; preserve protected logs |
| 429 from Nginx | Rate limiting | Rule scope, burst, client identity, legitimate traffic |

A status code is a symptom, not a root cause. A security finding also needs evidence: reproducibility, affected component, impact, and a defensible explanation of whether the trigger was accidental, workload-related, or malicious.

## 7. Suggested practice report

Use `docs/REPORT_TEMPLATE.md` for each exercise. Include exact UTC/local time with timezone, request ID, route, status, logs, hypothesis, validation, impact, remediation, and retest result.

## 8. Reset and cleanup

Stop services but retain database state:

```bash
docker compose down
```

Remove containers **and** the lab database volume (destructive reset):

```bash
docker compose down -v
```

Only run the second command when you are happy to erase this lab's sample database.
