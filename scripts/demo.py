"""End-to-end Day 2 demo using ScriptedLLM and the S11 toolset."""

import asyncio
import os
import tempfile
from pathlib import Path

import fakeredis.aioredis
from contracts import RunConfig, RunState, ToolCall, keys
from redis.asyncio import from_url
from worker.events import WorkerEventStore
from worker.llm import LLMResponse, ScriptedLLM, StopReason, Usage
from worker.loop import AgentRunner
from worker.tools import default_tools


async def run_demo() -> None:
    redis_url = os.getenv("REDIS_URL", "").strip()
    redis = (
        from_url(redis_url, decode_responses=True)
        if redis_url
        else fakeredis.aioredis.FakeRedis(decode_responses=True)
    )
    org_id = "demo"
    tenant_id = "demo_tenant"
    run_id = "demo_run_1"
    try:
        with tempfile.TemporaryDirectory(prefix="agent-demo-") as tmp:
            state = RunState(
                run_id=run_id,
                org_id=org_id,
                tenant_id=tenant_id,
                config=RunConfig(max_steps=6),
            )
            await redis.hset(  # type: ignore[misc]
                keys.run_key(org_id, tenant_id, run_id),
                mapping={"state": state.model_dump_json(), "version": "0"},
            )
            events = WorkerEventStore(redis)  # type: ignore[arg-type]
            await events.append_event(org_id, tenant_id, run_id, "run.queued")

            llm = ScriptedLLM(
                [
                    LLMResponse(
                        tool_calls=[
                            ToolCall(
                                id="c1",
                                name="calculator",
                                arguments={"expression": "6 * 7"},
                            ),
                            ToolCall(
                                id="c2",
                                name="calculator",
                                arguments={"expression": "1 / 0"},
                            ),
                        ],
                        stop_reason=StopReason.TOOL_USE,
                        usage=Usage(input_tokens=15, output_tokens=8),
                        model="scripted",
                    ),
                    LLMResponse(
                        tool_calls=[
                            ToolCall(
                                id="c3",
                                name="write_file",
                                arguments={
                                    "path": "answer.txt",
                                    "content": "The answer is 42.0",
                                },
                            )
                        ],
                        stop_reason=StopReason.TOOL_USE,
                        usage=Usage(input_tokens=20, output_tokens=6),
                        model="scripted",
                    ),
                    LLMResponse(
                        text="Computed 42.0 and saved answer.txt.",
                        stop_reason=StopReason.END_TURN,
                        usage=Usage(input_tokens=22, output_tokens=9),
                        model="scripted",
                    ),
                ]
            )
            runner = AgentRunner(
                redis,  # type: ignore[arg-type]
                llm=llm,
                tools=default_tools(Path(tmp)),
            )
            final = await runner.run(
                org_id,
                tenant_id,
                run_id,
                worker_id="demo-worker",
                prompt="Compute 6 * 7 and write the result to answer.txt.",
            )
            recorded = await events.list_events(org_id, tenant_id, run_id)
            print(
                f"demo finished: status={final.status.value} "
                f"steps={final.step} tokens={final.tokens_used} "
                f"events={[e.type for e in recorded]}"
            )
    finally:
        await redis.aclose()


def main() -> None:
    asyncio.run(run_demo())


if __name__ == "__main__":
    main()
