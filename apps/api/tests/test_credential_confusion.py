"""A credential works only on its own routes, and never appears in logs or errors."""

import logging
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass

import pytest
from credential_support import (
    Api,
    bearer,
    claims_of,
    cli,
    console_claims,
    create_run,
    new_org_key,
    open_api,
    sign,
)

ROUTES = {
    "console": "/v1/runs",
    "run": "/v1/run",
    "org_key": "/v1/customers/acme/runs",
}


@pytest.fixture
async def api(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[Api, None]:
    async with open_api(monkeypatch) as opened:
        yield opened


@dataclass
class Credentials:
    by_type: dict[str, str]

    def __getitem__(self, name: str) -> str:
        return self.by_type[name]


async def _credentials(api: Api) -> Credentials:
    """One valid credential of each type, all for organization north, customer acme."""
    org_key = await new_org_key(api, "north")
    run_token = (await create_run(api, org_key))["run_token"]
    console = sign(console_claims("north", "acme"))
    return Credentials({"console": console, "run": run_token, "org_key": org_key})


async def _status(api: Api, route: str, credential: str) -> int:
    response = await api.http.get(ROUTES[route], headers=bearer(credential))
    return response.status_code


@pytest.mark.parametrize(
    ("route", "wrong"),
    [
        ("console", "run"),
        ("console", "org_key"),
        ("run", "console"),
        ("run", "org_key"),
        ("org_key", "console"),
        ("org_key", "run"),
    ],
)
async def test_wrong_credential_type_returns_401(
    api: Api, route: str, wrong: str
) -> None:
    credentials = await _credentials(api)
    # Both are valid where they belong, so only the type can explain the 401.
    assert await _status(api, route, credentials[route]) == 200
    assert await _status(api, wrong, credentials[wrong]) == 200
    assert await _status(api, route, credentials[wrong]) == 401


async def test_only_the_audience_separates_the_two_jwts(api: Api) -> None:
    """Give one JWT every claim of both types, so that `aud` alone decides."""
    credentials = await _credentials(api)
    claims = claims_of(credentials["run"]) | claims_of(credentials["console"])
    for aud, console, run in [
        ("acp-console", 200, 401),
        ("acp-run", 401, 200),
        (["acp-console", "acp-run"], 401, 401),
        (["acp-console"], 401, 401),
        ("acp", 401, 401),
        ("", 401, 401),
        (None, 401, 401),
    ]:
        token = sign(claims, aud=aud)
        got = [await _status(api, route, token) for route in ("console", "run")]
        assert got == [console, run], aud


def _pieces(credential: str) -> set[str]:
    """Every 12-character piece of a credential, leaving out a JWT's constant header."""
    secret = credential.partition(".")[2] or credential[-43:]
    return {secret[i : i + 12] for i in range(len(secret) - 11)}


async def test_auth_failures_never_reveal_a_credential(
    api: Api, caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    good = await _credentials(api)
    _, listed, _ = await cli(api.redis, "list", "--org", "north")
    revoke = ("revoke", "--org", "north", "--key-id", listed.split()[0])
    past = int(time.time()) - 1
    run_claims = claims_of(good["run"])
    rejected = [
        *good.by_type.values(),
        sign(run_claims, exp=past),
        sign(run_claims, jti="0" * 32),
        sign(run_claims, org_id="bad id"),
        sign(console_claims(), exp=past),
        good["run"][:-4] + "AAAA",
        good["org_key"][:-4] + "AAAA",
    ]
    assert (await cli(api.redis, *revoke))[0] == 0

    seen: list[str] = []
    failures = 0
    for credential in rejected:
        for url in ROUTES.values():
            response = await api.http.get(url, headers=bearer(credential))
            failures += response.status_code == 401
            if response.status_code == 401:
                seen.append(f"{response.text} {response.headers}")
        # A scheme typo takes another path through the header parser.
        typo = await api.http.get("/v1/run", headers={"Authorization": credential})
        assert typo.status_code == 401
        seen.append(f"{typo.text} {typo.headers}")
    assert failures == 3 * len(rejected) - 2  # all but the console and run tokens

    formatter = logging.Formatter()
    seen += [formatter.format(record) + str(vars(record)) for record in caplog.records]
    assert caplog.records  # the capture works
    seen += capfd.readouterr()
    output = "\n".join(seen)
    leaked = [c[:12] for c in rejected if any(p in output for p in _pieces(c))]
    assert leaked == []
