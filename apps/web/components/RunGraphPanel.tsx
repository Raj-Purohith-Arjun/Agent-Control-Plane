"use client";

import "@xyflow/react/dist/style.css";
import { Background, Controls, ReactFlow } from "@xyflow/react";
import type { Event } from "@/lib/contracts.generated";
import { buildRunGraph } from "@/lib/graph";

export function RunGraphPanel({ events }: { events: Event[] }) {
  const { nodes, edges } = buildRunGraph(events);

  return (
    <div className="h-[380px] w-full rounded-lg border border-slate-200 bg-slate-50">
      <ReactFlow nodes={nodes} edges={edges} fitView>
        <Background />
        <Controls />
      </ReactFlow>
    </div>
  );
}
