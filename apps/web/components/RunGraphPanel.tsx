"use client";

import "@xyflow/react/dist/style.css";
import {
  Background,
  Controls,
  ReactFlow,
  type Edge,
  type Node,
  type ReactFlowInstance,
} from "@xyflow/react";
import { useEffect, useMemo, useRef } from "react";
import type { Event } from "@/lib/contracts.generated";
import { buildRunGraph, type RunNodeData } from "@/lib/graph";

export function RunGraphPanel({ events }: { events: Event[] }) {
  const { nodes, edges } = useMemo(() => buildRunGraph(events), [events]);
  const flow = useRef<ReactFlowInstance<Node<RunNodeData>, Edge> | null>(null);
  const userMoved = useRef(false);

  // Follow the run as it grows, until the user moves the viewport themselves.
  useEffect(() => {
    if (nodes.length > 0 && !userMoved.current) void flow.current?.fitView();
  }, [nodes.length]);

  const holdViewport = () => {
    userMoved.current = true;
  };

  return (
    <div className="h-[380px] w-full rounded-lg border border-slate-200 bg-slate-50">
      <ReactFlow
        nodes={nodes}
        edges={edges}
        onInit={(instance) => {
          flow.current = instance;
        }}
        // Programmatic moves, such as fitView, carry no DOM event.
        onMoveStart={(event) => event && holdViewport()}
        nodesDraggable={false}
        fitView
      >
        <Background />
        <Controls
          onZoomIn={holdViewport}
          onZoomOut={holdViewport}
          onFitView={() => {
            userMoved.current = false;
          }}
        />
      </ReactFlow>
    </div>
  );
}
