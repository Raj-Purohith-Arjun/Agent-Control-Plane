"""Filesystem tools stay inside <root>/<org_id>/<tenant_id>/<run_id>/."""

from collections.abc import AsyncGenerator
from pathlib import Path

import fakeredis.aioredis
import pytest
from contracts import ToolCall, ToolResult
from worker.tool_runner import execute_tool
from worker.tools import WriteFileTool


@pytest.fixture
async def fake_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        yield redis
    finally:
        await redis.aclose()


async def _write(
    redis: fakeredis.aioredis.FakeRedis,
    root: Path,
    org_id: str,
    tenant_id: str,
    run_id: str,
    path: str,
    content: str,
) -> ToolResult:
    writer = WriteFileTool(root)
    return await execute_tool(
        redis,  # type: ignore[arg-type]
        {writer.name: writer},
        org_id=org_id,
        tenant_id=tenant_id,
        run_id=run_id,
        step=1,
        call=ToolCall(
            id="c1", name="write_file", arguments={"path": path, "content": content}
        ),
    )


async def test_same_path_is_separate_per_org_tenant_and_run(
    fake_redis: fakeredis.aioredis.FakeRedis, tmp_path: Path
) -> None:
    scopes = [
        ("org_a", "acme", "run_1"),
        ("org_b", "acme", "run_1"),
        ("org_a", "globex", "run_1"),
        ("org_a", "acme", "run_2"),
    ]
    for scope in scopes:
        content = "/".join(scope)
        result = await _write(fake_redis, tmp_path, *scope, "notes/out.txt", content)
        assert result.ok, result.error

    for org_id, tenant_id, run_id in scopes:
        written = tmp_path / org_id / tenant_id / run_id / "notes" / "out.txt"
        assert written.read_text(encoding="utf-8") == f"{org_id}/{tenant_id}/{run_id}"
    assert len(list(tmp_path.rglob("out.txt"))) == len(scopes)


async def test_ids_differing_only_in_case_never_share_a_file(
    fake_redis: fakeredis.aioredis.FakeRedis, tmp_path: Path
) -> None:
    """Case-sensitive disks keep both files; others must refuse the second."""
    first = await _write(fake_redis, tmp_path, "org", "acme", "run_1", "o.txt", "low")
    assert first.ok, first.error
    second = await _write(fake_redis, tmp_path, "org", "ACME", "run_1", "o.txt", "up")

    mine = tmp_path / "org" / "acme" / "run_1" / "o.txt"
    assert mine.read_text(encoding="utf-8") == "low"
    if second.ok:
        theirs = tmp_path / "org" / "ACME" / "run_1" / "o.txt"
        assert theirs.read_text(encoding="utf-8") == "up"


@pytest.mark.parametrize("bad_path", ["../x", "a/../../x", "/etc/x"])
async def test_traversal_and_absolute_paths_are_rejected(
    fake_redis: fakeredis.aioredis.FakeRedis, tmp_path: Path, bad_path: str
) -> None:
    root = tmp_path / "ws"
    result = await _write(fake_redis, root, "org", "acme", "run_1", bad_path, "x")
    assert not result.ok
    assert "escapes workspace" in (result.error or "")
    assert not list(tmp_path.rglob("x"))


@pytest.mark.parametrize("destination", ["outside", "other_tenant"])
@pytest.mark.parametrize("link_is_file", [False, True])
async def test_symlink_leaving_the_run_folder_is_rejected(
    fake_redis: fakeredis.aioredis.FakeRedis,
    tmp_path: Path,
    destination: str,
    link_is_file: bool,
) -> None:
    root = tmp_path / "ws"
    victim_dir = {
        "outside": tmp_path / "outside",
        "other_tenant": root / "org" / "globex" / "run_1",
    }[destination]
    victim_dir.mkdir(parents=True)
    victim = victim_dir / "v.txt"
    victim.write_text("original", encoding="utf-8")
    run_dir = root / "org" / "acme" / "run_1"
    run_dir.mkdir(parents=True)
    (run_dir / "link").symlink_to(victim if link_is_file else victim_dir)

    path = "link" if link_is_file else "link/v.txt"
    result = await _write(fake_redis, root, "org", "acme", "run_1", path, "evil")

    assert not result.ok
    assert "escapes workspace" in (result.error or "")
    assert victim.read_text(encoding="utf-8") == "original"


async def test_symlinked_run_folder_is_rejected(
    fake_redis: fakeredis.aioredis.FakeRedis, tmp_path: Path
) -> None:
    victim_dir = tmp_path / "org" / "globex" / "run_1"
    victim_dir.mkdir(parents=True)
    (tmp_path / "org" / "acme").mkdir()
    (tmp_path / "org" / "acme" / "run_1").symlink_to(victim_dir)

    result = await _write(fake_redis, tmp_path, "org", "acme", "run_1", "o.txt", "evil")

    assert not result.ok
    assert not (victim_dir / "o.txt").exists()


async def test_symlink_staying_inside_the_run_folder_is_allowed(
    fake_redis: fakeredis.aioredis.FakeRedis, tmp_path: Path
) -> None:
    run_dir = tmp_path / "org" / "acme" / "run_1"
    (run_dir / "real").mkdir(parents=True)
    (run_dir / "alias").symlink_to(run_dir / "real")

    result = await _write(
        fake_redis, tmp_path, "org", "acme", "run_1", "alias/o.txt", "ok"
    )

    assert result.ok, result.error
    assert (run_dir / "real" / "o.txt").read_text(encoding="utf-8") == "ok"
