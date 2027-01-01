"""Side-effecting workspace-scoped file writer tool."""

import copy
from pathlib import Path
from typing import ClassVar, Self

from contracts._types import ContractModel

from worker.tools.workspace import resolve_in_workspace, run_workspace


class WriteFileInput(ContractModel):
    path: str
    content: str


class WriteFileOutput(ContractModel):
    path: str
    bytes_written: int


class WriteFileTool:
    name: ClassVar[str] = "write_file"
    description: ClassVar[str] = (
        "Write UTF-8 text to a file inside this run's workspace."
    )
    InputModel: ClassVar[type[WriteFileInput]] = WriteFileInput
    OutputModel: ClassVar[type[WriteFileOutput]] = WriteFileOutput
    side_effecting: ClassVar[bool] = True

    def __init__(self, root: Path) -> None:
        self.root = root
        self._scope: tuple[str, str, str] | None = None

    def for_run(self, org_id: str, tenant_id: str, run_id: str) -> Self:
        """Return a copy of this tool confined to one run's folder."""
        bound = copy.copy(self)
        bound._scope = (org_id, tenant_id, run_id)
        return bound

    async def run(self, args: WriteFileInput) -> WriteFileOutput:
        if self._scope is None:
            raise RuntimeError("write_file must be bound to a run with for_run()")
        workspace = run_workspace(self.root, *self._scope)
        target = resolve_in_workspace(workspace, args.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        encoded = args.content.encode("utf-8")
        target.write_bytes(encoded)
        return WriteFileOutput(path=args.path, bytes_written=len(encoded))
