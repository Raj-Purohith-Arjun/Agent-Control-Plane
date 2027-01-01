import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Event, RunState } from "@/lib/contracts.generated";
import { TelemetryConsole } from "@/components/TelemetryConsole";

vi.mock("@xyflow/react", () => ({
  ReactFlow: ({
    nodes,
    edges,
  }: {
    nodes: Array<{ id: string; data: { label: string } }>;
    edges: Array<{ id: string }>;
  }) => (
    <div data-testid="xyflow-graph" data-node-count={nodes.length} data-edge-count={edges.length}>
      {nodes.map((n) => (
        <div key={n.id}>{n.data.label}</div>
      ))}
    </div>
  ),
  Background: () => null,
  Controls: () => null,
}));

function makeSseResponse(events: Event[]): Response {
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    async start(controller) {
      for (const ev of events) {
        const frame = `id: ${ev.seq}\nevent: ${ev.type}\ndata: ${JSON.stringify(ev)}\n\n`;
        controller.enqueue(encoder.encode(frame));
        await Promise.resolve();
      }
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
  });
}

describe("TelemetryConsole", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("switches tenant, creates a run, streams SSE graph growth, and renders halt banner", async () => {
    const initialRun: RunState = {
      run_id: "run_console_1",
      org_id: "demo",
      tenant_id: "globex",
      status: "queued",
      halt_reason: null,
      version: 0,
      step: 0,
      tokens_used: 0,
      config: {
        max_steps: 5,
        max_wall_clock_s: 60,
        max_tokens: 1000,
        loop_window: 6,
        loop_repeat_threshold: 3,
      },
      created_at: "2026-11-28T12:00:00Z",
      updated_at: "2026-11-28T12:00:00Z",
    };

    const haltedRun: RunState = {
      ...initialRun,
      status: "halted",
      halt_reason: "max_steps",
      version: 2,
      step: 5,
      tokens_used: 250,
    };

    const sseEvents: Event[] = [
      { seq: 1, run_id: "run_console_1", tenant_id: "globex", type: "run.queued", ts: "2026-11-28T12:00:00Z", payload: {} },
      { seq: 2, run_id: "run_console_1", tenant_id: "globex", type: "step.started", ts: "2026-11-28T12:00:01Z", payload: { step: 1 } },
      { seq: 3, run_id: "run_console_1", tenant_id: "globex", type: "llm.response", ts: "2026-11-28T12:00:02Z", payload: { step: 1, tokens: 250 } },
      { seq: 4, run_id: "run_console_1", tenant_id: "globex", type: "run.halted", ts: "2026-11-28T12:00:03Z", payload: { halt_reason: "max_steps" } },
    ];

    let created = false;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/dev-tokens")) {
        return Response.json({
          tokens: { acme: "tok-acme", globex: "tok-globex", initech: "tok-initech" },
        });
      }
      if (url.includes("/v1/runs?") && (!init || !init.method || init.method === "GET")) {
        return Response.json({ items: created ? [haltedRun] : [], next_cursor: null });
      }
      if (url.endsWith("/v1/runs") && init?.method === "POST") {
        created = true;
        return Response.json(initialRun, { status: 201 });
      }
      if (url.endsWith("/v1/runs/run_console_1/stream")) {
        return makeSseResponse(sseEvents);
      }
      if (url.endsWith("/v1/runs/run_console_1")) {
        return Response.json(haltedRun);
      }
      return new Response("not found", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<TelemetryConsole />);

    await waitFor(() => {
      expect(screen.getByLabelText(/tenant/i)).toBeTruthy();
    });

    fireEvent.change(screen.getByLabelText(/tenant/i), { target: { value: "globex" } });
    fireEvent.click(screen.getByRole("button", { name: /create run/i }));

    await waitFor(() => {
      const graph = screen.getByTestId("xyflow-graph");
      expect(Number(graph.getAttribute("data-node-count"))).toBeGreaterThanOrEqual(4);
    });

    await waitFor(() => {
      expect(screen.getByText(/halted: max_steps/i)).toBeTruthy();
    });

    expect(screen.getByText(/250 \/ 1000/)).toBeTruthy();
    const jaegerLink = screen.getByRole("link", { name: /view in jaeger/i });
    expect(jaegerLink.getAttribute("href")).toContain("run_console_1");
  });

  it("loads runs with a pasted token when dev tokens are off", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      void init;
      if (String(input).endsWith("/api/dev-tokens")) {
        return new Response(null, { status: 404 });
      }
      return Response.json({ items: [], next_cursor: null });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<TelemetryConsole />);
    fireEvent.change(screen.getByLabelText(/custom bearer token/i), {
      target: { value: "pasted-token" },
    });

    await waitFor(() => {
      const call = fetchMock.mock.calls.find(([url]) => String(url).includes("/v1/runs?"));
      expect(call?.[1]?.headers).toEqual({ Authorization: "Bearer pasted-token" });
    });
  });
});
