"""Time reserve+settle pairs against the Redis at REDIS_URL, one after another.

It writes under an organization of its own and deletes those keys when it ends.
"""

import argparse
import asyncio
import os
import platform
import subprocess
import time
from uuid import uuid4

from contracts import keys
from redis.asyncio import Redis, from_url
from worker.ledger import BudgetLedger, BudgetScope

WARM_UP = 100


def _percentile(sorted_ms: list[float], percent: int) -> float:
    """Return the nearest-rank percentile."""
    rank = -(-len(sorted_ms) * percent // 100)
    return sorted_ms[max(rank, 1) - 1]


def _output(*command: str) -> str:
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return ""
    return done.stdout.strip()


def _machine() -> str:
    chip = _output("sysctl", "-n", "machdep.cpu.brand_string") or platform.processor()
    return f"{chip}, {os.cpu_count()} CPUs, {platform.platform()}"


def _git_sha() -> str:
    dirty = " (uncommitted changes)" if _output("git", "status", "--porcelain") else ""
    return (_output("git", "rev-parse", "HEAD") or "unknown") + dirty


async def _bench(redis: Redis, org_id: str, pairs: int) -> dict[str, list[float]]:
    ledger = BudgetLedger(redis)
    scope = BudgetScope(org_id=org_id, tenant_id="bench", run_id="bench")
    times: dict[str, list[float]] = {"reserve": [], "settle": [], "pair": []}
    for number in range(WARM_UP + pairs):
        res_id = f"res_{number}"
        start = time.perf_counter()
        reserved = await ledger.reserve(scope, res_id, 1_000, 60_000)
        middle = time.perf_counter()
        settled = await ledger.settle(org_id, res_id, 900)
        end = time.perf_counter()
        if (reserved, settled) != ("ok", "settled"):
            raise RuntimeError(f"unexpected answers: {reserved}, {settled}")
        if number >= WARM_UP:
            times["reserve"].append((middle - start) * 1000)
            times["settle"].append((end - middle) * 1000)
            times["pair"].append((end - start) * 1000)
    return times


async def _main(pairs: int) -> None:
    url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    redis = from_url(url, decode_responses=True)
    org_id = f"bench_{uuid4().hex}"
    try:
        version = (await redis.info("server"))["redis_version"]
        times = await _bench(redis, org_id, pairs)
    finally:
        # Everything here has the throwaway organization's hash tag.
        prefix = keys.reservation_expiry_key(org_id).removesuffix("res-expiry")
        async for key in redis.scan_iter(match=f"{prefix}*", count=1000):
            await redis.delete(key)
        await redis.aclose()
    print(f"N:       {pairs} sequential reserve+settle pairs, after {WARM_UP} warm-up")
    print(f"Redis:   {version}")
    print(f"Machine: {_machine()}")
    print(f"Python:  {platform.python_version()}")
    print(f"Git SHA: {_git_sha()}")
    for name, values in times.items():
        values.sort()
        p50, p99 = _percentile(values, 50), _percentile(values, 99)
        print(f"{name:<8} p50 {p50:.3f} ms   p99 {p99:.3f} ms")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-n", "--pairs", type=int, default=5000)
    arguments = parser.parse_args()
    if arguments.pairs < 1:
        parser.error("--pairs must be at least 1")
    asyncio.run(_main(arguments.pairs))
