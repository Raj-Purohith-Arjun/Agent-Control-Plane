"""Guard: only worker/events.py may append to event streams via XADD."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
OWNER = ROOT / "apps" / "worker" / "src" / "worker" / "events.py"
# api/runs.py XADDs a run_id onto the tenant queue (KEYS[3]), not an event stream.
ALLOWLIST = {ROOT / "apps" / "api" / "src" / "api" / "runs.py"}
SOURCE_GLOBS = ("apps/*/src/**/*.py", "packages/*/src/**/*.py")


def test_only_worker_events_uses_xadd() -> None:
    """Fail if XADD appears in any non-test source file other than worker/events.py."""
    sources = [path for pattern in SOURCE_GLOBS for path in ROOT.glob(pattern)]
    assert OWNER in sources
    assert "XADD" in OWNER.read_text(encoding="utf-8")

    allowed = {OWNER, *ALLOWLIST}
    offenders = [
        str(path.relative_to(ROOT))
        for path in sources
        if path not in allowed and "XADD" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []
