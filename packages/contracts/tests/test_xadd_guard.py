"""Guard: only worker/events.py may append to event streams via XADD/.xadd."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
OWNER = ROOT / "apps" / "worker" / "src" / "worker" / "events.py"
RUNS = ROOT / "apps" / "api" / "src" / "api" / "runs.py"
# api/runs.py XADDs a run_id onto the tenant queue (KEYS[3]), not an event stream.
ALLOWLIST = {RUNS: 1}
SOURCE_GLOBS = ("apps/*/src/**/*.py", "packages/*/src/**/*.py")


def test_only_worker_events_uses_xadd() -> None:
    """Fail if XADD appears outside worker/events.py (beyond runs.py's single queue XADD)."""
    sources = [path for pattern in SOURCE_GLOBS for path in ROOT.glob(pattern)]
    assert OWNER in sources
    assert "XADD" in OWNER.read_text(encoding="utf-8")

    offenders: dict[str, int] = {}
    for path in sources:
        if path == OWNER:
            continue
        count = path.read_text(encoding="utf-8").count("XADD")
        max_allowed = ALLOWLIST.get(path, 0)
        if count > max_allowed:
            offenders[str(path.relative_to(ROOT))] = count
    assert offenders == {}


def test_no_non_owner_calls_redis_xadd() -> None:
    """Fail if .xadd( appears in any non-test source file other than worker/events.py."""
    sources = [path for pattern in SOURCE_GLOBS for path in ROOT.glob(pattern)]
    assert OWNER in sources

    offenders = [
        str(path.relative_to(ROOT))
        for path in sources
        if path != OWNER and ".xadd(" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []
