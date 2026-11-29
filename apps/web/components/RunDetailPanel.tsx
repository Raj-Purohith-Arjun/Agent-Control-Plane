"use client";

import type { Event, RunState } from "@/lib/contracts.generated";

interface RunDetailPanelProps {
  selectedRun: RunState | null;
  events: Event[];
  reconnects: number;
  elapsedS: number;
  jaegerHref: string;
  onCancelRun: () => void;
}

export function RunDetailPanel({
  selectedRun,
  events,
  reconnects,
  elapsedS,
  jaegerHref,
  onCancelRun,
}: RunDetailPanelProps) {
  return (
    <>
      {selectedRun?.halt_reason && (
        <div className="rounded border border-amber-300 bg-amber-50 px-3 py-2 text-sm font-medium text-amber-900">
          Halted: {selectedRun.halt_reason}
        </div>
      )}

      {selectedRun && (
        <div className="grid grid-cols-3 gap-3 rounded-lg border border-slate-200 p-3 text-sm">
          <div>
            <div className="text-xs text-slate-500">Steps</div>
            <div className="font-mono font-semibold">
              {selectedRun.step} / {selectedRun.config?.max_steps ?? 20}
            </div>
          </div>
          <div>
            <div className="text-xs text-slate-500">Tokens</div>
            <div className="font-mono font-semibold">
              {selectedRun.tokens_used} / {selectedRun.config?.max_tokens ?? 50000}
            </div>
          </div>
          <div>
            <div className="text-xs text-slate-500">Wall clock</div>
            <div className="font-mono font-semibold">
              {elapsedS}s / {selectedRun.config?.max_wall_clock_s ?? 120}s
            </div>
          </div>
          <div className="col-span-3 flex items-center justify-between border-t border-slate-100 pt-2 text-xs">
            <span>SSE reconnects: {reconnects}</span>
            <div className="flex gap-2">
              <button
                type="button"
                onClick={onCancelRun}
                className="rounded border border-red-300 px-2 py-1 text-red-700 hover:bg-red-50"
              >
                Cancel Run
              </button>
              <a
                href={jaegerHref}
                target="_blank"
                rel="noreferrer"
                className="rounded border border-slate-300 px-2 py-1 text-slate-700 hover:bg-slate-50"
              >
                View in Jaeger
              </a>
            </div>
          </div>
        </div>
      )}

      <div className="rounded-lg border border-slate-200 p-3">
        <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-slate-600">
          Live Events ({events.length})
        </h3>
        <ul className="max-h-48 space-y-1 overflow-y-auto font-mono text-xs">
          {events.map((ev) => (
            <li key={ev.seq} className="flex gap-2">
              <span className="text-slate-400">#{ev.seq}</span>
              <span className="font-semibold">{ev.type}</span>
              <span className="truncate text-slate-600">
                {JSON.stringify(ev.payload)}
              </span>
            </li>
          ))}
        </ul>
      </div>
    </>
  );
}
