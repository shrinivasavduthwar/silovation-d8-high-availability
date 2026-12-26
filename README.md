# D8: High Availability Web Application Architecture

A small Flask API running as **three identical instances behind HAProxy**, with shared state in Redis.
When one instance stops, crashes or reports itself unhealthy, HAProxy stops sending it traffic and the
other two keep answering. When it recovers, it is put back automatically.

Everything runs on one computer with Docker Compose. It is a **demonstration of failover, not a
production setup**: see [Limitations](#limitations).

## Architecture

```mermaid
flowchart TB
    client([Client]) -->|localhost:8088| lb

    subgraph host["Single Docker host: SINGLE POINT OF FAILURE"]
        lb["HAProxy: SINGLE POINT OF FAILURE<br/>round robin, health checks, retries<br/>stats page on localhost:8404"]
        subgraph pool["App instances: any one can fail"]
            app1["app1<br/>Flask + gunicorn"]
            app2["app2<br/>Flask + gunicorn"]
            app3["app3<br/>Flask + gunicorn"]
        end
        redis["Redis: SINGLE POINT OF FAILURE<br/>shared visit counter"]
        volume[("redis-data volume")]

        lb -->|"GET /health every 2s"| app1 & app2 & app3
        app1 & app2 & app3 -->|/visits only| redis
        redis --- volume
    end

    classDef spof fill:#fde2e2,stroke:#c0392b,stroke-width:2px,color:#000
    classDef safe fill:#e3f6e8,stroke:#27ae60,stroke-width:2px,color:#000
    class lb,redis,volume spof
    class app1,app2,app3 safe
    style host fill:#fff7f7,stroke:#c0392b,stroke-dasharray:5 5,color:#000
    style pool fill:#ffffff,stroke:#27ae60,color:#000
```

Green parts are redundant. Red parts are still single points of failure.

| What fails | What the user sees | Handled automatically? |
|---|---|---|
| One app instance | Nothing; a few requests may take 1 to 2s longer while HAProxy retries | Yes, tested |
| Two app instances | The last one serves everything, with less capacity | Yes, checked by hand |
| Redis | `/` works, `/visits` returns 503 | Partly, tested |
| HAProxy | Everything is unreachable until Docker restarts it | No |
| Host machine | Everything is unreachable | No |

## Prerequisites

- Docker with Compose v2.24 or newer (built with Docker 29 and Compose 5)
- Python 3.11 or newer, for the test scripts (they need no extra packages)
- Free ports 8088 and 8404 (they can be changed in `.env`)

## Setup and run

```sh
git clone <repository-url>
cd silovation-d8-high-availability
cp .env.example .env          # then edit .env and change REDIS_PASSWORD
docker compose up -d --build --wait
```

`cp` works in PowerShell, macOS and Linux. In the old Windows `cmd`, use `copy`.

Open <http://localhost:8088/> and refresh: the instance name changes.
The HAProxy stats page is at <http://localhost:8404/>.

| Endpoint | Purpose |
|---|---|
| `GET /` | Shows which instance answered |
| `GET /health` | 200 when healthy, 503 when not; used by HAProxy and Docker |
| `GET /version` | App version from the shared settings |
| `GET /visits` | Reads the counter |
| `POST /visits` | Adds one visit (`curl -X POST http://localhost:8088/visits`; use `curl.exe` in PowerShell) |

## Configuration

| Where | What it holds |
|---|---|
| `.env` (copied from `.env.example`, never committed) | Settings shared by all instances: version, Redis host, port and password, published ports |
| `environment:` of each app in `compose.yaml` | Only `INSTANCE_ID`, the one value that differs |
| `haproxy/haproxy.cfg` | Load balancing, health checks, retries, timeouts |

## Tests

Unit tests and linting (Docker is not needed):

```sh
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
ruff check .
pytest -v
```

High availability tests (the stack must be running; each takes about 30 seconds):

```sh
python scripts/failover_test.py stop        # instance is stopped, then started again
python scripts/failover_test.py unhealthy   # instance runs, but its health check fails
python scripts/failover_test.py kill        # instance is killed without warning
python scripts/state_test.py                # shared counter, and what happens without Redis
```

Run them one at a time: they all break parts of the same stack.

The failover test sends requests from 4 parallel clients the whole time and does this:

1. Checks that all three instances receive traffic.
2. Breaks `app2` and times how long HAProxy takes to remove it.
3. Checks that `app2` gets no traffic while the others carry on.
4. Repairs `app2` and times how long HAProxy takes to return it.
5. Checks that `app2` serves traffic again and the visit counter has no gap.

It fails if any check fails or if fewer than 99% of requests succeed. Failed requests are always listed.

To try it by hand, open the stats page and run:

```sh
docker compose stop app2
docker compose start app2
docker compose exec app2 touch /tmp/unhealthy
docker compose exec app2 rm /tmp/unhealthy
```

GitHub Actions runs the linting, unit tests and all four tests above on every push
([ci.yml](.github/workflows/ci.yml)).

## Findings

Measured on Windows 11 with Docker Desktop, from a fresh clone with an empty volume. The full results are
in [evidence/](evidence/), and HAProxy's own log for each test is saved beside them.

| Test on app2 | Removed after | Returned after | Requests | app1 / app2 / app3 | Failed | Slowest request |
|---|---|---|---|---|---|---|
| Stopped (`stop`) | 4.0s | 3.5s | 1232 | 507 / 217 / 508 | **0** | 1.95s |
| Killed (`kill`) | 5.7s | 3.5s | 1196 | 491 / 214 / 491 | **0** | 1.03s |
| Running but unhealthy | 1.4s | 1.5s | 1163 | 458 / 248 / 457 | **0** | 0.04s |

| Phase of the `stop` test | app1 | app2 | app3 |
|---|---|---|---|
| Before the failure | 105 | 104 | 104 |
| Failing, not yet removed | 36 | 9 | 34 |
| Removed by HAProxy | 153 | 0 | 156 |
| Repaired, not yet returned | 109 | 0 | 109 |
| After recovery | 104 | 104 | 105 |

- **Service continued in every test.** No request failed, and `app2` got no traffic after it was removed.
- **Retries cover the time before removal.** Until HAProxy marks an instance DOWN it may still choose it.
  The connection fails and HAProxy tries another instance, so the user waits 1 to 2 seconds instead of
  getting an error.
- **A stopped instance usually takes longer to detect than an unhealthy one.** The unhealthy app answers
  503 at once. A stopped container does not answer at all, so each check has to time out.
- **Times differ between runs**, because a failure can happen at any point between two checks. Over three
  runs, a stopped instance was removed after 4.0 to 6.5 seconds.

Two problems were found by testing and fixed. The original results are kept in
[evidence/before-tuning/](evidence/before-tuning/):

1. **Slow removal.** A stopped instance took 8.8s to be removed. Adding `fastinter 500ms`, which checks
   faster after the first failure, brought it down to the times above.
2. **A Redis outage made `/visits` hang for about 15 seconds.** Looking up the missing name `redis` took
   about 4s, and HAProxy repeated the failing request on every instance. The lookup is now limited to 1s
   and HAProxy no longer retries a 503 from the app. The answer now takes 1 to 2 seconds.

With Redis stopped ([state-test.json](evidence/state-test.json)), `/` kept working, `/visits` returned 503,
no instance was removed, and the counter value was still there when Redis came back.

Checked by hand, not by the automated tests: with two instances stopped the third served every request
(the slowest took 2s), Docker restarted an instance whose main process exited, and the counter survived
`docker compose down` followed by `up`.

## Demo

![The site and the stats page while app2 is stopped and started again](evidence/demo/failover-demo.gif)

*The site and the stats page while `app2` is stopped and started again. Sped up to 1.5x, with the blank first
2 seconds of the recording cut.*

**[Full video at normal speed](evidence/demo/failover-demo.webm)** (58 seconds, no sound). GitHub does not play
it in the browser, so it must be downloaded first.

**1. Two refreshes, two instances.** HAProxy shares the requests between the instances.

![The site answered by app3](evidence/screenshots/1-site-first-instance.png)
![The site answered by app2](evidence/screenshots/2-site-second-instance.png)

**2. All three instances are healthy (green).**

![Stats page with app1, app2 and app3 green](evidence/screenshots/3-stats-all-up.png)

**3. After `docker compose stop app2`, HAProxy marks it DOWN (red).** The health check timed out (`L4TOUT`).

![Stats page with app2 red](evidence/screenshots/4-stats-app2-down.png)

**4. The site still answers while `app2` is down.**

![The site answered by app3 while app2 is down](evidence/screenshots/5-site-while-app2-down.png)

**5. After `docker compose start app2`, it is back in service (green).** The `Dwntme` column shows it was
down for 21 seconds, most of it waiting for the demo to start it again.

![Stats page with all instances green again](evidence/screenshots/6-stats-app2-recovered.png)

Real terminal output from the same session: [docker compose ps](evidence/demo/docker-compose-ps.txt) and
[one failover test](evidence/demo/failover-test-stop.txt). That test is a separate run, so its times differ a
little from the table in [Findings](#findings).

## Session and state handling

- **The instances are stateless.** Nothing about a user is kept in an instance's memory or disk, so any
  instance can answer any request and losing one loses no data. The visit counter is in Redis.
- **Sticky sessions are not used.** They would tie a user to one instance, and that user's session would
  be lost with it. Login sessions, if added, should go in Redis or in signed cookies.
- **The counter uses Redis `INCR`**, which is atomic, so two instances adding a visit at the same moment
  cannot overwrite each other.
- **Retries are safe.** HAProxy may repeat a `GET` on another instance. It repeats a `POST` only when the
  connection was never made, because otherwise the visit could be counted twice.

## Database considerations

- Redis writes to an append-only file on a named volume, so data survives a container restart. By default
  it is flushed to disk once per second, so a power cut can lose about one second of writes.
- A volume protects against losing the container, not the disk. It is **not a backup**.
- There is one Redis, so it is a single point of failure. Production would use a replica with automatic
  failover (Redis Sentinel or a managed service). Replication is normally asynchronous, so the newest
  writes can still be lost during a failover.
- For important records such as orders or accounts, use a relational database such as PostgreSQL with a
  standby in another zone, tested backups, and connection pooling, because every app instance opens its
  own connections.
- During a rolling update old and new app versions run together, so database changes must work with both.

## Assumptions

- "Instance" means a container. All containers share one computer, which simulates several servers.
- The traffic is simulated by the test script and the visit counter is demonstration data.
- Traffic is light. These are failover tests, not load or capacity tests.
- The stats page needs no password because it is only reachable from this computer.

## Limitations

- **HAProxy, Redis and the host machine are still single points of failure.** This project only removes the
  app instance as one.
- `/health` does not check Redis, on purpose. Redis is shared, so checking it would make HAProxy remove all
  three instances at once and take down `/` as well.
- While Redis is down, each `/visits` request holds a worker thread for 1 to 2 seconds. Heavy traffic to
  `/visits` could use up the threads and slow down `/` too; production would add a circuit breaker.
- A `POST` already in progress on an instance that crashes can fail and is not retried. The continuous
  test traffic uses `GET`, so the zero-failure results do not cover this case.
- Docker restarts a container whose process exits, but does **not** restart one that is only marked
  unhealthy. HAProxy avoids it, and someone still has to fix it.
- Restarting HAProxy or changing its configuration interrupts traffic.
- Traffic is plain HTTP, and there is no monitoring or alerting.

## What production would need

1. Two or more load balancers sharing one address (keepalived), or a managed cloud load balancer.
2. App instances on different machines in different availability zones, with an orchestrator such as
   Kubernetes to replace failed ones and do rolling updates.
3. Redis with automatic failover, or a managed service, plus backups that are regularly restored as a test.
4. HTTPS, a secrets manager instead of `.env`, and a private, password-protected stats page.
5. Central logs, metrics and alerts for errors, latency and removed instances.
6. Load tests, to prove the remaining instances can carry the full traffic when one is lost.

## Stop and clean up

```sh
docker compose down        # stop; the visit counter is kept
docker compose down -v     # stop and also delete the counter data
```

## Troubleshooting

| Problem | Fix |
|---|---|
| `env file .env not found` or `copy .env.example to .env first` | Run `cp .env.example .env` |
| `port is already allocated` | Change `LB_PORT` or `STATS_PORT` in `.env`, then run `docker compose up -d` |
| `/visits` returns 503 | Redis is down or the password differs: `docker compose ps`, `docker compose logs redis` |
| Test says `All instances must be UP` | Wait a few seconds, or run `docker compose up -d --wait` and look at the stats page |
| An instance stays DOWN | `docker compose exec app2 rm -f /tmp/unhealthy`, then `docker compose logs app2` |
| Changes to `haproxy.cfg` have no effect | `docker compose restart haproxy` |

## Project layout

```text
app/            Flask API, its requirements and Dockerfile
haproxy/        Load balancer configuration
scripts/        Failover and state tests
tests/          Unit tests
evidence/       Results written by the test scripts, screenshots and demo video
compose.yaml    The whole stack
```

## Tools used

Python, Flask, gunicorn, Redis, HAProxy, Docker Compose, pytest, fakeredis, ruff and GitHub Actions.
Playwright was used once to take the screenshots and record the video; the project does not need it.

**Claude Code** (an AI coding assistant) was used to write the code, tests and documentation and to run the
tests. The results in `evidence/` were produced by the scripts in this repository and were not edited.
