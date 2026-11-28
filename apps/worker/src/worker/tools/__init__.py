from collections.abc import Sequence
from pathlib import Path
from typing import Any

from contracts import Tool

from worker.tools.calculator import CalculatorInput, CalculatorOutput, CalculatorTool
from worker.tools.http_get import HttpGetInput, HttpGetOutput, HttpGetTool
from worker.tools.write_file import WriteFileInput, WriteFileOutput, WriteFileTool


def default_tools(
    workspace_root: Path,
    *,
    allowed_hosts: Sequence[str] = (),
) -> list[Tool[Any, Any]]:
    """Return the default S11 toolset scoped to workspace_root."""
    return [
        CalculatorTool(),
        HttpGetTool(allowed_hosts=allowed_hosts),
        WriteFileTool(workspace_root),
    ]


__all__ = [
    "CalculatorInput",
    "CalculatorOutput",
    "CalculatorTool",
    "HttpGetInput",
    "HttpGetOutput",
    "HttpGetTool",
    "WriteFileInput",
    "WriteFileOutput",
    "WriteFileTool",
    "default_tools",
]
