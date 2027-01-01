import asyncio
import functools
import subprocess
from collections.abc import AsyncGenerator

import fakeredis.aioredis
import pytest
from contracts import RunState, RunStatus, Tool, ToolCall, keys
from sandbox import (
    SandboxConfig,
    SandboxPythonTool,
    build_docker_command,
    run_python_sandbox,
    validate_runtime,
)
from worker.events import WorkerEventStore
from worker.llm import LLMResponse, ScriptedLLM, StopReason, Usage
from worker.loop import AgentRunner
from worker.tool_runner import execute_tool


@functools.lru_cache(maxsize=1)
def docker_available() -> bool:
    try:
        proc = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.fixture
async def fake_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        yield redis
    finally:
        await redis.aclose()


def test_command_builder_and_runtime_validation() -> None:
    assert validate_runtime("runc") == "runc"
    assert validate_runtime("runsc") == "runsc"
    with pytest.raises(ValueError, match="SANDBOX_RUNTIME"):
        validate_runtime("kata")

    cfg = SandboxConfig(runtime="runsc")
    cmd = build_docker_command("print(1)", container_name="sbx_1", config=cfg)
    joined = " ".join(cmd)
    for flag in (
        "--rm",
        "--name sbx_1",
        "--runtime runsc",
        "--network none",
        "--read-only",
        "--user 65534:65534",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--pids-limit 64",
        "--memory 256m",
        "--cpus 0.5",
        "--tmpfs /tmp:size=16m,noexec",
    ):
        assert flag in joined


async def test_sandbox_never_passes_secrets_and_degrades_gracefully(
    fake_redis: fakeredis.aioredis.FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    monkeypatch.setenv("JWT_SECRET", "jwt-secret")
    seen_envs: list[dict[str, str] | None] = []

    async def missing_docker(*_args: object, **kwargs: object) -> object:
        seen_envs.append(kwargs.get("env"))  # type: ignore[arg-type]
        raise FileNotFoundError("docker not found")

    res = await run_python_sandbox("print(1)", exec_fn=missing_docker)
    assert res.ok is False
    assert res.error is not None
    assert "sandbox unavailable" in res.error
    assert seen_envs[0] is not None
    assert "OPENAI_API_KEY" not in seen_envs[0]
    assert "JWT_SECRET" not in seen_envs[0]

    # ToolResult(ok=False) via execute_tool
    tool = SandboxPythonTool(exec_fn=missing_docker)
    assert isinstance(tool, Tool)
    tr = await execute_tool(
        fake_redis,  # type: ignore[arg-type]
        {tool.name: tool},
        org_id="org_1",
        tenant_id="acme",
        run_id="run_1",
        step=1,
        call=ToolCall(id="c1", name="sandbox_python", arguments={"code": "print(1)"}),
    )
    assert tr.ok is False
    assert tr.error is not None
    assert "sandbox unavailable" in tr.error

    # Full AgentRunner run still completes with RunStatus.SUCCEEDED
    state = RunState(run_id="run_1", org_id="org_1", tenant_id="acme")
    await fake_redis.hset(  # type: ignore[misc]
        keys.run_key("org_1", "acme", "run_1"),
        mapping={"state": state.model_dump_json(), "version": "0"},
    )
    await WorkerEventStore(fake_redis).append_event(
        "org_1", "acme", "run_1", "run.queued"
    )  # type: ignore[arg-type]

    llm = ScriptedLLM(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="sandbox_python",
                        arguments={"code": "print(1)"},
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
                usage=Usage(input_tokens=5, output_tokens=5),
                model="scripted",
            ),
            LLMResponse(
                text="Sandbox was unavailable; handled gracefully.",
                stop_reason=StopReason.END_TURN,
                usage=Usage(input_tokens=6, output_tokens=4),
                model="scripted",
            ),
        ]
    )
    runner = AgentRunner(fake_redis, llm=llm, tools=[tool])  # type: ignore[arg-type]
    final = await runner.run(
        "org_1", "acme", "run_1", worker_id="w1", prompt="run code"
    )
    assert final.status is RunStatus.SUCCEEDED
    events = await WorkerEventStore(fake_redis).list_events("org_1", "acme", "run_1")  # type: ignore[arg-type]
    assert "tool.error" in [e.type for e in events]


async def test_sandbox_timeout_kills_and_force_removes_container() -> None:
    calls: list[tuple[str, ...]] = []

    class HangingProc:
        def __init__(self) -> None:
            self.returncode = -9
            self.killed = False

        def kill(self) -> None:
            self.killed = True

        async def communicate(self) -> tuple[bytes, bytes]:
            if not self.killed:
                await asyncio.sleep(1.0)
            return (b"", b"")

    class RmProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return (b"", b"")

    hanging = HangingProc()

    async def fake_exec(*args: str, **_kwargs: object) -> object:
        calls.append(args)
        if args[:2] == ("docker", "rm"):
            return RmProc()
        return hanging

    res = await run_python_sandbox(
        "while True: pass",
        config=SandboxConfig(timeout_s=0.05),
        exec_fn=fake_exec,
    )
    assert res.ok is False
    assert res.timed_out is True
    assert hanging.killed is True
    run_cmd = calls[0]
    container_name = run_cmd[run_cmd.index("--name") + 1]
    assert ("docker", "rm", "-f", container_name) in calls


async def test_sandbox_output_cap_truncates_stdout_and_stderr() -> None:
    class OutputProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return (b"a" * 100, b"b" * 100)

    async def fake_exec(*_args: str, **_kwargs: object) -> object:
        return OutputProc()

    res = await run_python_sandbox(
        "print('a' * 100)",
        config=SandboxConfig(max_output_bytes=120),
        exec_fn=fake_exec,
    )
    assert res.ok is True
    assert res.truncated is True
    total_bytes = len(res.stdout.encode("utf-8")) + len(res.stderr.encode("utf-8"))
    assert total_bytes <= 120


@pytest.mark.skipif(not docker_available(), reason="Docker daemon not available")
async def test_live_docker_network_denied() -> None:
    res = await run_python_sandbox(
        "import socket; socket.create_connection(('1.1.1.1', 80), timeout=2)"
    )
    assert res.ok is False
    assert res.exit_code != 0


@pytest.mark.skipif(not docker_available(), reason="Docker daemon not available")
async def test_live_docker_root_fs_read_only() -> None:
    res = await run_python_sandbox("open('/root_escape.txt', 'w').write('x')")
    assert res.ok is False
    assert res.exit_code != 0


@pytest.mark.skipif(not docker_available(), reason="Docker daemon not available")
async def test_live_docker_fork_bomb_blocked_by_pids_limit() -> None:
    res = await run_python_sandbox(
        "import os\nfor _ in range(200):\n    os.fork()",
        config=SandboxConfig(timeout_s=5.0),
    )
    assert res.ok is False


@pytest.mark.skipif(not docker_available(), reason="Docker daemon not available")
async def test_live_docker_infinite_loop_killed_by_timeout() -> None:
    res = await run_python_sandbox(
        "while True:\n    pass",
        config=SandboxConfig(timeout_s=1.0),
    )
    assert res.ok is False
    assert res.timed_out is True


@pytest.mark.skipif(not docker_available(), reason="Docker daemon not available")
async def test_live_docker_output_truncated() -> None:
    res = await run_python_sandbox(
        "print('x' * 4096)",
        config=SandboxConfig(max_output_bytes=256),
    )
    assert res.ok is True
    assert res.truncated is True
    assert len(res.stdout.encode("utf-8")) <= 256
