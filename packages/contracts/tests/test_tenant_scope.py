"""keys.parse_tenant_scope reads back the ids of keys that keys.py built."""

import inspect
from collections.abc import Callable

import pytest
from contracts import keys

BUILDERS: dict[str, Callable[..., str]] = {
    name: fn
    for name, fn in inspect.getmembers(keys, inspect.isfunction)
    if name.endswith("_key")
    and fn.__module__ == keys.__name__
    # These have no tenant to read back; test_keys.py checks that parsing rejects them.
    and name
    not in {
        "org_api_key",
        "org_budget_key",
        "reservation_key",
        "reservation_expiry_key",
    }
}


@pytest.mark.parametrize("name", sorted(BUILDERS))
@pytest.mark.parametrize(
    ("org_id", "tenant_id"),
    [("demo", "acme"), ("t", "acp"), ("-", "_"), ("Z" * 64, "a" * 64)],
)
def test_parse_tenant_scope_round_trips_every_builder(
    name: str, org_id: str, tenant_id: str
) -> None:
    fn = BUILDERS[name]
    rest = ["queue"] * (len(inspect.signature(fn).parameters) - 2)
    key = fn(org_id, tenant_id, *rest)
    assert keys.parse_tenant_scope(key) == (org_id, tenant_id)


@pytest.mark.parametrize(
    "key",
    [
        "acp:{a:t:b:queue",
        "acp:{{a}}:t:b:queue",
        "t:a:queue",
        "acp:{a}:t:b c:queue",
        "",
        "acp:a:t:b:queue",
        "acp:a}:t:b:queue",
        "acp:{}:t:b:queue",
        "acp:{a b}:t:b:queue",
        "acp:{a}:t::queue",
        "acp:{a}:x:b:queue",
        "acp:{a}:t:b",
        "acp:{a}:t:b:",
        "acp:{a}:t:b:queue\n",
        "acp:{a}:t:b:{c}",
        " acp:{a}:t:b:queue",
        "xacp:{a}:t:b:queue",
        "acp:{" + "a" * 65 + "}:t:b:queue",
        "acp:{a}:t:" + "b" * 65 + ":queue",
        "acp:{*}:t:*:queue",
    ],
)
def test_parse_tenant_scope_rejects_keys_it_did_not_build(key: str) -> None:
    with pytest.raises(ValueError, match="not a tenant key"):
        keys.parse_tenant_scope(key)
