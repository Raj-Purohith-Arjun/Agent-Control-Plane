import type { Event } from "@/lib/contracts.generated";

export const TERMINAL_EVENT_TYPES = new Set<Event["type"]>([
  "run.completed",
  "run.failed",
  "run.halted",
  "run.cancelled",
]);

export class SseFrameParser {
  private buffer = "";
  public lastEventId = "";

  feed(chunk: string): Event[] {
    this.buffer += chunk.replace(/\r\n/g, "\n");
    const events: Event[] = [];

    while (true) {
      const boundary = this.buffer.indexOf("\n\n");
      if (boundary === -1) break;
      const rawFrame = this.buffer.slice(0, boundary);
      this.buffer = this.buffer.slice(boundary + 2);

      let frameId = "";
      const dataLines: string[] = [];
      for (const line of rawFrame.split("\n")) {
        if (line.startsWith("id:")) {
          frameId = line.slice(3).trim();
        } else if (line.startsWith("data:")) {
          dataLines.push(line.slice(5).trim());
        }
      }
      if (dataLines.length === 0) continue;
      const parsed = JSON.parse(dataLines.join("\n")) as Event;
      this.lastEventId = frameId || String(parsed.seq);
      events.push(parsed);
    }

    return events;
  }
}

export interface StreamCallbacks {
  apiUrl: string;
  runId: string;
  token: string;
  signal: AbortSignal;
  onEvent: (event: Event) => void;
  onReconnect?: (attempt: number, lastEventId: string) => void;
  onError?: (message: string) => void;
}

export async function streamRunSse({
  apiUrl,
  runId,
  token,
  signal,
  onEvent,
  onReconnect,
  onError,
}: StreamCallbacks): Promise<void> {
  const parser = new SseFrameParser();
  let attempt = 0;

  while (!signal.aborted) {
    const headers: Record<string, string> = {
      Authorization: `Bearer ${token}`,
    };
    if (parser.lastEventId) {
      headers["Last-Event-ID"] = parser.lastEventId;
    }

    try {
      const resp = await fetch(`${apiUrl}/v1/runs/${runId}/stream`, {
        headers,
        signal,
      });
      if (!resp.ok || !resp.body) {
        onError?.(`SSE stream failed (HTTP ${resp.status})`);
        return;
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let sawTerminal = false;

      while (!signal.aborted) {
        const { done, value } = await reader.read();
        if (done) break;
        const text = decoder.decode(value, { stream: true });
        for (const ev of parser.feed(text)) {
          onEvent(ev);
          if (TERMINAL_EVENT_TYPES.has(ev.type)) {
            sawTerminal = true;
          }
        }
      }
      if (sawTerminal || signal.aborted) return;
    } catch (err) {
      if (signal.aborted) return;
      onError?.(err instanceof Error ? err.message : "SSE connection dropped");
    }

    attempt += 1;
    onReconnect?.(attempt, parser.lastEventId || "0");
    await new Promise((r) => setTimeout(r, Math.min(2000, 250 * attempt)));
  }
}
