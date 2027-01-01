"""Guard: worker/events.py is the only implementation of event append."""

from collections.abc import Mapping
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
OWNER = "apps/worker/src/worker/events.py"
# These append a run_id to the tenant queue, not an event to an event stream.
QUEUE_XADDS = {
    "apps/api/src/api/runs.py": 1,
    "apps/worker/src/worker/recovery.py": 1,
}
_SKIPPED_DIRS = {"tests", "node_modules", ".venv", "__pycache__"}


def _sources() -> dict[str, str]:
    """Every non-test Python file under apps/ and packages/, by repo path."""
    return {
        path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
        for top in ("apps", "packages")
        for path in (ROOT / top).rglob("*.py")
        if _SKIPPED_DIRS.isdisjoint(path.relative_to(ROOT).parts)
    }


# Redis command names are case-insensitive, so both checks are too.
def _lua_offenders(sources: Mapping[str, str]) -> dict[str, int]:
    return {
        name: count
        for name, text in sources.items()
        if name != OWNER
        and (count := text.upper().count("XADD")) > QUEUE_XADDS.get(name, 0)
    }


def _client_offenders(sources: Mapping[str, str]) -> list[str]:
    return [
        name
        for name, text in sources.items()
        if name != OWNER and ".xadd(" in text.lower()
    ]


def test_only_worker_events_appends_with_lua_xadd() -> None:
    sources = _sources()
    # Proves the scan sees the real append and the files it makes exceptions for.
    assert "XADD" in sources[OWNER]
    assert QUEUE_XADDS.keys() <= sources.keys()
    assert _lua_offenders(sources) == {}


def test_no_other_source_calls_client_xadd() -> None:
    sources = _sources()
    assert OWNER in sources
    assert _client_offenders(sources) == []


@pytest.mark.parametrize("name", sorted(QUEUE_XADDS))
def test_guard_flags_a_second_xadd_in_queue_files(name: str) -> None:
    sources = _sources()
    sources[name] += "\nredis.call('XADD', KEYS[1], '*')\n"
    assert _lua_offenders(sources)[name] == 2


def test_guard_flags_lowercase_lua_xadd() -> None:
    name = "apps/api/src/api/events.py"
    sources = _sources()
    sources[name] += "\nredis.call('xadd', KEYS[1], '*')\n"
    assert _lua_offenders(sources) == {name: 1}


def test_guard_flags_client_xadd_outside_owner() -> None:
    name = "apps/api/src/api/runs.py"
    sources = _sources()
    sources[name] += "\nawait redis.xadd(key, fields)\n"
    assert _client_offenders(sources) == [name]
