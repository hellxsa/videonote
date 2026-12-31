/**
 * SSE client for /api/jobs/{id}/events.
 *
 * EventSource cannot send the Authorization header, and the endpoint is
 * bearer-only (backend/app/sse.py decodes the JWT itself), so we read the
 * stream with fetch + ReadableStream and parse the SSE framing by hand.
 * Keep-alive comment lines (": keep-alive") are tolerated and ignored; the
 * server closes the stream on terminal states.
 */
import { getToken } from "./client";
import type { JobEventSnapshot } from "./types";

export async function streamJobEvents(
  jobId: string,
  onSnapshot: (snapshot: JobEventSnapshot) => void,
  signal: AbortSignal,
): Promise<void> {
  const token = getToken();
  const res = await fetch(`/api/jobs/${jobId}/events`, {
    headers: { Authorization: `Bearer ${token ?? ""}` },
    signal,
  });
  if (!res.ok || !res.body) {
    throw new Error(`SSE connect failed: HTTP ${res.status}`);
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let separator: number;
      while ((separator = buffer.indexOf("\n\n")) >= 0) {
        const frame = buffer.slice(0, separator);
        buffer = buffer.slice(separator + 2);
        const snapshot = parseFrame(frame);
        if (snapshot) onSnapshot(snapshot);
      }
    }
  } finally {
    reader.cancel().catch(() => undefined);
  }
}

/** Parse one SSE frame: "event: status\ndata: {...}". Comments ignored. */
function parseFrame(frame: string): JobEventSnapshot | null {
  let eventType = "";
  let data = "";
  for (const line of frame.split("\n")) {
    if (line.startsWith(":")) continue; // keep-alive / comment
    if (line.startsWith("event:")) eventType = line.slice(6).trim();
    else if (line.startsWith("data:")) data += line.slice(5).trim();
  }
  if (eventType !== "status" || !data) return null;
  try {
    return JSON.parse(data) as JobEventSnapshot;
  } catch {
    return null;
  }
}