import { useEffect, useState } from "react";

type Health = "checking" | "ok" | "down";

/** Polls /healthz (proxied to the backend in dev) every 5 seconds. */
function useHealth(): { state: Health; detail: string } {
  const [health, setHealth] = useState<{ state: Health; detail: string }>({
    state: "checking",
    detail: "",
  });

  useEffect(() => {
    let cancelled = false;

    async function check() {
      try {
        const res = await fetch("/healthz");
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const body = (await res.json()) as { status?: string; version?: string };
        if (!cancelled) {
          setHealth({ state: "ok", detail: body.status ?? "ok" });
        }
      } catch {
        if (!cancelled) {
          setHealth({ state: "down", detail: "backend unreachable" });
        }
      }
    }

    void check();
    const timer = setInterval(check, 5000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, []);

  return health;
}

const HEALTH_STYLES: Record<Health, { dot: string; label: string }> = {
  checking: { dot: "bg-yellow-400", label: "Checking backend…" },
  ok: { dot: "bg-green-500", label: "Backend healthy" },
  down: { dot: "bg-red-500", label: "Backend unreachable" },
};

export default function App() {
  const { state, detail } = useHealth();
  const style = HEALTH_STYLES[state];

  return (
    <div className="flex min-h-screen flex-col items-center justify-center gap-6 bg-slate-950 text-slate-100">
      <main className="flex flex-col items-center gap-4">
        <h1 className="text-5xl font-bold tracking-tight">VideoNote</h1>
        <p className="text-lg text-slate-400">WP-8 builds the real UI</p>
        <div className="mt-4 flex items-center gap-2 rounded-full border border-slate-700 px-4 py-2 text-sm">
          <span className={`h-2.5 w-2.5 rounded-full ${style.dot}`} />
          <span>{style.label}</span>
          {state === "ok" && detail ? (
            <span className="text-slate-500">({detail})</span>
          ) : null}
        </div>
      </main>
      <footer className="text-xs text-slate-600">
        scaffold: WP-0 · vite dev proxy → localhost:8000
      </footer>
    </div>
  );
}
