"""Hardened, honestly scoped Docker sandbox runner for untrusted Python code."""

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar, Literal, cast
from uuid import uuid4

from contracts._types import ContractModel
from pydantic import PositiveFloat, PositiveInt

VALID_RUNTIMES: tuple[Literal["runc", "runsc"], ...] = ("runc", "runsc")
DEFAULT_IMAGE = "python:3.12-slim"

_DAEMON_ERROR_MARKERS = (
    "cannot connect to the docker daemon",
    "is the docker daemon running",
    "dockerdesktoplinuxengine",
    "permission denied while trying to connect",
    "no such file or directory",
)

ExecFn = Callable[..., Awaitable[Any]]


def validate_runtime(runtime: str) -> Literal["runc", "runsc"]:
    cleaned = runtime.strip().lower()
    if cleaned not in VALID_RUNTIMES:
        raise ValueError(
            f"SANDBOX_RUNTIME must be one of {', '.join(VALID_RUNTIMES)} "
            f"(got {runtime!r})"
        )
    return cast(Literal["runc", "runsc"], cleaned)


class SandboxConfig(ContractModel):
    runtime: Literal["runc", "runsc"] = "runc"
    image: str = DEFAULT_IMAGE
    timeout_s: PositiveFloat = 5.0
    max_output_bytes: PositiveInt = 16384
    memory: str = "256m"
    cpus: str = "0.5"
    pids_limit: PositiveInt = 64
    tmpfs_size: str = "16m"

    @classmethod
    def from_env(cls) -> "SandboxConfig":
        runtime = validate_runtime(os.getenv("SANDBOX_RUNTIME", "runc"))
        image = os.getenv("SANDBOX_IMAGE", DEFAULT_IMAGE).strip() or DEFAULT_IMAGE
        return cls(runtime=runtime, image=image)


class SandboxResult(ContractModel):
    ok: bool
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False
    timed_out: bool = False
    error: str | None = None


def build_docker_command(
    code: str,
    *,
    container_name: str,
    config: SandboxConfig,
) -> list[str]:
    return [
        "docker",
        "run",
        "--rm",
        "--name",
        container_name,
        "--runtime",
        config.runtime,
        "--network",
        "none",
        "--read-only",
        "--user",
        "65534:65534",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        str(config.pids_limit),
        "--memory",
        config.memory,
        "--cpus",
        config.cpus,
        "--tmpfs",
        f"/tmp:size={config.tmpfs_size},noexec",
        "-i",
        config.image,
        "python",
        "-c",
        code,
    ]


def _minimal_host_env() -> dict[str, str]:
    path = os.getenv("PATH", "")
    return {"PATH": path} if path else {}


async def _force_remove_container(container_name: str, exec_fn: ExecFn) -> None:
    try:
        proc = await exec_fn(
            "docker",
            "rm",
            "-f",
            container_name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=_minimal_host_env(),
        )
        await asyncio.wait_for(proc.communicate(), timeout=5.0)
    except (OSError, TimeoutError):
        return


def _cap_output(
    stdout_bytes: bytes, stderr_bytes: bytes, max_bytes: int
) -> tuple[str, str, bool]:
    total = len(stdout_bytes) + len(stderr_bytes)
    if total <= max_bytes:
        return (
            stdout_bytes.decode("utf-8", errors="replace"),
            stderr_bytes.decode("utf-8", errors="replace"),
            False,
        )
    out_slice = stdout_bytes[:max_bytes]
    rem = max(0, max_bytes - len(out_slice))
    err_slice = stderr_bytes[:rem]
    return (
        out_slice.decode("utf-8", errors="replace"),
        err_slice.decode("utf-8", errors="replace"),
        True,
    )


async def run_python_sandbox(
    code: str,
    *,
    config: SandboxConfig | None = None,
    exec_fn: ExecFn | None = None,
) -> SandboxResult:
    cfg = config or SandboxConfig.from_env()
    spawner: ExecFn = exec_fn or asyncio.create_subprocess_exec
    container_name = f"sbx_{uuid4().hex[:16]}"
    cmd = build_docker_command(code, container_name=container_name, config=cfg)

    try:
        proc = await spawner(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_minimal_host_env(),
        )
    except (FileNotFoundError, OSError) as exc:
        return SandboxResult(ok=False, error=f"sandbox unavailable: {exc}")

    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(), timeout=cfg.timeout_s
        )
    except TimeoutError:
        proc.kill()
        await proc.communicate()
        await _force_remove_container(container_name, spawner)
        return SandboxResult(
            ok=False,
            timed_out=True,
            error=f"sandbox timed out after {cfg.timeout_s}s",
        )

    stdout, stderr, truncated = _cap_output(stdout_b, stderr_b, cfg.max_output_bytes)
    rc = int(proc.returncode or 0)
    if rc == 0:
        return SandboxResult(
            ok=True,
            exit_code=0,
            stdout=stdout,
            stderr=stderr,
            truncated=truncated,
        )

    lower_err = stderr.lower()
    if any(marker in lower_err for marker in _DAEMON_ERROR_MARKERS):
        return SandboxResult(
            ok=False,
            exit_code=rc,
            stdout=stdout,
            stderr=stderr,
            truncated=truncated,
            error=f"sandbox unavailable: {stderr.strip() or 'docker daemon unreachable'}",
        )
    return SandboxResult(
        ok=False,
        exit_code=rc,
        stdout=stdout,
        stderr=stderr,
        truncated=truncated,
        error=stderr.strip() or f"sandbox exited with status {rc}",
    )


class SandboxPythonInput(ContractModel):
    code: str


class SandboxPythonOutput(ContractModel):
    stdout: str
    stderr: str
    exit_code: int
    truncated: bool = False


class SandboxPythonTool:
    name: ClassVar[str] = "sandbox_python"
    description: ClassVar[str] = (
        "Execute untrusted Python code inside an isolated throwaway container."
    )
    InputModel: ClassVar[type[SandboxPythonInput]] = SandboxPythonInput
    OutputModel: ClassVar[type[SandboxPythonOutput]] = SandboxPythonOutput
    side_effecting: ClassVar[bool] = False

    def __init__(
        self,
        *,
        config: SandboxConfig | None = None,
        exec_fn: ExecFn | None = None,
    ) -> None:
        self._config = config
        self._exec_fn = exec_fn

    async def run(self, args: SandboxPythonInput) -> SandboxPythonOutput:
        result = await run_python_sandbox(
            args.code, config=self._config, exec_fn=self._exec_fn
        )
        if not result.ok:
            raise RuntimeError(result.error or "sandbox execution failed")
        return SandboxPythonOutput(
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.exit_code or 0,
            truncated=result.truncated,
        )
