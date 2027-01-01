from collections.abc import AsyncGenerator, Sequence
from typing import ClassVar

import fakeredis.aioredis
import pytest
from contracts import RunState, RunStatus, ToolCall, keys
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from pydantic import BaseModel, ConfigDict
from worker.events import WorkerEventStore
from worker.llm import (
    ChatMessage,
    LLMConfigError,
    LLMResponse,
    ScriptedLLM,
    StopReason,
    ToolSpec,
    Usage,
)
from worker.loop import AgentRunner
from worker.telemetry import (
    ATTR_AGENT_NAME,
    ATTR_ERROR_TYPE,
    ATTR_INPUT_TOKENS,
    ATTR_OPERATION_NAME,
    ATTR_OUTPUT_TOKENS,
    ATTR_REQUEST_MODEL,
    ATTR_RESPONSE_MODEL,
    ATTR_RUN_ID,
    ATTR_TENANT_ID,
    ATTR_TOOL_CALL_ID,
    ATTR_TOOL_NAME,
    METRIC_DURATION,
    METRIC_INFERENCE_CALLS,
    METRIC_TOOL_CALLS,
    RunTelemetry,
)


class EchoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str


class EchoOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str


class EchoTool:
    name: ClassVar[str] = "echo"
    description: ClassVar[str] = "Echo text."
    InputModel: ClassVar[type[EchoInput]] = EchoInput
    OutputModel: ClassVar[type[EchoOutput]] = EchoOutput
    side_effecting: ClassVar[bool] = False

    async def run(self, args: EchoInput) -> EchoOutput:
        return EchoOutput(text=args.text)


class FailingLLM:
    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] = (),
        *,
        system: str | None = None,
        max_tokens: int,
    ) -> LLMResponse:
        raise LLMConfigError("provider unreachable")


@pytest.fixture
async def fake_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        yield redis
    finally:
        await redis.aclose()


async def _seed_run(redis: fakeredis.aioredis.FakeRedis) -> None:
    state = RunState(run_id="run_otel_1", org_id="org_1", tenant_id="acme")
    await redis.hset(  # type: ignore[misc]
        keys.run_key("org_1", "acme", "run_otel_1"),
        mapping={"state": state.model_dump_json(), "version": "0"},
    )
    await WorkerEventStore(redis).append_event(
        "org_1", "acme", "run_otel_1", "run.queued"
    )  # type: ignore[arg-type]


async def test_full_run_emits_nested_genai_span_tree_and_metrics(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    await _seed_run(fake_redis)
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    metric_reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[metric_reader])

    telemetry = RunTelemetry(
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
        agent_name="support-agent",
        model_name="scripted-v1",
    )

    llm = ScriptedLLM(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall(id="c1", name="echo", arguments={"text": "hi"}),
                    ToolCall(id="c2", name="echo", arguments={"bogus": 1}),
                ],
                stop_reason=StopReason.TOOL_USE,
                usage=Usage(input_tokens=11, output_tokens=5),
                model="scripted-v1",
            ),
            LLMResponse(
                text="All done.",
                stop_reason=StopReason.END_TURN,
                usage=Usage(input_tokens=15, output_tokens=3),
                model="scripted-v1",
            ),
        ]
    )
    runner = AgentRunner(
        fake_redis,  # type: ignore[arg-type]
        llm=llm,
        tools=[EchoTool()],
        telemetry=telemetry,
    )
    final = await runner.run("org_1", "acme", "run_otel_1", worker_id="w1", prompt="hi")
    assert final.status is RunStatus.SUCCEEDED

    spans = exporter.get_finished_spans()
    names = [s.name for s in spans]
    assert "invoke_agent support-agent" in names
    assert names.count("chat scripted-v1") == 2
    assert names.count("execute_tool echo") == 2

    root = next(s for s in spans if s.name == "invoke_agent support-agent")
    assert root.parent is None
    assert root.attributes is not None
    assert root.attributes[ATTR_OPERATION_NAME] == "invoke_agent"
    assert root.attributes[ATTR_AGENT_NAME] == "support-agent"
    assert root.attributes[ATTR_TENANT_ID] == "acme"
    assert root.attributes[ATTR_RUN_ID] == "run_otel_1"

    chat_spans = [s for s in spans if s.name == "chat scripted-v1"]
    for chat in chat_spans:
        assert chat.parent is not None
        assert chat.parent.span_id == root.context.span_id
        assert chat.attributes is not None
        assert chat.attributes[ATTR_OPERATION_NAME] == "chat"
        assert chat.attributes[ATTR_REQUEST_MODEL] == "scripted-v1"
        assert chat.attributes[ATTR_RESPONSE_MODEL] == "scripted-v1"
        assert chat.attributes[ATTR_TENANT_ID] == "acme"
        assert chat.attributes[ATTR_RUN_ID] == "run_otel_1"
    assert chat_spans[0].attributes is not None
    assert chat_spans[0].attributes[ATTR_INPUT_TOKENS] == 11
    assert chat_spans[0].attributes[ATTR_OUTPUT_TOKENS] == 5

    tool_spans = [s for s in spans if s.name == "execute_tool echo"]
    for ts in tool_spans:
        assert ts.parent is not None
        assert ts.parent.span_id == root.context.span_id
        assert ts.attributes is not None
        assert ts.attributes[ATTR_OPERATION_NAME] == "execute_tool"
        assert ts.attributes[ATTR_TOOL_NAME] == "echo"
        assert ts.attributes[ATTR_TENANT_ID] == "acme"
        assert ts.attributes[ATTR_RUN_ID] == "run_otel_1"

    assert tool_spans[0].attributes is not None
    assert tool_spans[0].attributes[ATTR_TOOL_CALL_ID] == "c1"
    assert ATTR_ERROR_TYPE not in tool_spans[0].attributes

    assert tool_spans[1].attributes is not None
    assert tool_spans[1].attributes[ATTR_TOOL_CALL_ID] == "c2"
    assert tool_spans[1].attributes[ATTR_ERROR_TYPE] == "tool_error"
    assert tool_spans[1].status.status_code is StatusCode.ERROR

    metrics_data = metric_reader.get_metrics_data()
    assert metrics_data is not None
    metric_values: dict[str, int | float] = {}
    for rm in metrics_data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                dp = metric.data.data_points[0]
                metric_values[metric.name] = (
                    dp.sum if hasattr(dp, "sum") else dp.value  # type: ignore[attr-defined]
                )
    assert metric_values[METRIC_INFERENCE_CALLS] == 2
    assert metric_values[METRIC_TOOL_CALLS] == 2
    assert metric_values[METRIC_DURATION] >= 0.0


async def test_llm_error_sets_error_type_on_chat_and_root_spans(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    await _seed_run(fake_redis)
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    telemetry = RunTelemetry(
        tracer_provider=tracer_provider,
        meter_provider=MeterProvider(),
        agent_name="support-agent",
        model_name="gemini-2.5-flash-lite",
    )

    runner = AgentRunner(
        fake_redis,  # type: ignore[arg-type]
        llm=FailingLLM(),
        tools=[EchoTool()],
        telemetry=telemetry,
    )
    final = await runner.run(
        "org_1", "acme", "run_otel_1", worker_id="w1", prompt="fail"
    )
    assert final.status is RunStatus.FAILED

    spans = exporter.get_finished_spans()
    chat = next(s for s in spans if s.name == "chat gemini-2.5-flash-lite")
    root = next(s for s in spans if s.name == "invoke_agent support-agent")

    assert chat.status.status_code is StatusCode.ERROR
    assert chat.attributes is not None
    assert chat.attributes[ATTR_ERROR_TYPE] == "LLMConfigError"

    assert root.status.status_code is StatusCode.ERROR
    assert root.attributes is not None
    assert root.attributes[ATTR_ERROR_TYPE] == "error"


def test_otlp_from_env_configures_exporter_or_noops() -> None:
    noop = RunTelemetry.from_env({})
    assert noop.otlp_endpoint is None

    configured = RunTelemetry.from_env(
        {
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://jaeger:4318",
            "OTEL_SERVICE_NAME": "agent-worker",
        }
    )
    assert configured.otlp_endpoint == "http://jaeger:4318/v1/traces"
