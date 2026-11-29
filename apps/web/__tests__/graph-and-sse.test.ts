import { describe, expect, it } from "vitest";
import type { Event } from "@/lib/contracts.generated";
import { buildRunGraph } from "@/lib/graph";
import { SseFrameParser } from "@/lib/sse";

function makeEvent(
  seq: number,
  type: Event["type"],
  payload: Record<string, unknown> = {},
): Event {
  return {
    seq,
    run_id: "run_1",
    tenant_id: "acme",
    type,
    ts: "2026-11-28T12:00:00Z",
    payload,
  };
}

describe("buildRunGraph", () => {
  it("builds causal nodes and edges coloured by status and captures halt", () => {
    const events: Event[] = [
      makeEvent(1, "run.queued"),
      makeEvent(2, "run.started"),
      makeEvent(3, "step.started", { step: 1 }),
      makeEvent(4, "llm.request", { step: 1 }),
      makeEvent(5, "llm.response", { step: 1, tokens: 42 }),
      makeEvent(6, "tool.call", { call_id: "c1", name: "http_get" }),
      makeEvent(7, "tool.error", { call_id: "c1", ok: false }),
      makeEvent(8, "checkpoint.saved", { step: 1 }),
      makeEvent(9, "run.halted", { halt_reason: "max_steps" }),
    ];

    const graph = buildRunGraph(events);
    expect(graph.nodes.map((n) => n.id)).toEqual([
      "run-root",
      "step-1",
      "llm-1",
      "tool-c1",
      "terminal-9",
    ]);
    expect(graph.edges.map((e) => `${e.source}->${e.target}`)).toEqual([
      "run-root->step-1",
      "step-1->llm-1",
      "llm-1->tool-c1",
      "step-1->terminal-9",
    ]);

    const toolNode = graph.nodes.find((n) => n.id === "tool-c1");
    expect(toolNode?.data.status).toBe("error");
    expect(toolNode?.style?.borderColor).toBe("#ef4444");

    const terminal = graph.nodes.find((n) => n.id === "terminal-9");
    expect(terminal?.data.status).toBe("halted");
  });
});

describe("SseFrameParser", () => {
  it("parses chunked SSE frames and tracks Last-Event-ID", () => {
    const parser = new SseFrameParser();
    const e1 = makeEvent(1, "run.queued");
    const e2 = makeEvent(2, "run.started");

    const firstBatch = parser.feed(
      `id: 1\nevent: run.queued\ndata: ${JSON.stringify(e1)}\n\nid: 2\nevent: run.started\n`,
    );
    expect(firstBatch).toHaveLength(1);
    expect(firstBatch[0].seq).toBe(1);
    expect(parser.lastEventId).toBe("1");

    const secondBatch = parser.feed(`data: ${JSON.stringify(e2)}\n\n`);
    expect(secondBatch).toHaveLength(1);
    expect(secondBatch[0].seq).toBe(2);
    expect(parser.lastEventId).toBe("2");
  });
});
