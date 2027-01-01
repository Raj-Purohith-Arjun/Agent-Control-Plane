import subprocess
import sys
from collections.abc import AsyncGenerator
from pathlib import Path

import fakeredis.aioredis
import httpx
import pytest
from contracts import RunState, RunStatus, Tool, ToolCall, keys
from pydantic import ValidationError
from worker.tool_runner import execute_tool
from worker.tools import CalculatorTool, HttpGetTool, WriteFileTool

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
async def fake_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        yield redis
    finally:
        await redis.aclose()


def test_tools_satisfy_protocol_and_side_effect_flags() -> None:
    calc = CalculatorTool()
    http = HttpGetTool(allowed_hosts=["example.com"])
    writer = WriteFileTool(Path("."))

    assert isinstance(calc, Tool)
    assert isinstance(http, Tool)
    assert isinstance(writer, Tool)
    assert calc.side_effecting is False
    assert http.side_effecting is False
    assert writer.side_effecting is True


async def test_calculator_math_and_rejections() -> None:
    calc = CalculatorTool()
    out = await calc.run(calc.InputModel(expression="(2 + 3) * 4 - 10 / 2"))
    assert out.result == 15.0

    with pytest.raises(ValidationError, match="extra_forbidden"):
        calc.InputModel.model_validate({"expression": "1+1", "hallucinated": True})

    with pytest.raises(ValueError, match="zero"):
        await calc.run(calc.InputModel(expression="1 / 0"))

    with pytest.raises(ValueError, match="unsupported"):
        await calc.run(calc.InputModel(expression="__import__('os').system('id')"))


async def test_http_get_allowlist_ssrf_and_redirects() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/"})
        return httpx.Response(200, text="hello from public api")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tool = HttpGetTool(
        allowed_hosts=["api.example.com"],
        http_client=client,
        resolver=lambda _host: ["93.184.216.34"],
    )

    ok_out = await tool.run(tool.InputModel(url="https://api.example.com/data"))
    assert ok_out.status_code == 200
    assert ok_out.body == "hello from public api"

    with pytest.raises(ValidationError, match="extra_forbidden"):
        tool.InputModel.model_validate({"url": "https://api.example.com", "extra": 1})

    for bad_url in [
        "https://evil.com/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1/admin",
        "http://10.0.0.1/internal",
        "file:///etc/passwd",
    ]:
        with pytest.raises(ValueError):
            await tool.run(tool.InputModel(url=bad_url))

    # Even an allowlisted host resolving to a private/link-local IP must be blocked
    ssrf_tool = HttpGetTool(
        allowed_hosts=["rebind.example.com"],
        http_client=client,
        resolver=lambda _host: ["169.254.169.254"],
    )
    with pytest.raises(ValueError, match="blocked"):
        await ssrf_tool.run(ssrf_tool.InputModel(url="https://rebind.example.com/"))

    with pytest.raises(ValueError, match="redirect"):
        await tool.run(tool.InputModel(url="https://api.example.com/redirect"))


async def test_write_file_sandbox_and_extra_forbid(tmp_path: Path) -> None:
    writer = WriteFileTool(tmp_path).for_run("org_1", "acme", "run_1")
    run_dir = tmp_path / "org_1" / "acme" / "run_1"
    out = await writer.run(writer.InputModel(path="notes/out.txt", content="ok"))
    assert out.bytes_written == 2
    assert (run_dir / "notes" / "out.txt").read_text(encoding="utf-8") == "ok"

    with pytest.raises(ValidationError, match="extra_forbidden"):
        writer.InputModel.model_validate(
            {"path": "a.txt", "content": "x", "mode": "0777"}
        )

    for bad_path in ["../escape.txt", "/etc/passwd", "a\x00b.txt", ""]:
        with pytest.raises(ValueError):
            await writer.run(writer.InputModel(path=bad_path, content="x"))


async def test_side_effecting_tool_idempotency_replay_and_key_uniqueness(
    fake_redis: fakeredis.aioredis.FakeRedis,
    tmp_path: Path,
) -> None:
    state = RunState(
        run_id="run_1", org_id="org_1", tenant_id="acme", status=RunStatus.RUNNING
    )
    await fake_redis.hset(  # type: ignore[misc]
        keys.run_key("org_1", "acme", "run_1"),
        mapping={"state": state.model_dump_json(), "version": "0"},
    )

    writer = WriteFileTool(tmp_path)
    tools = {writer.name: writer}
    run_dir = tmp_path / "org_1" / "acme" / "run_1"
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments={"path": "out.txt", "content": "first"},
    )

    r1 = await execute_tool(
        fake_redis,  # type: ignore[arg-type]
        tools,
        org_id="org_1",
        tenant_id="acme",
        run_id="run_1",
        step=1,
        call=call,
    )
    assert r1.ok is True
    assert (run_dir / "out.txt").read_text(encoding="utf-8") == "first"

    # Remove the file on disk and replay the exact same (run_id, step, tool, args):
    # idempotency cache must return cached ToolResult WITHOUT re-writing the file.
    (run_dir / "out.txt").unlink()
    r2 = await execute_tool(
        fake_redis,  # type: ignore[arg-type]
        tools,
        org_id="org_1",
        tenant_id="acme",
        run_id="run_1",
        step=1,
        call=call.model_copy(update={"id": "c1_replay"}),
    )
    assert r2.ok is True
    assert r2.output == r1.output
    assert not (run_dir / "out.txt").exists()

    # Different step DOES execute again
    r3 = await execute_tool(
        fake_redis,  # type: ignore[arg-type]
        tools,
        org_id="org_1",
        tenant_id="acme",
        run_id="run_1",
        step=2,
        call=call,
    )
    assert r3.ok is True
    assert (run_dir / "out.txt").read_text(encoding="utf-8") == "first"


def test_demo_script_runs_cleanly() -> None:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "demo.py")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "run.completed" in proc.stdout
