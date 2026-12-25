import React from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RunGraphPanel } from "@/components/RunGraphPanel";
import type { Event } from "@/lib/contracts.generated";

// Uses the real React Flow. jsdom has no layout, so sizes and resize callbacks are
// supplied here. Callbacks arrive only when a test delivers them: in a browser they
// can land before or after the next event, and the graph must not depend on which.
let pending: Array<() => void> = [];

class QueuedResizeObserver {
  constructor(private readonly callback: ResizeObserverCallback) {}
  observe(target: Element) {
    pending.push(() =>
      this.callback(
        [{ target, contentRect: { width: 600, height: 380 } } as ResizeObserverEntry],
        this as ResizeObserver,
      ),
    );
  }
  unobserve() {}
  disconnect() {}
}

async function deliverResizes() {
  const batch = pending;
  pending = [];
  await act(async () => batch.forEach((deliver) => deliver()));
}

function ev(seq: number, type: Event["type"], payload: Record<string, unknown> = {}) {
  return {
    seq,
    run_id: "run_1",
    tenant_id: "acme",
    type,
    ts: "2026-11-28T12:00:00Z",
    payload,
  } as Event;
}

const EVENTS: Event[] = [
  ev(1, "run.queued"),
  ev(2, "run.started"),
  ev(3, "step.started", { step: 1 }),
  ev(4, "llm.request", { step: 1 }),
  ev(5, "llm.response", { step: 1, tokens: 23 }),
  ev(6, "tool.call", { call_id: "c1", name: "calculator" }),
  ev(7, "tool.result", { call_id: "c1", name: "calculator", ok: true }),
  ev(8, "checkpoint.saved", { step: 1 }),
  ev(9, "run.completed"),
];

function drawn(container: HTMLElement) {
  const nodes = [...container.querySelectorAll<HTMLElement>(".react-flow__node")];
  return {
    nodes: nodes.length,
    visible: nodes.filter((node) => node.style.visibility === "visible").length,
    edges: container.querySelectorAll(".react-flow__edge-path").length,
  };
}

describe("RunGraphPanel", () => {
  beforeEach(() => {
    pending = [];
    vi.stubGlobal("ResizeObserver", QueuedResizeObserver);
    vi.stubGlobal(
      "DOMMatrixReadOnly",
      class {
        m22 = 1;
      },
    );
    const isNode = (el: HTMLElement) => el.classList.contains("react-flow__node");
    vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockImplementation(function (
      this: HTMLElement,
    ) {
      return isNode(this) ? 150 : 600;
    });
    vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(function (
      this: HTMLElement,
    ) {
      return isNode(this) ? 40 : 380;
    });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("keeps nodes and edges drawn when later events rebuild the graph", async () => {
    const { container, rerender } = render(<RunGraphPanel events={EVENTS.slice(0, 6)} />);
    await deliverResizes();
    expect(drawn(container)).toEqual({ nodes: 4, visible: 4, edges: 3 });

    // No resize is delivered after this rebuild.
    rerender(<RunGraphPanel events={EVENTS.slice(0, 8)} />);
    expect(drawn(container)).toEqual({ nodes: 4, visible: 4, edges: 3 });
  });

  it("fits every node into view on the fit view button", async () => {
    const { container, rerender } = render(<RunGraphPanel events={EVENTS.slice(0, 2)} />);
    await deliverResizes();
    rerender(<RunGraphPanel events={EVENTS} />);

    fireEvent.click(screen.getByRole("button", { name: /fit view/i }));
    await act(async () => new Promise((resolve) => setTimeout(resolve, 50)));

    expect(drawn(container)).toEqual({ nodes: 5, visible: 5, edges: 4 });
    const viewport = container.querySelector<HTMLElement>(".react-flow__viewport");
    const [x, y, scale] = (viewport?.style.transform.match(/-?[\d.]+/g) ?? []).map(Number);
    // The run node starts at y=20 and the last node ends at y=260 (220 + 40).
    expect(20 * scale + y).toBeGreaterThanOrEqual(0);
    expect(260 * scale + y).toBeLessThanOrEqual(380);
    expect(40 * scale + x).toBeGreaterThanOrEqual(0);
  });
});
