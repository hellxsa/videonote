/**
 * SSE progress subscription for one job.
 *
 * Streams while the job is active; each snapshot updates the local job view.
 * Terminal states stop the stream (the server closes it too) and trigger a
 * full refetch so error_code/title/duration land. Unexpected drops while
 * still active reconnect with a small backoff (max attempts).
 */
import { useEffect, useRef, useState } from "react";

import { streamJobEvents } from "../api/sse";
import { TERMINAL_STATUSES, type Job, type JobStatus } from "../api/types";

const MAX_RECONNECT_ATTEMPTS = 5;
const RECONNECT_DELAY_MS = 3000;

interface UseJobEventsResult {
  /** True while the SSE stream is open and pushing. */
  connected: boolean;
}

export function useJobEvents(
  job: Job | null,
  onSnapshot: (status: JobStatus, message: string) => void,
  onTerminal: () => void,
): UseJobEventsResult {
  const [connected, setConnected] = useState(false);
  // Callbacks change identity every render; keep them in a ref so the effect
  // does not tear down and restart the stream on every parent render.
  const callbacks = useRef({ onSnapshot, onTerminal });
  callbacks.current = { onSnapshot, onTerminal };

  const jobId = job?.id ?? null;
  const active = job != null && !TERMINAL_STATUSES.includes(job.status);

  useEffect(() => {
    if (!jobId || !active) {
      setConnected(false);
      return;
    }
    const controller = new AbortController();
    let cancelled = false;
    let terminalSeen = false;
    let attempts = 0;

    async function run() {
      while (!cancelled && !terminalSeen) {
        try {
          setConnected(true);
          await streamJobEvents(
            jobId!,
            (snapshot) => {
              callbacks.current.onSnapshot(snapshot.status, snapshot.status_message);
              if (TERMINAL_STATUSES.includes(snapshot.status)) {
                terminalSeen = true;
                callbacks.current.onTerminal();
              }
            },
            controller.signal,
          );
        } catch {
          // Network blip or abort: fall through to the reconnect check.
        }
        if (cancelled || terminalSeen) break;
        attempts += 1;
        if (attempts > MAX_RECONNECT_ATTEMPTS) break;
        setConnected(false);
        await new Promise((resolve) => setTimeout(resolve, RECONNECT_DELAY_MS));
      }
      if (!terminalSeen) setConnected(false);
    }

    void run();
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [jobId, active]);

  return { connected };
}