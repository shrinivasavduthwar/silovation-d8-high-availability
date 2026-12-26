"""State test: shows that the visit counter is shared, survives a Redis outage,
and that Redis is a single point of failure for the counter (but not for / ).

Usage:  python scripts/state_test.py      (the stack must already be running)
"""

import json
import sys
import threading
import time
from datetime import UTC, datetime

from failover_test import INSTANCES, ROOT, call, compose, is_up

MAX_WAIT = 3  # seconds a user may wait for an answer while Redis is down


def load(path, seconds):
    """Keep requesting one page for some seconds."""
    end = time.time() + seconds
    while time.time() < end:
        call(path)
        time.sleep(0.05)


def timed(path):
    start = time.time()
    status = call(path)[0]
    return {"http_status": status, "seconds": round(time.time() - start, 2)}


def main():
    started = datetime.now(UTC).isoformat(timespec="seconds")
    # Six visits go round-robin through the instances but use one counter
    visits = [call("/visits", "POST")[1] for _ in range(6)]
    counts = [v.get("visits") for v in visits]

    print("Stopping Redis ...")
    compose("stop", "redis")
    try:
        # 4 clients keep asking for the broken page, to see if that also hurts "/"
        clients = [threading.Thread(target=load, args=("/visits", 10)) for _ in range(4)]
        for client in clients:
            client.start()
        time.sleep(8)  # long enough for HAProxy to remove instances, if it was going to
        during = {"GET /": timed("/"), "GET /visits": timed("/visits")}
        still_up = [name for name in INSTANCES if is_up(name)]
        for client in clients:
            client.join()
    finally:
        print("Starting Redis ...")
        compose("up", "-d", "--wait", "redis")
    after = call("/visits")[1].get("visits")

    checks = {
        "every instance used the shared counter": {v.get("instance") for v in visits}
        == set(INSTANCES),
        "counter went up by one each time": None not in counts
        and counts == list(range(counts[0], counts[0] + 6)),
        "home page works without Redis": during["GET /"]["http_status"] == 200,
        "counter fails without Redis (known limitation)": during["GET /visits"]["http_status"]
        == 503,
        f"answers arrive within {MAX_WAIT}s without Redis": all(
            answer["seconds"] <= MAX_WAIT for answer in during.values()
        ),
        "HAProxy kept all instances": still_up == INSTANCES,
        "counter value survived the Redis restart": after == counts[-1],
    }
    result = {
        "started_utc": started,
        "visits": visits,
        "while_redis_down": during,
        "instances_up_while_redis_down": still_up,
        "counter_after_redis_restart": after,
        "checks": checks,
        "passed": all(checks.values()),
    }
    report = json.dumps(result, indent=2)
    (ROOT / "evidence" / "state-test.json").write_text(report + "\n", encoding="utf-8")
    print(report)
    print("RESULT:", "PASSED" if result["passed"] else "FAILED")
    sys.exit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
