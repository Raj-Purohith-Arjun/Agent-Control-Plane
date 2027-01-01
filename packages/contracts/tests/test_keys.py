import inspect
import random
import re
import string
from collections.abc import Callable
from typing import Any

import pytest
from contracts import keys
from contracts._types import SafeId
from pydantic import TypeAdapter, ValidationError

_SAFE_CHARS = string.ascii_letters + string.digits + "_-"
_SAFE_ADAPTER = TypeAdapter(SafeId)

PUBLIC_KEY_FUNCTIONS: list[tuple[str, Callable[..., str], int]] = [
    (name, fn, len(inspect.signature(fn).parameters))
    for name, fn in inspect.getmembers(keys, inspect.isfunction)
    if not name.startswith("_")
    and fn.__module__ == keys.__name__
    and inspect.signature(fn).return_annotation is str
]

# These belong to an organization and to no customer, so they have no `:t:` part.
ORG_KEY_FUNCTIONS = {
    "org_api_key",
    "org_api_key_index",
    "org_budget_key",
    "reservation_key",
    "reservation_expiry_key",
}


def _generate_safe_ids(seed: int = 42, count: int = 40) -> list[str]:
    rng = random.Random(seed)
    ids = ["a", "acme", "tenant_01", "t-99", "A" * 64]
    for _ in range(count):
        length = rng.randint(1, 64)
        ids.append("".join(rng.choice(_SAFE_CHARS) for _ in range(length)))
    return ids


def test_public_key_functions_cover_expected_keyspace() -> None:
    names = {name for name, _, _ in PUBLIC_KEY_FUNCTIONS}
    assert names == {
        "run_key",
        "run_events_key",
        "tenant_queue_key",
        "tenant_queue_scan_pattern",
        "tenant_inflight_key",
        "tenant_inflight_scan_pattern",
        "tenant_runs_key",
        "lease_key",
        "fence_key",
        "checkpoint_key",
        "quota_key",
        "idempotency_key",
        "org_api_key",
        "org_api_key_index",
        "org_budget_key",
        "tenant_budget_key",
        "run_budget_key",
        "reservation_key",
        "reservation_expiry_key",
    }


@pytest.mark.parametrize("tenant_id", _generate_safe_ids())
def test_every_public_key_function_prefixes_with_tenant_id(tenant_id: str) -> None:
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tenant_id)
    secondary = _generate_safe_ids(seed=99, count=5)[0]
    for name, fn, arity in PUBLIC_KEY_FUNCTIONS:
        if arity == 0 or name in ORG_KEY_FUNCTIONS:
            continue
        args = ["org_1", tenant_id] + [secondary] * (arity - 2)
        built = fn(*args)
        assert built.startswith(f"acp:{{org_1}}:t:{tenant_id}:"), (
            f"{name} returned {built!r}, expected prefix acp:{{org_1}}:t:{tenant_id}:"
        )


def test_org_level_keys_cannot_be_confused_with_tenant_keys() -> None:
    digest = "a" * 64
    built = {keys.org_api_key("org_1", digest), keys.org_api_key_index("org_1")}
    assert built == {f"acp:{{org_1}}:api_key:{digest}", "acp:{org_1}:api_keys"}
    ledger = {
        keys.org_budget_key("org_1", "2027-01"),
        keys.reservation_key("org_1", "res_1"),
        keys.reservation_expiry_key("org_1"),
    }
    for key in built | ledger:
        with pytest.raises(ValueError, match="not a tenant key"):
            keys.parse_tenant_scope(key)
    for crafted in ("x:t:acme:run:1", "x}", "x*", ""):
        with pytest.raises(ValidationError):
            keys.org_api_key("org_1", crafted)
        with pytest.raises(ValidationError):
            keys.org_api_key(crafted, digest)
        with pytest.raises(ValidationError):
            keys.org_api_key_index(crafted)


def test_ledger_key_formats_match_contract() -> None:
    prefix = "acp:{org_1}"
    month = "2027-01"
    assert keys.org_budget_key("org_1", month) == f"{prefix}:budget:2027-01"
    assert (
        keys.tenant_budget_key("org_1", "acme", month)
        == f"{prefix}:t:acme:budget:2027-01"
    )
    assert (
        keys.run_budget_key("org_1", "acme", "run_1")
        == f"{prefix}:t:acme:run:run_1:budget"
    )
    assert keys.reservation_key("org_1", "res_1") == f"{prefix}:res:res_1"
    assert keys.reservation_expiry_key("org_1") == f"{prefix}:res-expiry"


def test_tenant_queue_scan_pattern() -> None:
    assert keys.tenant_queue_scan_pattern() == "acp:{*}:t:*:queue"
    assert keys.tenant_inflight_scan_pattern() == "acp:{*}:t:*:inflight"


def test_key_formats_match_contract() -> None:
    assert keys.run_key("org_1", "acme", "run_1") == "acp:{org_1}:t:acme:run:run_1"
    assert (
        keys.run_events_key("org_1", "acme", "run_1")
        == "acp:{org_1}:t:acme:run:run_1:events"
    )
    assert keys.tenant_queue_key("org_1", "acme") == "acp:{org_1}:t:acme:queue"
    assert keys.tenant_runs_key("org_1", "acme") == "acp:{org_1}:t:acme:runs"
    assert keys.tenant_inflight_key("org_1", "acme") == "acp:{org_1}:t:acme:inflight"
    assert keys.lease_key("org_1", "acme", "run_1") == "acp:{org_1}:t:acme:lease:run_1"
    assert keys.fence_key("org_1", "acme", "run_1") == "acp:{org_1}:t:acme:fence:run_1"
    assert (
        keys.checkpoint_key("org_1", "acme", "run_1")
        == "acp:{org_1}:t:acme:checkpoint:run_1"
    )
    assert (
        keys.quota_key("org_1", "acme", "2026-11-27-23")
        == "acp:{org_1}:t:acme:quota:2026-11-27-23"
    )
    assert (
        keys.idempotency_key("org_1", "acme", "abc123")
        == "acp:{org_1}:t:acme:idem:abc123"
    )


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "acme:evil",
        "acme/evil",
        "../other",
        "t:other:run:1",
        "acme *",
        "acme\n",
        "x" * 65,
    ],
)
def test_safe_id_rejects_prefix_escaping_values(bad_id: str) -> None:
    with pytest.raises(ValidationError):
        _SAFE_ADAPTER.validate_python(bad_id)


def test_crafted_tenant_id_cannot_produce_key_under_another_tenant_prefix() -> None:
    crafted_inputs = [
        "victim:run:hijack",
        "victim/..",
        "attacker:t:victim",
        "victim*",
    ]
    for crafted in crafted_inputs:
        for name, fn, arity in PUBLIC_KEY_FUNCTIONS:
            if arity == 0 or name in ORG_KEY_FUNCTIONS:
                continue
            args: list[Any] = ["org_1", crafted] + ["run_1"] * (arity - 2)
            with pytest.raises(ValidationError):
                fn(*args)
            if arity > 2:
                swapped: list[Any] = ["org_1", "attacker", crafted]
                with pytest.raises(ValidationError):
                    fn(*swapped)


def test_idempotency_key_accepts_sha256_hexdigest_and_rejects_composites() -> None:
    digest = "a" * 64
    assert (
        keys.idempotency_key("org_1", "acme", digest)
        == f"acp:{{org_1}}:t:acme:idem:{digest}"
    )

    with pytest.raises(ValidationError):
        keys.idempotency_key("org_1", "acme", "run_abc:3:http_get:deadbeef")

    with pytest.raises(ValidationError):
        keys.idempotency_key("org_1", "acme", f"run_abc_3_http_get_{digest}")
