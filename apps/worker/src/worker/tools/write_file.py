"""Side-effecting workspace-scoped file writer tool."""

from pathlib import Path
from typing import ClassVar

from contracts._types import ContractModel


class WriteFileInput(ContractModel):
    path: str
    content: str


class WriteFileOutput(ContractModel):
    path: str
    bytes_written: int


class WriteFileTool:
    name: ClassVar[str] = "write_file"
    description: ClassVar[str] = "Write UTF-8 text to a file inside the workspace root."
    InputModel: ClassVar[type[WriteFileInput]] = WriteFileInput
    OutputModel: ClassVar[type[WriteFileOutput]] = WriteFileOutput
    side_effecting: ClassVar[bool] = True

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def _resolve_safe_path(self, rel_path: str) -> Path:
        if not rel_path or "\x00" in rel_path:
            raise ValueError("invalid file path")
        candidate = Path(rel_path)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise ValueError(f"path escapes workspace root: {rel_path!r}")
        resolved = (self.root / candidate).resolve()
        try:
            resolved.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"path escapes workspace root: {rel_path!r}") from exc
        return resolved

    async def run(self, args: WriteFileInput) -> WriteFileOutput:
        target = self._resolve_safe_path(args.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        encoded = args.content.encode("utf-8")
        target.write_bytes(encoded)
        return WriteFileOutput(path=args.path, bytes_written=len(encoded))
