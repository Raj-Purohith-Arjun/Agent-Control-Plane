"""One worker keeps one LLM client, so each run must get its own script."""

from collections.abc import AsyncGenerator
from pathlib import Path

import fakeredis.aioredis
import pytest
from contracts import RunState, RunStatus, keys
from worker.llm import ChatMessage, ScriptExhaustedError, get_llm_client, get_script
from worker.loop import AgentRunner
from worker.scheduler import RoundRobinScheduler
from worker.tools import default_tools

ENV = {"LLM_PROVIDER": "scripted", "LLM_SCRIPT": "tool_use_demo"}
USER = ChatMessage(role="user", content="go")


@pytest.fixture
async def fake_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        yield redis
    finally:
        await redis.aclose()


async def test_every_run_on_one_worker_gets_the_whole_script(
    fake_redis: fakeredis.aioredis.FakeRedis, tmp_path: Path
) -> None:
    tenants = ("acme", "globex", "initech")
    for tenant_id in tenants:
        state = RunState(run_id="run_1", org_id="org_1", tenant_id=tenant_id)
        await fake_redis.hset(  # type: ignore[misc]
            keys.run_key("org_1", tenant_id, "run_1"),
            mapping={"state": state.model_dump_json(), "version": "0"},
        )
        await fake_redis.xadd(
            keys.tenant_queue_key("org_1", tenant_id), {"run_id": "run_1"}
        )

    # Wired as in worker.main: a single client for the life of the worker.
    runner = AgentRunner(
        fake_redis,  # type: ignore[arg-type]
        llm=get_llm_client(ENV),
        tools=default_tools(tmp_path),
    )
    finished = await RoundRobinScheduler(fake_redis, runner).drain()  # type: ignore[arg-type]

    assert [tenant_id for tenant_id, _ in finished] == list(tenants)
    for _, final in finished:
        assert final.status is RunStatus.SUCCEEDED
        assert final.halt_reason is None
        assert (final.step, final.tokens_used) == (3, 80)


async def test_resumed_conversation_continues_the_script() -> None:
    first, second, _ = get_script("tool_use_demo")
    history = [USER, ChatMessage(role="assistant", tool_calls=first.tool_calls)]

    # A new worker, resuming from a checkpoint taken after step 1.
    assert await get_llm_client(ENV).complete(history, max_tokens=10) == second


async def test_one_run_cannot_go_past_the_end_of_its_script() -> None:
    client = get_llm_client({"LLM_SCRIPT": "answer_directly"})
    history = [USER, ChatMessage(role="assistant", content="done")]
    with pytest.raises(ScriptExhaustedError):
        await client.complete(history, max_tokens=10)
