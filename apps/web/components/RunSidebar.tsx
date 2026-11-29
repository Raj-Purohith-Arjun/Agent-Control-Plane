"use client";

import type { RunState } from "@/lib/contracts.generated";

interface RunSidebarProps {
  tenant: string;
  runs: RunState[];
  selectedRunId: string | null;
  nextCursor: string | null;
  maxSteps: number;
  maxTokens: number;
  maxWallClockS: number;
  onMaxStepsChange: (val: number) => void;
  onMaxTokensChange: (val: number) => void;
  onMaxWallClockSChange: (val: number) => void;
  onCreateRun: (e: React.FormEvent) => void;
  onSelectRun: (run: RunState) => void;
  onLoadMore: () => void;
}

export function RunSidebar({
  tenant,
  runs,
  selectedRunId,
  nextCursor,
  maxSteps,
  maxTokens,
  maxWallClockS,
  onMaxStepsChange,
  onMaxTokensChange,
  onMaxWallClockSChange,
  onCreateRun,
  onSelectRun,
  onLoadMore,
}: RunSidebarProps) {
  return (
    <div className="flex flex-col gap-4 rounded-lg border border-slate-200 p-4">
      <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-600">
        New Run
      </h2>
      <form onSubmit={onCreateRun} className="flex flex-col gap-2 text-sm">
        <label className="flex justify-between">
          Max steps
          <input
            type="number"
            value={maxSteps}
            onChange={(e) => onMaxStepsChange(Number(e.target.value))}
            className="w-24 rounded border border-slate-300 px-2 py-0.5"
          />
        </label>
        <label className="flex justify-between">
          Max tokens
          <input
            type="number"
            value={maxTokens}
            onChange={(e) => onMaxTokensChange(Number(e.target.value))}
            className="w-24 rounded border border-slate-300 px-2 py-0.5"
          />
        </label>
        <label className="flex justify-between">
          Wall clock (s)
          <input
            type="number"
            value={maxWallClockS}
            onChange={(e) => onMaxWallClockSChange(Number(e.target.value))}
            className="w-24 rounded border border-slate-300 px-2 py-0.5"
          />
        </label>
        <button
          type="submit"
          className="mt-2 rounded bg-slate-900 px-3 py-1.5 font-medium text-white hover:bg-slate-700"
        >
          Create Run
        </button>
      </form>

      <h2 className="mt-4 text-sm font-semibold uppercase tracking-wide text-slate-600">
        Runs ({tenant})
      </h2>
      <ul className="flex max-h-72 flex-col gap-1 overflow-y-auto text-sm">
        {runs.map((r) => (
          <li key={r.run_id}>
            <button
              type="button"
              onClick={() => onSelectRun(r)}
              className={`flex w-full items-center justify-between rounded px-2 py-1.5 text-left ${
                selectedRunId === r.run_id
                  ? "bg-slate-900 text-white"
                  : "hover:bg-slate-100"
              }`}
            >
              <span className="truncate font-mono text-xs">{r.run_id}</span>
              <span className="ml-2 text-xs">{r.status}</span>
            </button>
          </li>
        ))}
      </ul>
      {nextCursor && (
        <button
          type="button"
          onClick={onLoadMore}
          className="rounded border border-slate-300 px-2 py-1 text-xs hover:bg-slate-50"
        >
          Load more
        </button>
      )}
    </div>
  );
}
