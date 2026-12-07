import ast
from pathlib import Path

import pytest
from contracts import GENESIS_HASH, canonical_json, compute_event_hash

ROOT = Path(__file__).resolve().parents[3]
OWNER = ROOT / "packages" / "contracts" / "src" / "contracts" / "event_hash.py"
CANONICAL_JSON_ALLOWLIST: dict[Path, str] = {
    # Pretty-prints JSON Schema files with indent=2, not compact canonical JSON.
    ROOT / "packages" / "contracts" / "src" / "contracts" / "export_schemas.py": (
        "pretty-prints JSON Schema files"
    ),
}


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


def _canonical_json_violations(source: str) -> list[str]:
    """Find duplicate canonical_json definitions or sorted json.dumps calls."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if "canonical_json" in node.name:
                found.append(f"defines {node.name}")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "dumps"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "json"
            and any(
                kw.arg == "sort_keys"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is True
                for kw in node.keywords
            )
        ):
            found.append("calls json.dumps with sort_keys=True")
    return found


def test_wire_format_golden_value() -> None:
    # These literals pin the on-disk event-hash format: changing them
    # invalidates every event hash already stored in Redis and must be
    # treated as a breaking change.
    payload = {"z": 1, "a": {"y": True, "x": "ok"}}
    canonical = '{"a":{"x":"ok","y":true},"z":1}'
    assert canonical_json(payload) == canonical
    assert (
        compute_event_hash(
            seq=1,
            event_type="run.started",
            canonical_payload=canonical,
            prev_hash=GENESIS_HASH,
        )
        == "5b52aa8816c0e8b3219cee0be9a230d667d1775742df4209422c945ae7b496d5"
    )


def test_only_contracts_serializes_canonical_json() -> None:
    sources = [
        path
        for pattern in ("apps/*/src/**/*.py", "packages/*/src/**/*.py", "scripts/*.py")
        for path in ROOT.glob(pattern)
    ]
    assert OWNER in sources
    excluded = {OWNER, *CANONICAL_JSON_ALLOWLIST}
    offenders = {
        str(path.relative_to(ROOT)): found
        for path in sources
        if path not in excluded
        and (found := _canonical_json_violations(path.read_text(encoding="utf-8")))
    }
    assert offenders == {}


@pytest.mark.parametrize(
    "source",
    [
        "def canonical_json(data): ...",
        "json.dumps(payload, sort_keys=True)",
        'json.dumps(payload, sort_keys=True, separators=(",", ":"))',
    ],
)
def test_canonical_guard_flags_duplicates(source: str) -> None:
    assert _canonical_json_violations(source)
