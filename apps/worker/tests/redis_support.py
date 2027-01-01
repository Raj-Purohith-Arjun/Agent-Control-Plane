"""A throwaway Redis 8 container for tests that need the real server."""

import os
import re
import subprocess
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import NoReturn

import pytest

COMPOSE = Path(__file__).resolve().parents[3] / "docker-compose.yml"


def _docker(*args: str, timeout: float = 30) -> str:
    done = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=True
    )
    return done.stdout.strip()


def docker_missing(reason: str) -> NoReturn:
    """Skip on a developer's machine. CI has Docker, so there a skip hides a fault."""
    if os.getenv("CI"):
        pytest.fail(f"real-Redis tests must run in CI: {reason}")
    pytest.skip(reason)


def redis_image() -> str:
    """Return the pinned image the Compose stack runs."""
    found = re.search(r"image:\s*(redis:8@sha256:\S+)", COMPOSE.read_text("utf-8"))
    assert found, "docker-compose.yml has no pinned redis:8 image"
    return found[1]


@contextmanager
def redis_container() -> Generator[str]:
    """Run Redis on a free loopback port, yield its URL, then remove it."""
    try:
        _docker("info")
    except (OSError, subprocess.SubprocessError) as exc:
        docker_missing(f"Docker daemon not available: {type(exc).__name__}")
    # The first run on a machine pulls the image.
    container = _docker(
        "run", "-d", "--rm", "-p", "127.0.0.1::6379", redis_image(), timeout=180
    )
    try:
        for _ in range(100):
            ping = subprocess.run(
                ["docker", "exec", container, "redis-cli", "ping"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if ping.stdout.strip() == "PONG":
                break
            time.sleep(0.1)
        else:
            pytest.fail("the Redis container did not start")
        port = _docker("port", container, "6379/tcp").rsplit(":", 1)[1]
        yield f"redis://127.0.0.1:{port}/0"
    finally:
        _docker("rm", "-f", container)
