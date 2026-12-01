import ast
from pathlib import Path

import pytest
from contracts import GENESIS_HASH, compute_event_hash

ROOT = Path(__file__).resolve().parents[3]
OWNER = ROOT / "packages" / "contracts" / "src" / "contracts" / "event_hash.py"


def _violations(source: str) -> list[str]:
    """Find definitions that would amount to a second event-hash implementation."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
            names |= {a.arg for a in ast.walk(node) if isinstance(a, ast.arg)}
            if "event_hash" in node.name:
                found.append(f"defines {node.name}")
            elif {"hashlib", "prev_hash"} <= names:
                found.append(f"{node.name} hashes prev_hash")
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "GENESIS_HASH" for t in targets):
                found.append("assigns GENESIS_HASH")
    return found


def test_hash_format_is_pinned() -> None:
    # Changing the format would invalidate every recorded event stream.
    assert GENESIS_HASH == "0" * 64
    assert compute_event_hash(1, "run.queued", "{}", GENESIS_HASH) == (
        "d48113831e2c01bf408eae4f5a7b807142856ea157dc13f8f83a1f02fcd4c8f0"
    )


def test_only_contracts_defines_the_event_hash() -> None:
    sources = [
        path
        for pattern in ("apps/*/src/**/*.py", "packages/*/src/**/*.py", "scripts/*.py")
        for path in ROOT.glob(pattern)
    ]
    assert OWNER in sources
    offenders = {
        str(path.relative_to(ROOT)): found
        for path in sources
        if path != OWNER and (found := _violations(path.read_text(encoding="utf-8")))
    }
    assert offenders == {}


@pytest.mark.parametrize(
    "source",
    [
        "def _compute_event_hash(seq): ...",
        "GENESIS_HASH = '0' * 64",
        "def link(prev_hash):\n    return hashlib.sha256(prev_hash.encode())",
    ],
)
def test_guard_flags_a_second_definition(source: str) -> None:
    assert _violations(source)
