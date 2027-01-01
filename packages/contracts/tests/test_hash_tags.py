"""Every key carries its organization as the Redis Cluster hash tag (ADR 0006)."""

import binascii
import inspect
import re
from collections.abc import Callable

import pytest
from contracts import keys
from pydantic import ValidationError

ORG_IDS = ["a", "demo", "org_01", "t-99", "t", "acp", "-", "_", "Z" * 64]
# These belong to an organization and to no customer.
ORG_BUILDERS = {
    "org_api_key",
    "org_api_key_index",
    "org_budget_key",
    "reservation_key",
    "reservation_expiry_key",
}
LEDGER_BUILDERS = {
    "org_budget_key",
    "tenant_budget_key",
    "run_budget_key",
    "reservation_key",
    "reservation_expiry_key",
}
BUILDERS: dict[str, Callable[..., str]] = {
    name: fn
    for name, fn in inspect.getmembers(keys, inspect.isfunction)
    if not name.startswith("_")
    and fn.__module__ == keys.__name__
    and inspect.signature(fn).parameters
    and inspect.signature(fn).return_annotation is str
}


def _build_all(org_id: str, tenant_id: str, other: str) -> dict[str, str]:
    """Call every key builder for one organization."""
    built: dict[str, str] = {}
    for name, fn in BUILDERS.items():
        params = list(inspect.signature(fn).parameters)
        scope = [org_id] if name in ORG_BUILDERS else [org_id, tenant_id]
        expected = ["org_id", "tenant_id"][: len(scope)]
        assert params[: len(scope)] == expected, f"{name} takes {params}"
        assert name not in ORG_BUILDERS or "tenant_id" not in params
        built[name] = fn(*scope, *[other] * (len(params) - len(scope)))
    return built


def _cluster_slot(key: str) -> int:
    """The slot from the Redis Cluster spec: CRC16 of the hash tag, or of the key."""
    start = key.find("{")
    end = key.find("}", start + 1)
    hashed = key[start + 1 : end] if start != -1 and end > start + 1 else key
    return binascii.crc_hqx(hashed.encode(), 0) % 16384


def test_cluster_slot_matches_the_redis_cluster_spec() -> None:
    assert binascii.crc_hqx(b"123456789", 0) == 0x31C3
    assert _cluster_slot("foo") == 12182
    assert _cluster_slot("a{foo}b{bar}") == 12182


@pytest.mark.parametrize("org_id", ORG_IDS)
def test_every_key_has_exactly_one_hash_tag_naming_its_org(org_id: str) -> None:
    for name, key in _build_all(org_id, "acme", "run_1").items():
        assert re.findall(r"\{[^{}]*\}", key) == [f"{{{org_id}}}"], name
        assert (key.count("{"), key.count("}")) == (1, 1), name


@pytest.mark.parametrize("org_id", ORG_IDS)
def test_all_keys_of_one_org_share_a_cluster_slot(org_id: str) -> None:
    expected = binascii.crc_hqx(org_id.encode(), 0) % 16384
    slots = {
        name: _cluster_slot(key)
        for tenant_id, other in [("acme", "run_1"), ("globex", "b" * 64)]
        for name, key in _build_all(org_id, tenant_id, other).items()
    }
    assert slots == dict.fromkeys(BUILDERS, expected)


def test_the_five_ledger_keys_share_the_org_hash_tag() -> None:
    # One script takes all five, so Redis Cluster needs them in one slot (ADR 0008).
    built = _build_all("north", "acme", "x1")
    assert set(built) >= LEDGER_BUILDERS
    ledger = {built[name] for name in LEDGER_BUILDERS}
    assert len(ledger) == 5
    assert all(key.startswith("acp:{north}:") for key in ledger)
    assert len({_cluster_slot(key) for key in ledger}) == 1


def test_same_tenant_and_run_in_two_orgs_never_share_a_key() -> None:
    north = _build_all("north", "acme", "run_1")
    south = _build_all("south", "acme", "run_1")
    assert set(north.values()).isdisjoint(south.values())


@pytest.mark.parametrize("bad_org", ["", "a}", "{a", "a}:t:x:{b", "a:b", "a*", "a\n"])
def test_org_id_cannot_break_out_of_the_hash_tag(bad_org: str) -> None:
    for fn in BUILDERS.values():
        rest = ["run_1"] * (len(inspect.signature(fn).parameters) - 1)
        with pytest.raises(ValidationError, match="string_pattern_mismatch"):
            fn(bad_org, *rest)
