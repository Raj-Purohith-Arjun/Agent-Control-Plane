"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { RunDetailPanel } from "@/components/RunDetailPanel";
import { RunGraphPanel } from "@/components/RunGraphPanel";
import { RunSidebar } from "@/components/RunSidebar";
import type { Event, RunConfig, RunState } from "@/lib/contracts.generated";
import { streamRunSse, TERMINAL_EVENT_TYPES } from "@/lib/sse";

const API_URL = (process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000").replace(
  /\/$/,
  "",
);
const JAEGER_URL = (
  process.env.NEXT_PUBLIC_JAEGER_URL ?? "http://localhost:16686"
).replace(/\/$/, "");

export function TelemetryConsole() {
  const [devTokens, setDevTokens] = useState<Record<string, string>>({});
  const [tenant, setTenant] = useState("acme");
  const [customToken, setCustomToken] = useState("");
  const [runs, setRuns] = useState<RunState[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [selectedRun, setSelectedRun] = useState<RunState | null>(null);
  const [events, setEvents] = useState<Event[]>([]);
  const [reconnects, setReconnects] = useState(0);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [maxSteps, setMaxSteps] = useState(20);
  const [maxTokens, setMaxTokens] = useState(50000);
  const [maxWallClockS, setMaxWallClockS] = useState(120);
  const streamAbortRef = useRef<AbortController | null>(null);

  const activeToken = customToken.trim() || devTokens[tenant] || "";

  const updateRunInState = useCallback((fresh: RunState) => {
    setSelectedRun((cur) => (cur?.run_id === fresh.run_id ? fresh : cur));
    setRuns((prev) => prev.map((r) => (r.run_id === fresh.run_id ? fresh : r)));
  }, []);

  useEffect(() => {
    fetch("/api/dev-tokens")
      .then((r) => (r.ok ? r.json() : { tokens: {} }))
      .then((data: { tokens?: Record<string, string> }) => {
        if (data.tokens) setDevTokens(data.tokens);
      })
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    streamAbortRef.current?.abort();
    if (!activeToken) return;
    let cancelled = false;
    fetch(`${API_URL}/v1/runs?limit=20`, {
      headers: { Authorization: `Bearer ${activeToken}` },
    })
      .then((r) => (r.ok ? r.json() : null))
      .then((page: { items: RunState[]; next_cursor: string | null } | null) => {
        if (!cancelled && page) {
          setRuns(page.items);
          setNextCursor(page.next_cursor);
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
      streamAbortRef.current?.abort();
    };
  }, [activeToken]);

  const loadMoreRuns = useCallback(async () => {
    if (!activeToken || !nextCursor) return;
    const qs = new URLSearchParams({ limit: "20", cursor: nextCursor });
    const resp = await fetch(`${API_URL}/v1/runs?${qs.toString()}`, {
      headers: { Authorization: `Bearer ${activeToken}` },
    });
    if (!resp.ok) return;
    const page = (await resp.json()) as {
      items: RunState[];
      next_cursor: string | null;
    };
    setRuns((prev) => [...prev, ...page.items]);
    setNextCursor(page.next_cursor);
  }, [activeToken, nextCursor]);

  const watchRun = useCallback(
    async (run: RunState) => {
      streamAbortRef.current?.abort();
      const ctrl = new AbortController();
      streamAbortRef.current = ctrl;
      setSelectedRun(run);
      setEvents([]);
      setReconnects(0);
      setErrorMsg(null);

      await streamRunSse({
        apiUrl: API_URL,
        runId: run.run_id,
        token: activeToken,
        signal: ctrl.signal,
        onEvent: (ev) => {
          setEvents((prev) =>
            prev.some((existing) => existing.seq === ev.seq) ? prev : [...prev, ev],
          );
          if (TERMINAL_EVENT_TYPES.has(ev.type)) {
            void fetch(`${API_URL}/v1/runs/${run.run_id}`, {
              headers: { Authorization: `Bearer ${activeToken}` },
            })
              .then((r) => (r.ok ? r.json() : null))
              .then((fresh: RunState | null) => {
                if (fresh) updateRunInState(fresh);
              });
          }
        },
        onReconnect: (attempt) => setReconnects(attempt),
        onError: (msg) => setErrorMsg(msg),
      });
    },
    [activeToken, updateRunInState],
  );

  async function handleCreateRun(e: React.FormEvent) {
    e.preventDefault();
    if (!activeToken) return;
    setErrorMsg(null);
    const config: Partial<RunConfig> = {
      max_steps: maxSteps,
      max_tokens: maxTokens,
      max_wall_clock_s: maxWallClockS,
    };
    const resp = await fetch(`${API_URL}/v1/runs`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${activeToken}`,
        "Content-Type": "application/json",
        "Idempotency-Key": `console-${tenant}-${Date.now()}`,
      },
      body: JSON.stringify(config),
    });
    if (!resp.ok) {
      setErrorMsg(`Create run failed (HTTP ${resp.status})`);
      return;
    }
    const created = (await resp.json()) as RunState;
    setRuns((prev) => [created, ...prev]);
    void watchRun(created);
  }

  async function handleCancelRun() {
    if (!selectedRun || !activeToken) return;
    const resp = await fetch(`${API_URL}/v1/runs/${selectedRun.run_id}/cancel`, {
      method: "POST",
      headers: { Authorization: `Bearer ${activeToken}` },
    });
    if (resp.ok) {
      updateRunInState((await resp.json()) as RunState);
    }
  }

  const jaegerHref = useMemo(() => {
    if (!selectedRun) return JAEGER_URL;
    const tags = encodeURIComponent(JSON.stringify({ run_id: selectedRun.run_id }));
    return `${JAEGER_URL}/search?service=agent-worker&tags=${tags}`;
  }, [selectedRun]);

  const elapsedS = useMemo(() => {
    if (!selectedRun?.created_at || !selectedRun.updated_at) return 0;
    const start = Date.parse(selectedRun.created_at);
    const end = Date.parse(selectedRun.updated_at);
    return Number.isFinite(start) && Number.isFinite(end)
      ? Math.max(0, Math.round((end - start) / 1000))
      : 0;
  }, [selectedRun]);

  return (
    <main className="mx-auto flex min-h-screen w-full max-w-6xl flex-col gap-6 p-6 text-slate-900">
      <header className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-200 pb-4">
        <div>
          <h1 className="text-2xl font-semibold">Agent Console</h1>
          <p className="text-sm text-slate-500">
            Multi-tenant runtime control plane &amp; OTel telemetry
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <label className="text-sm font-medium">
            Tenant
            <select
              aria-label="Tenant"
              value={tenant}
              onChange={(e) => {
                streamAbortRef.current?.abort();
                setTenant(e.target.value);
                setSelectedRun(null);
                setEvents([]);
              }}
              className="ml-2 rounded border border-slate-300 bg-white px-2 py-1 text-sm"
            >
              {["acme", "globex", "initech"].map((t) => (
                <option key={t} value={t}>
                  {t}
                </option>
              ))}
            </select>
          </label>
          <input
            aria-label="Custom Bearer Token"
            placeholder="Optional custom Bearer JWT"
            value={customToken}
            onChange={(e) => setCustomToken(e.target.value)}
            className="w-56 rounded border border-slate-300 px-2 py-1 text-sm"
          />
        </div>
      </header>

      <section className="grid gap-6 md:grid-cols-3">
        <RunSidebar
          tenant={tenant}
          runs={runs}
          selectedRunId={selectedRun?.run_id ?? null}
          nextCursor={nextCursor}
          maxSteps={maxSteps}
          maxTokens={maxTokens}
          maxWallClockS={maxWallClockS}
          onMaxStepsChange={setMaxSteps}
          onMaxTokensChange={setMaxTokens}
          onMaxWallClockSChange={setMaxWallClockS}
          onCreateRun={handleCreateRun}
          onSelectRun={(r) => void watchRun(r)}
          onLoadMore={() => void loadMoreRuns()}
        />

        <div className="flex flex-col gap-4 md:col-span-2">
          {errorMsg && (
            <div className="rounded border border-red-300 bg-red-50 px-3 py-2 text-sm text-red-800">
              {errorMsg}
            </div>
          )}
          <RunGraphPanel key={selectedRun?.run_id ?? "none"} events={events} />
          <RunDetailPanel
            selectedRun={selectedRun}
            events={events}
            reconnects={reconnects}
            elapsedS={elapsedS}
            jaegerHref={jaegerHref}
            onCancelRun={() => void handleCancelRun()}
          />
        </div>
      </section>
    </main>
  );
}
