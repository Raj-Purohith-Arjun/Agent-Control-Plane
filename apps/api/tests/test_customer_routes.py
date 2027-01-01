"""Organization-key routes: every customer of the key's organization, and no other."""

from collections.abc import AsyncGenerator

import pytest
from credential_support import (
    Api,
    bearer,
    console_claims,
    create_run,
    new_org_key,
    open_api,
    sign,
)


@pytest.fixture
async def api(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[Api, None]:
    async with open_api(monkeypatch) as opened:
        yield opened


async def test_one_key_serves_every_customer_of_its_org(api: Api) -> None:
    key = await new_org_key(api, "north")
    for tenant_id in ("acme", "globex"):
        run = await create_run(api, key, tenant_id, max_steps=7)
        assert (run["org_id"], run["tenant_id"]) == ("north", tenant_id)
        assert run["config"]["max_steps"] == 7
        base = f"/v1/customers/{tenant_id}/runs"
        listed = await api.http.get(base, headers=bearer(key))
        assert [r["run_id"] for r in listed.json()["items"]] == [run["run_id"]]
        read = await api.http.get(f"{base}/{run['run_id']}", headers=bearer(key))
        assert read.json()["run_id"] == run["run_id"]
        cancelled = await api.http.post(
            f"{base}/{run['run_id']}/cancel", headers=bearer(key)
        )
        assert cancelled.json()["status"] == "cancelled"


async def test_console_and_org_key_see_the_same_runs(api: Api) -> None:
    run = await create_run(api, await new_org_key(api, "north"))
    console = bearer(sign(console_claims("north", "acme")))
    read = await api.http.get(f"/v1/runs/{run['run_id']}", headers=console)
    assert read.status_code == 200
    assert "run_token" not in read.json()


async def test_org_key_on_another_orgs_customer_returns_404(api: Api) -> None:
    north = bearer(await new_org_key(api, "north"))
    south_key = await new_org_key(api, "south")
    run = await create_run(api, south_key, "acme")
    base = "/v1/customers/acme/runs"
    url = f"{base}/{run['run_id']}"

    missing = await api.http.get(f"{base}/run_missing", headers=north)
    read = await api.http.get(url, headers=north)
    cancelled = await api.http.post(f"{url}/cancel", headers=north)
    assert missing.status_code == read.status_code == cancelled.status_code == 404
    assert missing.json() == read.json() == cancelled.json()
    # The same customer name in the key's own organization is a different customer.
    assert (await api.http.get(base, headers=north)).json()["items"] == []
    own = await api.http.get(url, headers=bearer(south_key))
    assert own.json()["status"] == "queued"


async def test_run_of_another_customer_returns_404(api: Api) -> None:
    key = await new_org_key(api, "north")
    run = await create_run(api, key, "acme")
    url = f"/v1/customers/globex/runs/{run['run_id']}"
    assert (await api.http.get(url, headers=bearer(key))).status_code == 404
    cancelled = await api.http.post(f"{url}/cancel", headers=bearer(key))
    assert cancelled.status_code == 404


async def test_request_cannot_choose_its_org(api: Api) -> None:
    headers = bearer(await new_org_key(api, "north"))
    url = "/v1/customers/acme/runs"
    in_body = await api.http.post(url, json={"org_id": "south"}, headers=headers)
    assert in_body.status_code == 422
    in_query = await api.http.post(f"{url}?org_id=south", json={}, headers=headers)
    assert in_query.json()["org_id"] == "north"


async def test_invalid_customer_id_is_rejected_after_authentication(api: Api) -> None:
    headers = bearer(await new_org_key(api, "north"))
    assert (
        await api.http.get("/v1/customers/a:b/runs", headers=headers)
    ).status_code == 422
    assert (await api.http.get("/v1/customers/a:b/runs")).status_code == 401


async def test_run_token_is_returned_only_by_the_first_create(api: Api) -> None:
    headers = bearer(await new_org_key(api, "north")) | {"Idempotency-Key": "once"}
    url = "/v1/customers/acme/runs"
    first = await api.http.post(url, json={}, headers=headers)
    again = await api.http.post(url, json={}, headers=headers)
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json()["run_id"] == again.json()["run_id"]
    assert first.json()["run_token"]
    assert again.json()["run_token"] is None


async def test_wall_clock_over_one_day_is_rejected(api: Api) -> None:
    headers = bearer(await new_org_key(api, "north"))
    url = "/v1/customers/acme/runs"
    over = await api.http.post(url, json={"max_wall_clock_s": 86401}, headers=headers)
    assert over.status_code == 422
    at_cap = await api.http.post(url, json={"max_wall_clock_s": 86400}, headers=headers)
    assert at_cap.status_code == 201


async def test_idempotency_keys_of_console_and_org_key_never_collide(api: Api) -> None:
    idem = {"Idempotency-Key": "once"}
    org_key = bearer(await new_org_key(api, "north")) | idem
    console = bearer(sign(console_claims("north", "acme"))) | idem
    org_url, console_url = "/v1/customers/acme/runs", "/v1/runs"

    by_console = await api.http.post(console_url, json={}, headers=console)
    by_org_key = await api.http.post(org_url, json={}, headers=org_key)
    assert (by_console.status_code, by_org_key.status_code) == (201, 201)
    assert by_console.json()["run_id"] != by_org_key.json()["run_id"]
    assert by_org_key.json()["run_token"]

    for url, headers, first in (
        (console_url, console, by_console),
        (org_url, org_key, by_org_key),
    ):
        again = await api.http.post(url, json={}, headers=headers)
        assert again.status_code == 200
        assert again.json()["run_id"] == first.json()["run_id"]


async def test_customer_quota_applies_to_org_keys(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAX_RUNS_PER_HOUR", "1")
    key = await new_org_key(api, "north")
    await create_run(api, key, "acme")
    over = await api.http.post("/v1/customers/acme/runs", json={}, headers=bearer(key))
    assert over.status_code == 429
    assert int(over.headers["Retry-After"]) > 0
    await create_run(api, key, "globex")
