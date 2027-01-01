"""Organization API keys: the CLI that manages them, and how they authenticate."""

import hashlib
import json
import re
from collections.abc import AsyncGenerator

import pytest
from contracts import keys
from credential_support import Api, bearer, cli, new_org_key, open_api


@pytest.fixture
async def api(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[Api, None]:
    async with open_api(monkeypatch) as opened:
        yield opened


async def _status(api: Api, key: str, tenant_id: str = "acme") -> int:
    response = await api.http.get(
        f"/v1/customers/{tenant_id}/runs", headers=bearer(key)
    )
    return response.status_code


async def _only_key_id(api: Api, org_id: str) -> str:
    _, out, _ = await cli(api.redis, "list", "--org", org_id)
    (line,) = out.splitlines()
    return line.split()[0]


async def test_cli_create_prints_a_key_that_works(api: Api) -> None:
    code, out, err = await cli(api.redis, "create", "--org", "north")
    assert code == 0
    assert re.fullmatch(r"acp_sk_north_[A-Za-z0-9_-]{43}\n", out)
    assert out.strip() not in err
    assert await _status(api, out.strip()) == 200


async def test_only_the_hash_of_a_key_is_stored(api: Api) -> None:
    key = await new_org_key(api, "north")
    digest = hashlib.sha256(key.encode()).hexdigest()
    record = await api.redis.hgetall(keys.org_api_key(("north"), digest))
    assert set(record) == {"key_id", "created_at"}

    stored = {
        name: await api.redis.hgetall(name) async for name in api.redis.scan_iter()
    }
    assert len(stored) == 2
    assert all(name.startswith("acp:{north}:") for name in stored)
    assert key[-43:] not in json.dumps(stored)


async def test_cli_list_shows_keys_of_one_org_without_secrets(api: Api) -> None:
    first = await new_org_key(api, "north")
    second = await new_org_key(api, "north")
    await new_org_key(api, "south")

    code, out, _ = await cli(api.redis, "list", "--org", "north")
    assert code == 0
    assert len(out.splitlines()) == 2
    assert all(line.endswith("active") for line in out.splitlines())
    for key in (first, second):
        assert key[-43:] not in out
        assert hashlib.sha256(key.encode()).hexdigest() not in out


async def test_cli_revoke_makes_the_key_return_401(api: Api) -> None:
    key = await new_org_key(api, "north")
    key_id = await _only_key_id(api, "north")
    other = await new_org_key(api, "north")
    assert await _status(api, key) == 200

    code, _, _ = await cli(api.redis, "revoke", "--org", "north", "--key-id", key_id)
    assert code == 0
    assert await _status(api, key) == 401
    assert await _status(api, other) == 200
    _, listed, _ = await cli(api.redis, "list", "--org", "north")
    states = {line.split()[0]: line for line in listed.splitlines()}
    assert "revoked" in states.pop(key_id)
    assert all(line.endswith("active") for line in states.values())


async def test_revoking_twice_keeps_the_first_time(api: Api) -> None:
    await new_org_key(api, "north")
    revoke = ("revoke", "--org", "north", "--key-id", await _only_key_id(api, "north"))
    assert (await cli(api.redis, *revoke))[0] == 0
    _, first, _ = await cli(api.redis, "list", "--org", "north")
    assert (await cli(api.redis, *revoke))[0] == 0
    _, second, _ = await cli(api.redis, "list", "--org", "north")
    assert "revoked" in first
    assert first == second


async def test_cli_cannot_revoke_a_key_of_another_org(api: Api) -> None:
    key = await new_org_key(api, "north")
    key_id = await _only_key_id(api, "north")
    code, _, err = await cli(api.redis, "revoke", "--org", "south", "--key-id", key_id)
    assert code == 1
    assert "no such key id" in err
    assert await _status(api, key) == 200


async def test_cli_revoke_does_not_echo_a_pasted_key(api: Api) -> None:
    key = await new_org_key(api, "north")
    code, out, err = await cli(api.redis, "revoke", "--org", "north", "--key-id", key)
    assert code == 1
    assert key[-43:] not in out + err


@pytest.mark.parametrize("org_id", ["a", "a_b", "_", "-", "acp_sk_x", "o" * 64])
async def test_org_is_parsed_out_of_the_key(api: Api, org_id: str) -> None:
    key = await new_org_key(api, org_id)
    created = await api.http.post(
        "/v1/customers/acme/runs", json={}, headers=bearer(key)
    )
    assert created.status_code == 201
    assert created.json()["org_id"] == org_id


async def test_key_with_its_org_swapped_returns_401(api: Api) -> None:
    key = await new_org_key(api, "north")
    await new_org_key(api, "south")
    assert await _status(api, key) == 200
    assert await _status(api, key.replace("north", "south")) == 401


async def test_malformed_keys_return_401(api: Api) -> None:
    key = await new_org_key(api, "north")
    assert await _status(api, key) == 200
    secret = key[-43:]
    for bad in (
        key[:-1],
        key + "A",
        f"acp_sk__{secret}",
        f"acp_sk_{secret}",
        f"acp_sk_a}}:x_{secret}",
        f"acp_sk_{'o' * 65}_{secret}",
        f"ACP_SK_north_{secret}",
        "acp_sk_north_" + "A" * 43,
        "x",
    ):
        assert await _status(api, bad) == 401, bad
    missing = await api.http.get("/v1/customers/acme/runs")
    assert missing.status_code == 401
