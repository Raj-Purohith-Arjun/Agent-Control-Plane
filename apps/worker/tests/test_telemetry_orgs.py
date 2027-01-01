"""Spans and metrics tell apart organizations that share a tenant name."""

from collections.abc import AsyncGenerator, Mapping
from typing import Any

import pytest
from contracts import RunState, keys
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from takeover_support import CHARGE, ChargeTool, FakeRedis, StepLLM, answer
from worker.loop import AgentRunner
from worker.telemetry import (
    ATTR_TENANT_ID,
    METRIC_DURATION,
    METRIC_INFERENCE_CALLS,
    METRIC_TOOL_CALLS,
    RunTelemetry,
)

ORGS = ["north", "south"]
Points = dict[str, list[Mapping[str, Any]]]


@pytest.fixture
async def recorded() -> AsyncGenerator[tuple[tuple[ReadableSpan, ...], Points], None]:
    """Run tenant `acme` of two organizations on one worker."""
    exporter, reader = InMemorySpanExporter(), InMemoryMetricReader()
    tracers = TracerProvider()
    tracers.add_span_processor(SimpleSpanProcessor(exporter))
    telemetry = RunTelemetry(
        tracer_provider=tracers, meter_provider=MeterProvider(metric_readers=[reader])
    )
    redis = FakeRedis(decode_responses=True)
    llm = StepLLM(answer(CHARGE), answer())
    runner = AgentRunner(redis, llm=llm, tools=[ChargeTool()], telemetry=telemetry)
    for org_id in ORGS:
        state = RunState(run_id="run_1", org_id=org_id, tenant_id="acme")
        await redis.hset(  # type: ignore[misc]
            keys.run_key(org_id, "acme", "run_1"),
            mapping={"state": state.model_dump_json(), "version": "0"},
        )
        await runner.run(org_id, "acme", "run_1", worker_id="w1", prompt="go")

    data = reader.get_metrics_data()
    assert data is not None
    points: Points = {
        metric.name: [dict(p.attributes or {}) for p in metric.data.data_points]
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }
    yield exporter.get_finished_spans(), points
    await redis.aclose()


@pytest.mark.parametrize(
    "metric", [METRIC_DURATION, METRIC_INFERENCE_CALLS, METRIC_TOOL_CALLS]
)
def test_same_tenant_in_two_orgs_has_separate_metrics(
    recorded: tuple[tuple[ReadableSpan, ...], Points], metric: str
) -> None:
    points = recorded[1][metric]
    assert sorted(points, key=lambda p: str(p.get("org_id"))) == [
        {"org_id": org_id, ATTR_TENANT_ID: "acme"} for org_id in ORGS
    ]


@pytest.mark.parametrize(
    ("operation", "per_run"), [("invoke_agent", 1), ("chat", 2), ("execute_tool", 1)]
)
def test_every_span_names_its_org(
    recorded: tuple[tuple[ReadableSpan, ...], Points], operation: str, per_run: int
) -> None:
    attributes = [s.attributes or {} for s in recorded[0]]
    found = [
        (a.get("org_id"), a[ATTR_TENANT_ID])
        for a in attributes
        if a["gen_ai.operation.name"] == operation
    ]
    assert found == [(org_id, "acme") for org_id in ORGS for _ in range(per_run)]
