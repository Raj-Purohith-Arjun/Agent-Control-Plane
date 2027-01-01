"""OpenTelemetry GenAI span tree and metrics for agent runs.

Pinned convention snapshot:
- Repository: open-telemetry/semantic-conventions-genai
- Version: semconv v1.42.0 (June 2026), Development status (no tagged release)
- Core stable attribute used: `error.type`

All `gen_ai.*` attribute and metric names are centralized in this module so
upstream convention churn is absorbed in a single place.
"""

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.metrics import Counter, Histogram, MeterProvider, NoOpMeterProvider
from opentelemetry.sdk.metrics import MeterProvider as SdkMeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider as SdkTracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import NoOpTracerProvider, Span, StatusCode, TracerProvider

# Pinned OTel GenAI v1.42.0 attribute names
ATTR_OPERATION_NAME = "gen_ai.operation.name"
ATTR_AGENT_NAME = "gen_ai.agent.name"
ATTR_REQUEST_MODEL = "gen_ai.request.model"
ATTR_RESPONSE_MODEL = "gen_ai.response.model"
ATTR_INPUT_TOKENS = "gen_ai.usage.input_tokens"
ATTR_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
ATTR_TOOL_NAME = "gen_ai.tool.name"
ATTR_TOOL_CALL_ID = "gen_ai.tool.call.id"

# Multi-tenant control-plane + core stable attributes
ATTR_ORG_ID = "org_id"
ATTR_TENANT_ID = "tenant_id"
ATTR_RUN_ID = "run_id"
ATTR_ERROR_TYPE = "error.type"

# Pinned OTel GenAI v1.42.0 metric names
METRIC_DURATION = "gen_ai.invoke_agent.duration"
METRIC_INFERENCE_CALLS = "gen_ai.invoke_agent.inference_calls"
METRIC_TOOL_CALLS = "gen_ai.invoke_agent.tool_calls"

_SCOPE_NAME = "worker.telemetry"


def mark_span_error(span: Span, error_type: str, description: str = "") -> None:
    span.set_attribute(ATTR_ERROR_TYPE, error_type)
    span.set_status(StatusCode.ERROR, description or error_type)


class RunTelemetry:
    """Emits nested invoke_agent -> chat / execute_tool spans and run metrics."""

    def __init__(
        self,
        *,
        tracer_provider: TracerProvider | None = None,
        meter_provider: MeterProvider | None = None,
        agent_name: str = "default-agent",
        model_name: str = "scripted",
        otlp_endpoint: str | None = None,
    ) -> None:
        self._tracer_provider = tracer_provider or NoOpTracerProvider()
        self._meter_provider = meter_provider or NoOpMeterProvider()
        self.agent_name = agent_name
        self.model_name = model_name
        self.otlp_endpoint = otlp_endpoint

        self._tracer = self._tracer_provider.get_tracer(_SCOPE_NAME)
        meter = self._meter_provider.get_meter(_SCOPE_NAME)
        self._duration: Histogram = meter.create_histogram(
            METRIC_DURATION, unit="s", description="Agent run wall-clock duration"
        )
        self._inference_calls: Counter = meter.create_counter(
            METRIC_INFERENCE_CALLS, unit="1", description="LLM inference calls per run"
        )
        self._tool_calls: Counter = meter.create_counter(
            METRIC_TOOL_CALLS, unit="1", description="Tool executions per run"
        )

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        agent_name: str = "default-agent",
        model_name: str | None = None,
    ) -> "RunTelemetry":
        source = os.environ if env is None else env
        endpoint = source.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip().rstrip("/")
        resolved_model = (
            model_name
            or source.get("LLM_MODEL", "").strip()
            or source.get("LLM_PROVIDER", "").strip()
            or "scripted"
        )
        if not endpoint:
            return cls(agent_name=agent_name, model_name=resolved_model)

        service_name = source.get("OTEL_SERVICE_NAME", "").strip() or "agent-worker"
        resource = Resource.create({"service.name": service_name})
        traces_endpoint = (
            endpoint if endpoint.endswith("/v1/traces") else f"{endpoint}/v1/traces"
        )
        metrics_endpoint = (
            endpoint if endpoint.endswith("/v1/metrics") else f"{endpoint}/v1/metrics"
        )

        tracer_provider = SdkTracerProvider(resource=resource)
        tracer_provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=traces_endpoint))
        )
        metric_reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=metrics_endpoint)
        )
        meter_provider = SdkMeterProvider(
            resource=resource, metric_readers=[metric_reader]
        )
        return cls(
            tracer_provider=tracer_provider,
            meter_provider=meter_provider,
            agent_name=agent_name,
            model_name=resolved_model,
            otlp_endpoint=traces_endpoint,
        )

    @contextmanager
    def invoke_agent_span(
        self, *, org_id: str, tenant_id: str, run_id: str
    ) -> Iterator[Span]:
        attrs = {
            ATTR_OPERATION_NAME: "invoke_agent",
            ATTR_AGENT_NAME: self.agent_name,
            ATTR_ORG_ID: org_id,
            ATTR_TENANT_ID: tenant_id,
            ATTR_RUN_ID: run_id,
        }
        with self._tracer.start_as_current_span(
            f"invoke_agent {self.agent_name}", attributes=attrs
        ) as span:
            yield span

    @contextmanager
    def chat_span(self, *, org_id: str, tenant_id: str, run_id: str) -> Iterator[Span]:
        attrs = {
            ATTR_OPERATION_NAME: "chat",
            ATTR_REQUEST_MODEL: self.model_name,
            ATTR_ORG_ID: org_id,
            ATTR_TENANT_ID: tenant_id,
            ATTR_RUN_ID: run_id,
        }
        with self._tracer.start_as_current_span(
            f"chat {self.model_name}", attributes=attrs
        ) as span:
            yield span

    @contextmanager
    def tool_span(
        self, *, org_id: str, tenant_id: str, run_id: str, tool_name: str, call_id: str
    ) -> Iterator[Span]:
        attrs = {
            ATTR_OPERATION_NAME: "execute_tool",
            ATTR_TOOL_NAME: tool_name,
            ATTR_TOOL_CALL_ID: call_id,
            ATTR_ORG_ID: org_id,
            ATTR_TENANT_ID: tenant_id,
            ATTR_RUN_ID: run_id,
        }
        with self._tracer.start_as_current_span(
            f"execute_tool {tool_name}", attributes=attrs
        ) as span:
            yield span

    def record_duration(self, seconds: float, *, org_id: str, tenant_id: str) -> None:
        self._duration.record(
            max(0.0, seconds), {ATTR_ORG_ID: org_id, ATTR_TENANT_ID: tenant_id}
        )

    def record_inference_call(self, *, org_id: str, tenant_id: str) -> None:
        self._inference_calls.add(1, {ATTR_ORG_ID: org_id, ATTR_TENANT_ID: tenant_id})

    def record_tool_call(self, *, org_id: str, tenant_id: str) -> None:
        self._tool_calls.add(1, {ATTR_ORG_ID: org_id, ATTR_TENANT_ID: tenant_id})
