"""Failover test: break one app instance while requests keep flowing.

Usage:  python scripts/failover_test.py stop        (container is stopped)
        python scripts/failover_test.py kill        (container is killed, like a crash)
        python scripts/failover_test.py unhealthy   (app runs, but /health fails)

Uses only the Python standard library. The stack must already be running.
Results are written to evidence/ exactly as measured.
"""

import csv
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = "app2"
INSTANCES = ["app1", "app2", "app3"]
WORKERS = 4  # parallel clients
PAUSE = 0.05  # seconds each client waits between requests
PHASE = 5  # seconds of traffic before the failure, during it and after recovery
MIN_SUCCESS = 99.0  # percent of requests that must succeed

# scenario: (commands that break the target, commands that repair it)
SCENARIOS = {
    "stop": (["stop", TARGET], ["start", TARGET]),
    "kill": (["kill", TARGET], ["start", TARGET]),
    "unhealthy": (
        ["exec", "-T", TARGET, "touch", "/tmp/unhealthy"],
        ["exec", "-T", TARGET, "rm", "-f", "/tmp/unhealthy"],
    ),
}


def read_env():
    """Read KEY=value lines from .env."""
    lines = (ROOT / ".env").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line and line[0] != "#")


ENV = read_env()
APP_URL = f"http://127.0.0.1:{ENV['LB_PORT']}"
STATS_URL = f"http://127.0.0.1:{ENV['STATS_PORT']}/;csv"


def compose(*args):
    result = subprocess.run(
        ["docker", "compose", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8"
    )
    if result.returncode != 0:
        raise RuntimeError(f"docker compose {' '.join(args)} failed: {result.stderr}")
    return result.stdout


def call(path, method="GET"):
    """Send one request. Returns (HTTP status, JSON body); status 0 = no answer."""
    try:
        request = urllib.request.Request(APP_URL + path, method=method)
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, {}
    except (OSError, ValueError) as error:
        return 0, {"error": str(error)}


def haproxy_stats():
    """Return {server name: stats row} for the 'apps' backend."""
    with urllib.request.urlopen(STATS_URL, timeout=5) as response:
        text = response.read().decode().lstrip("# ")
    return {r["svname"]: r for r in csv.DictReader(text.splitlines()) if r["pxname"] == "apps"}


def is_up(server):
    return haproxy_stats()[server]["status"].startswith("UP")


class Traffic:
    """Sends requests from several threads until stopped."""

    def __init__(self):
        self.results = []  # (start time, status, instance, seconds taken)
        self.running = True
        self.threads = [threading.Thread(target=self._loop) for _ in range(WORKERS)]
        for thread in self.threads:
            thread.start()

    def _loop(self):
        while self.running:
            start = time.time()
            status, body = call("/")
            self.results.append((start, status, body.get("instance"), time.time() - start))
            time.sleep(PAUSE)

    def stop(self):
        self.running = False
        for thread in self.threads:
            thread.join()


class Watcher:
    """Polls HAProxy and remembers when the target's up/down state changed."""

    def __init__(self):
        self.changes = []  # (time, is up?, status text)
        self.running = True
        self.thread = threading.Thread(target=self._loop)
        self.thread.start()

    def _loop(self):
        while self.running:
            status = haproxy_stats()[TARGET]["status"]
            up = status.startswith("UP")
            if not self.changes or self.changes[-1][1] != up:
                self.changes.append((time.time(), up, status))
            time.sleep(0.1)

    def wait_for(self, up, since, timeout=60):
        """Return the time of the first change to `up` after `since`."""
        while time.time() < since + timeout:
            for when, state, _ in self.changes:
                if state == up and when >= since:
                    return when
            time.sleep(0.05)
        raise RuntimeError(f"HAProxy did not mark {TARGET} {'up' if up else 'down'} in {timeout}s")

    def stop(self):
        self.running = False
        self.thread.join()


def run(scenario):
    break_command, repair_command = SCENARIOS[scenario]
    if not all(is_up(name) for name in INSTANCES):
        raise RuntimeError("All instances must be UP before the test starts")

    before = haproxy_stats()["BACKEND"]
    began = datetime.now(UTC)
    traffic, watcher = Traffic(), Watcher()
    try:
        time.sleep(PHASE)
        visits = [call("/visits", "POST")[1].get("visits")]

        print(f"Breaking {TARGET} ({scenario}) ...")
        broken_at = time.time()
        compose(*break_command)
        removed_at = watcher.wait_for(up=False, since=broken_at)
        print(f"HAProxy removed {TARGET} after {removed_at - broken_at:.1f}s")
        time.sleep(PHASE)
        visits.append(call("/visits", "POST")[1].get("visits"))

        print(f"Repairing {TARGET} ...")
        repaired_at = time.time()
        compose(*repair_command)
        returned_at = watcher.wait_for(up=True, since=repaired_at)
        print(f"HAProxy returned {TARGET} after {returned_at - repaired_at:.1f}s")
        time.sleep(PHASE)
        visits.append(call("/visits", "POST")[1].get("visits"))
    finally:
        traffic.stop()
        watcher.stop()
        compose(*repair_command)  # never leave the target broken
    after = haproxy_stats()["BACKEND"]

    def count(start, end):
        """Successful requests per instance that started between two times."""
        found = Counter(r[2] for r in traffic.results if start <= r[0] < end and r[1] == 200)
        return {name: found[name] for name in INSTANCES}

    total = len(traffic.results)
    failed = [r for r in traffic.results if r[1] != 200]
    success = 100 * (total - len(failed)) / total
    phases = {
        "1 before the failure": count(0, broken_at),
        "2 failing, not yet removed": count(broken_at, removed_at),
        "3 removed by HAProxy": count(removed_at, repaired_at),
        "4 repaired, not yet returned": count(repaired_at, returned_at),
        "5 after recovery": count(returned_at, float("inf")),
    }
    others = [name for name in INSTANCES if name != TARGET]
    checks = {
        "all instances served traffic before": all(phases["1 before the failure"].values()),
        "target got no traffic while removed": phases["3 removed by HAProxy"][TARGET] == 0,
        "other instances kept serving": all(phases["3 removed by HAProxy"][n] for n in others),
        "target serves traffic again": phases["5 after recovery"][TARGET] > 0,
        "visit counter had no gap": None not in visits
        and visits == list(range(visits[0], visits[0] + 3)),
        f"at least {MIN_SUCCESS}% of requests succeeded": success >= MIN_SUCCESS,
    }
    return {
        "scenario": scenario,
        "target": TARGET,
        "started_utc": began.isoformat(timespec="seconds"),
        "detection_seconds": round(removed_at - broken_at, 2),
        "recovery_seconds": round(returned_at - repaired_at, 2),
        "total_requests": total,
        "failed_requests": len(failed),
        "success_percent": round(success, 3),
        "slowest_request_seconds": round(max(r[3] for r in traffic.results), 2),
        "haproxy_retries": int(after["wretr"]) - int(before["wretr"]),
        "haproxy_redispatches": int(after["wredis"]) - int(before["wredis"]),
        "requests_per_instance": count(0, float("inf")),
        "requests_per_phase": phases,
        "visit_counter": visits,
        "haproxy_status_changes": [
            {"seconds_from_failure": round(when - broken_at, 2), "status": status}
            for when, _, status in watcher.changes
        ],
        "failures": [
            {"seconds_from_failure": round(r[0] - broken_at, 2), "http_status": r[1]}
            for r in failed
        ],
        "checks": checks,
        "passed": all(checks.values()),
    }


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in SCENARIOS:
        sys.exit(__doc__)
    scenario = sys.argv[1]
    result = run(scenario)

    folder = ROOT / "evidence"
    folder.mkdir(exist_ok=True)
    report = json.dumps(result, indent=2)
    (folder / f"failover-{scenario}.json").write_text(report + "\n", encoding="utf-8")

    # HAProxy's own log is independent proof of what the script measured
    since = result["started_utc"].replace("+00:00", "Z")
    log = compose("logs", "haproxy", "--timestamps", "--no-log-prefix", "--since", since)
    # (HAProxy prints each event twice; the copies tagged [WARNING] are skipped)
    lines = [x for x in log.splitlines() if "erver apps/" in x and "[WARNING]" not in x]
    text = "\n".join(lines) + "\n"
    (folder / f"failover-{scenario}-haproxy.log").write_text(text, encoding="utf-8")

    print(report)
    print("RESULT:", "PASSED" if result["passed"] else "FAILED")
    sys.exit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
