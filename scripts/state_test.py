"""State test: shows that the visit counter is shared, survives a Redis outage,
and that Redis is a single point of failure for the counter (but not for / ).

Usage:  python scripts/state_test.py      (the stack must already be running)
"""

import json
import sys
import time
from datetime import UTC, datetime

from failover_test import INSTANCES, ROOT, call, compose, is_up


def main():
    started = datetime.now(UTC).isoformat(timespec="seconds")
    # Six visits go round-robin through the instances but use one counter
    visits = [call("/visits", "POST")[1] for _ in range(6)]
    counts = [v.get("visits") for v in visits]

    print("Stopping Redis ...")
    compose("stop", "redis")
    try:
        time.sleep(8)  # long enough for HAProxy to remove instances, if it was going to
        during = {"GET /": call("/")[0], "GET /visits": call("/visits")[0]}
        still_up = [name for name in INSTANCES if is_up(name)]
    finally:
        print("Starting Redis ...")
        compose("up", "-d", "--wait", "redis")
    after = call("/visits")[1].get("visits")

    checks = {
        "every instance used the shared counter": {v.get("instance") for v in visits}
        == set(INSTANCES),
        "counter went up by one each time": None not in counts
        and counts == list(range(counts[0], counts[0] + 6)),
        "home page works without Redis": during["GET /"] == 200,
        "counter fails without Redis (known limitation)": during["GET /visits"] == 503,
        "HAProxy kept all instances": still_up == INSTANCES,
        "counter value survived the Redis restart": after == counts[-1],
    }
    result = {
        "started_utc": started,
        "visits": visits,
        "http_status_while_redis_down": during,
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
