import type { Edge, Node, NodeHandle, Position } from "@xyflow/react";
import type { Event } from "@/lib/contracts.generated";

export type NodeVisualStatus =
  | "queued"
  | "running"
  | "ok"
  | "error"
  | "halted"
  | "cancelled";

export interface RunNodeData extends Record<string, unknown> {
  label: string;
  kind: "run" | "step" | "llm" | "tool" | "terminal";
  status: NodeVisualStatus;
  detail: string;
}

const STATUS_BORDER: Record<NodeVisualStatus, string> = {
  queued: "#64748b",
  running: "#3b82f6",
  ok: "#10b981",
  error: "#ef4444",
  halted: "#f59e0b",
  cancelled: "#6b7280",
};

// Every event rebuilds the node objects, and React Flow hides a rebuilt node (and
// drops its edges) until it is measured again, which can be never. Declaring the
// geometry up front means nothing waits for a measurement.
const NODE_WIDTH = 150;
const NODE_HEIGHT = 40;
const HANDLE_SIZE = 6;

function makeHandle(type: NodeHandle["type"], position: "top" | "bottom"): NodeHandle {
  return {
    type,
    position: position as Position,
    x: (NODE_WIDTH - HANDLE_SIZE) / 2,
    y: (position === "top" ? 0 : NODE_HEIGHT) - HANDLE_SIZE / 2,
    width: HANDLE_SIZE,
    height: HANDLE_SIZE,
  };
}

function makeNode(
  id: string,
  x: number,
  y: number,
  data: RunNodeData,
): Node<RunNodeData> {
  return {
    id,
    position: { x, y },
    data,
    width: NODE_WIDTH,
    height: NODE_HEIGHT,
    measured: { width: NODE_WIDTH, height: NODE_HEIGHT },
    handles: [makeHandle("target", "top"), makeHandle("source", "bottom")],
    style: {
      borderWidth: 2,
      borderStyle: "solid",
      borderColor: STATUS_BORDER[data.status],
      borderRadius: 8,
      padding: 8,
      fontSize: 12,
      background: "#ffffff",
      color: "#0f172a",
      overflow: "hidden",
      textOverflow: "ellipsis",
      whiteSpace: "nowrap",
    },
  };
}

export function buildRunGraph(events: Event[]): {
  nodes: Node<RunNodeData>[];
  edges: Edge[];
} {
  const nodes: Node<RunNodeData>[] = [];
  const edges: Edge[] = [];
  const byId = new Map<string, Node<RunNodeData>>();

  let currentStepId = "run-root";
  let lastLlmId: string | null = null;
  let stepIndex = 0;

  const upsert = (node: Node<RunNodeData>, parentId?: string) => {
    const existing = byId.get(node.id);
    if (existing) {
      existing.data = node.data;
      existing.style = node.style;
      return;
    }
    byId.set(node.id, node);
    nodes.push(node);
    if (parentId) {
      edges.push({
        id: `e-${parentId}-${node.id}`,
        source: parentId,
        target: node.id,
        animated: node.data.status === "running",
      });
    }
  };

  for (const ev of events) {
    const payload = ev.payload ?? {};
    const step = typeof payload.step === "number" ? payload.step : stepIndex;

    if (ev.type === "run.queued" || ev.type === "run.started") {
      upsert(
        makeNode("run-root", 40, 20, {
          label: `Run (${ev.run_id.slice(0, 10)})`,
          kind: "run",
          status: ev.type === "run.started" ? "running" : "queued",
          detail: ev.type,
        }),
      );
    } else if (ev.type === "step.started") {
      stepIndex = step || stepIndex + 1;
      currentStepId = `step-${stepIndex}`;
      lastLlmId = null;
      upsert(
        makeNode(currentStepId, 40, stepIndex * 110, {
          label: `Step ${stepIndex}`,
          kind: "step",
          status: "running",
          detail: "executing",
        }),
        "run-root",
      );
    } else if (ev.type === "llm.request" || ev.type === "llm.response") {
      const llmStep = step || stepIndex || 1;
      const llmId = `llm-${llmStep}`;
      lastLlmId = llmId;
      const tokens =
        typeof payload.tokens === "number" ? `${payload.tokens} tok` : "pending";
      upsert(
        makeNode(llmId, 260, llmStep * 110, {
          label: `LLM #${llmStep}`,
          kind: "llm",
          status: ev.type === "llm.response" ? "ok" : "running",
          detail: tokens,
        }),
        currentStepId,
      );
    } else if (
      ev.type === "tool.call" ||
      ev.type === "tool.result" ||
      ev.type === "tool.error"
    ) {
      const callId = String(payload.call_id ?? ev.seq);
      const toolId = `tool-${callId}`;
      const existing = byId.get(toolId);
      const toolName = String(payload.name ?? existing?.data.label ?? "tool");
      const status: NodeVisualStatus =
        ev.type === "tool.call"
          ? "running"
          : ev.type === "tool.result"
            ? "ok"
            : "error";
      upsert(
        makeNode(toolId, 480, (stepIndex || 1) * 110 + (nodes.length % 3) * 40, {
          label: toolName,
          kind: "tool",
          status,
          detail: ev.type,
        }),
        lastLlmId ?? currentStepId,
      );
    } else if (ev.type === "checkpoint.saved") {
      const stepNode = byId.get(currentStepId);
      if (stepNode && stepNode.data.status === "running") {
        stepNode.data = { ...stepNode.data, status: "ok", detail: "checkpointed" };
        stepNode.style = { ...stepNode.style, borderColor: STATUS_BORDER.ok };
      }
    } else if (
      ev.type === "run.completed" ||
      ev.type === "run.halted" ||
      ev.type === "run.failed" ||
      ev.type === "run.cancelled"
    ) {
      const status: NodeVisualStatus =
        ev.type === "run.completed"
          ? "ok"
          : ev.type === "run.halted"
            ? "halted"
            : ev.type === "run.cancelled"
              ? "cancelled"
              : "error";
      const reason =
        typeof payload.halt_reason === "string" ? payload.halt_reason : ev.type;
      upsert(
        makeNode(`terminal-${ev.seq}`, 40, (stepIndex + 1) * 110, {
          label: ev.type,
          kind: "terminal",
          status,
          detail: reason,
        }),
        currentStepId,
      );
      const rootNode = byId.get("run-root");
      if (rootNode) {
        rootNode.data = { ...rootNode.data, status };
        rootNode.style = { ...rootNode.style, borderColor: STATUS_BORDER[status] };
      }
    }
  }

  return { nodes, edges };
}
