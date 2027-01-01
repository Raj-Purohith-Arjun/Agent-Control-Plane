import ipaddress
import json
import socket
from collections.abc import AsyncGenerator, Callable, Generator
from pathlib import Path
from typing import Any

import fakeredis.aioredis
import pytest
from redis.asyncio import Redis, from_url
from redis_support import redis_container

FIXTURES = Path(__file__).parent / "fixtures"


def _is_loopback(address: object) -> bool:
    host = address[0] if isinstance(address, tuple) else address
    if not isinstance(host, str):
        return True  # AF_UNIX paths and the like never leave the machine.
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail loudly if any test tries to reach a non-loopback host."""
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guarded_connect(self: socket.socket, address: Any) -> None:
        if not _is_loopback(address):
            raise RuntimeError(f"network access blocked in tests: {address!r}")
        real_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:
        if not _is_loopback(address):
            raise RuntimeError(f"network access blocked in tests: {address!r}")
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)


@pytest.fixture
def load_fixture() -> Callable[[str], dict[str, Any]]:
    def _load(name: str) -> dict[str, Any]:
        data: dict[str, Any] = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
        return data

    return _load


@pytest.fixture(scope="session")
def redis8_url() -> Generator[str]:
    with redis_container() as url:
        yield url


@pytest.fixture(params=["fakeredis", "redis8"])
async def any_redis(request: pytest.FixtureRequest) -> AsyncGenerator[Redis]:
    """An empty Redis: once as fakeredis, once as the real Redis 8."""
    if request.param == "fakeredis":
        redis: Redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    else:
        url = request.getfixturevalue("redis8_url")
        redis = from_url(url, decode_responses=True)
        await redis.flushdb()
    try:
        yield redis
    finally:
        await redis.aclose()
