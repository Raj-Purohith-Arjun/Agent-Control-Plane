"""Hard rule (AGENTS.md): only keys.py builds Redis keys, all under `acp:{<org_id>}:`."""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
OWNER = ROOT / "packages" / "contracts" / "src" / "contracts" / "keys.py"
PYTHON_GLOBS = ("apps/*/src/**/*.py", "packages/*/src/**/*.py")
WEB_GLOBS = (
    "apps/web/*.ts",
    "apps/web/*.mjs",
    *(
        f"apps/web/{folder}/**/*.{ext}"
        for folder in ("app", "components", "lib", "scripts")
        for ext in ("ts", "tsx", "js", "mjs")
    ),
)
# A key literal at the start of a string, or quoted inside one (e.g. in Lua). The
# old `t:` prefix is still caught: such a key would have no organization.
_PYTHON_KEY = re.compile(r"""^(?:acp|t):|["'](?:acp|t):""")
_WEB_KEY = re.compile(r"""["'`](?:acp|t):""")


def _python_violations(source: str) -> list[str]:
    """Return string literals that start a tenant key, including f-strings."""
    tree = ast.parse(source)
    # Only the first piece of an f-string can start a key.
    later_parts = {
        id(part)
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr)
        for part in node.values[1:]
    }
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or id(node) in later_parts:
            continue
        value = node.value
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        if isinstance(value, str) and _PYTHON_KEY.search(value):
            found.append(f"line {node.lineno}: {value[:40]!r}")
    return found


def _sources(patterns: tuple[str, ...]) -> list[Path]:
    return [path for pattern in patterns for path in ROOT.glob(pattern)]


def test_only_keys_module_builds_tenant_key_literals() -> None:
    sources = _sources(PYTHON_GLOBS)
    assert OWNER in sources
    # Proves the scanner recognises the real key builders.
    assert _python_violations(OWNER.read_text(encoding="utf-8"))
    offenders = {
        str(path.relative_to(ROOT)): found
        for path in sources
        if path != OWNER
        and (found := _python_violations(path.read_text(encoding="utf-8")))
    }
    assert offenders == {}


def test_every_key_literal_in_keys_module_starts_with_acp() -> None:
    found = _python_violations(OWNER.read_text(encoding="utf-8"))
    assert [v for v in found if not re.match(r"line \d+: ['\"]acp:\{", v)] == []


def test_web_sources_build_no_tenant_key_literals() -> None:
    sources = _sources(WEB_GLOBS)
    assert sources
    offenders = [
        str(path.relative_to(ROOT))
        for path in sources
        if _WEB_KEY.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


@pytest.mark.parametrize(
    "source",
    [
        'key = "acp:{demo}:t:acme:run:1"',
        'key = f"acp:{{{org_id}}}:t:{tenant_id}:run:{run_id}"',
        'key = "acp:{" + org_id + "}:t:" + tenant_id',
        'key = "acp:{{{}}}:t:{}:queue".format(org_id, tenant_id)',
        'key = b"acp:{demo}:t:acme:queue"',
        "script = \"return redis.call('GET', 'acp:{' .. ARGV[1])\"",
        'key = "t:acme:run:1"',
        'key = f"t:{tenant_id}:run:{run_id}"',
        'key = "t:" + tenant_id',
        'key = "t:{}:queue".format(tenant_id)',
        'key = b"t:acme:queue"',
        "script = \"return redis.call('GET', 't:' .. ARGV[1])\"",
    ],
)
def test_guard_flags_inline_key_literals(source: str) -> None:
    assert _python_violations(source)


@pytest.mark.parametrize(
    "source",
    [
        "key = keys.run_key(tenant_id, run_id)",
        '"""Appends to t:{tenant}:run:{run_id}:events."""',
        '"""Appends to acp:{<org_id>}:t:<tenant_id>:run:<run_id>:events."""',
        'message = f"{count}t: not a key"',
        'label = "result: ok"',
    ],
)
def test_guard_ignores_ordinary_strings(source: str) -> None:
    assert _python_violations(source) == []
