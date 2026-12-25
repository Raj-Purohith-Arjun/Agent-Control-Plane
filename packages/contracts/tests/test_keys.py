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
    if not name.startswith("_") and fn.__module__ == keys.__name__
]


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
    }


@pytest.mark.parametrize("tenant_id", _generate_safe_ids())
def test_every_public_key_function_prefixes_with_tenant_id(tenant_id: str) -> None:
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tenant_id)
    secondary = _generate_safe_ids(seed=99, count=5)[0]
    for name, fn, arity in PUBLIC_KEY_FUNCTIONS:
        if arity == 0:
            continue
        args = [tenant_id] + [secondary] * (arity - 1)
        built = fn(*args)
        assert built.startswith(f"t:{tenant_id}:"), (
            f"{name} returned {built!r}, expected prefix t:{tenant_id}:"
        )


def test_tenant_queue_scan_pattern() -> None:
    assert keys.tenant_queue_scan_pattern() == "t:*:queue"
    assert keys.tenant_inflight_scan_pattern() == "t:*:inflight"


def test_key_formats_match_contract() -> None:
    assert keys.run_key("acme", "run_1") == "t:acme:run:run_1"
    assert keys.run_events_key("acme", "run_1") == "t:acme:run:run_1:events"
    assert keys.tenant_queue_key("acme") == "t:acme:queue"
    assert keys.tenant_runs_key("acme") == "t:acme:runs"
    assert keys.tenant_inflight_key("acme") == "t:acme:inflight"
    assert keys.lease_key("acme", "run_1") == "t:acme:lease:run_1"
    assert keys.fence_key("acme", "run_1") == "t:acme:fence:run_1"
    assert keys.checkpoint_key("acme", "run_1") == "t:acme:checkpoint:run_1"
    assert keys.quota_key("acme", "2026-11-27-23") == "t:acme:quota:2026-11-27-23"
    assert keys.idempotency_key("acme", "abc123") == "t:acme:idem:abc123"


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
        for _, fn, arity in PUBLIC_KEY_FUNCTIONS:
            if arity == 0:
                continue
            args: list[Any] = [crafted] + ["run_1"] * (arity - 1)
            with pytest.raises(ValidationError):
                fn(*args)
            if arity > 1:
                swapped: list[Any] = ["attacker", crafted]
                with pytest.raises(ValidationError):
                    fn(*swapped)


def test_idempotency_key_accepts_sha256_hexdigest_and_rejects_composites() -> None:
    digest = "a" * 64
    assert keys.idempotency_key("acme", digest) == f"t:acme:idem:{digest}"

    with pytest.raises(ValidationError):
        keys.idempotency_key("acme", "run_abc:3:http_get:deadbeef")

    with pytest.raises(ValidationError):
        keys.idempotency_key("acme", f"run_abc_3_http_get_{digest}")
