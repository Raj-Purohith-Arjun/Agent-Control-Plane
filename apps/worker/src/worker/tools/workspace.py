"""Per-run workspace folders for tools that touch the filesystem."""

import os
from pathlib import Path

from contracts._types import SafeId
from pydantic import TypeAdapter

_SAFE_ID: TypeAdapter[str] = TypeAdapter(SafeId)


def run_workspace(root: Path, org_id: str, tenant_id: str, run_id: str) -> Path:
    """Create on first use and return <root>/<org_id>/<tenant_id>/<run_id>/."""
    current = root.resolve()
    current.mkdir(parents=True, exist_ok=True)
    for part in (org_id, tenant_id, run_id):
        parent, current = current, current / _SAFE_ID.validate_python(part)
        current.mkdir(exist_ok=True)
        # A symlink here, or a case-insensitive disk matching "Acme" to "acme",
        # would hand this run another run's folder.
        if current.is_symlink() or part not in os.listdir(parent):
            raise ValueError(f"path escapes workspace: {part!r} is not its own folder")
    return current


def resolve_in_workspace(workspace: Path, rel_path: str) -> Path:
    """Resolve rel_path, following symlinks, and require it to stay in workspace."""
    if not rel_path or "\x00" in rel_path:
        raise ValueError("invalid file path")
    candidate = Path(rel_path)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"path escapes workspace: {rel_path!r}")
    resolved = (workspace / candidate).resolve()
    if not resolved.is_relative_to(workspace):
        raise ValueError(f"path escapes workspace: {rel_path!r}")
    return resolved
