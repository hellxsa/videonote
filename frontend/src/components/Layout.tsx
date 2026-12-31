/** App shell for authenticated pages: header, health dot, logout. */
import { useEffect, useState } from "react";
import { Link, Outlet } from "react-router-dom";

import { useAuth } from "../auth/AuthContext";

type Health = "checking" | "ok" | "down";

function useHealth(): Health {
  const [health, setHealth] = useState<Health>("checking");
  useEffect(() => {
    let cancelled = false;
    async function check() {
      try {
        const res = await fetch("/healthz");
        if (!cancelled) setHealth(res.ok ? "ok" : "down");
      } catch {
        if (!cancelled) setHealth("down");
      }
    }
    void check();
    const timer = setInterval(check, 15_000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, []);
  return health;
}

const HEALTH_DOT: Record<Health, string> = {
  checking: "bg-yellow-400",
  ok: "bg-emerald-400",
  down: "bg-red-500",
};

export function Layout() {
  const { email, logout } = useAuth();
  const health = useHealth();

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <header className="sticky top-0 z-40 border-b border-slate-800 bg-slate-950/90 backdrop-blur">
        <div className="mx-auto flex max-w-4xl items-center justify-between gap-3 px-4 py-3">
          <Link to="/" className="flex items-center gap-2">
            <span className="text-lg font-bold tracking-tight">
              Video<span className="text-sky-400">Note</span>
            </span>
            <span className="hidden text-xs text-slate-500 sm:inline">视频笔记</span>
          </Link>
          <div className="flex items-center gap-3 text-xs">
            <span
              className="flex items-center gap-1.5 text-slate-500"
              title={health === "ok" ? "后端服务正常" : health === "down" ? "后端服务不可用" : "检查中"}
            >
              <span className={`h-2 w-2 rounded-full ${HEALTH_DOT[health]}`} aria-hidden />
              <span className="hidden sm:inline">
                {health === "ok" ? "服务正常" : health === "down" ? "服务不可用" : "连接中"}
              </span>
            </span>
            <Link
              to="/settings"
              className="rounded-lg border border-slate-700 px-3 py-1.5 text-slate-300 transition hover:border-slate-500 hover:text-white"
            >
              设置
            </Link>
            {email && <span className="hidden max-w-40 truncate text-slate-400 sm:inline">{email}</span>}
            <button
              type="button"
              onClick={logout}
              className="rounded-lg border border-slate-700 px-3 py-1.5 text-slate-300 transition hover:border-slate-500 hover:text-white"
            >
              退出登录
            </button>
          </div>
        </div>
      </header>
      <main className="mx-auto max-w-4xl px-4 py-6">
        <Outlet />
      </main>
    </div>
  );
}