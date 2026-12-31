/** Login / register page. JWT stored in localStorage (see api/client.ts). */
import { useState } from "react";
import { Navigate, useLocation } from "react-router-dom";

import { apiErrorMessage } from "../api/client";
import { register } from "../api/auth";
import { useAuth } from "../auth/AuthContext";

type Mode = "login" | "register";

export function LoginPage() {
  const { token, login } = useAuth();
  const [mode, setMode] = useState<Mode>("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const location = useLocation();

  if (token) {
    const from = (location.state as { from?: string } | null)?.from ?? "/";
    return <Navigate to={from} replace />;
  }

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (busy) return;
    setError(null);
    if (mode === "register" && password !== confirm) {
      setError("两次输入的密码不一致。");
      return;
    }
    if (mode === "register" && password.length < 8) {
      setError("密码至少 8 位。");
      return;
    }
    setBusy(true);
    try {
      if (mode === "register") {
        await register(email.trim(), password);
        // Registration returns no token; log the fresh account straight in.
      }
      await login(email.trim(), password);
      // AuthContext flip makes the token guard below redirect.
    } catch (err) {
      setError(apiErrorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-slate-950 px-4 text-slate-100">
      <div className="w-full max-w-sm">
        <div className="mb-8 text-center">
          <h1 className="text-3xl font-bold tracking-tight">
            Video<span className="text-sky-400">Note</span>
          </h1>
          <p className="mt-2 text-sm text-slate-500">视频 → 转写稿 · 关键帧 · 笔记 · PPT</p>
        </div>
        <div className="rounded-2xl border border-slate-800 bg-slate-900/60 p-6">
          <div className="mb-5 flex gap-1 rounded-lg bg-slate-800/60 p-1" role="tablist">
            {(
              [
                ["login", "登录"],
                ["register", "注册"],
              ] as const
            ).map(([value, label]) => (
              <button
                key={value}
                type="button"
                role="tab"
                aria-selected={mode === value}
                onClick={() => {
                  setMode(value);
                  setError(null);
                }}
                className={`flex-1 rounded-md px-3 py-1.5 text-sm transition ${
                  mode === value
                    ? "bg-slate-950 font-medium text-white shadow"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
          <form onSubmit={submit} className="space-y-4">
            <label className="block">
              <span className="mb-1.5 block text-xs text-slate-400">邮箱</span>
              <input
                type="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                autoComplete="email"
                required
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2.5 text-sm placeholder:text-slate-600 focus:border-sky-500 focus:outline-none"
                placeholder="you@example.com"
                data-testid="email-input"
              />
            </label>
            <label className="block">
              <span className="mb-1.5 block text-xs text-slate-400">密码</span>
              <input
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                autoComplete={mode === "login" ? "current-password" : "new-password"}
                required
                minLength={mode === "register" ? 8 : undefined}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2.5 text-sm placeholder:text-slate-600 focus:border-sky-500 focus:outline-none"
                data-testid="password-input"
              />
            </label>
            {mode === "register" && (
              <label className="block">
                <span className="mb-1.5 block text-xs text-slate-400">确认密码</span>
                <input
                  type="password"
                  value={confirm}
                  onChange={(e) => setConfirm(e.target.value)}
                  autoComplete="new-password"
                  required
                  minLength={8}
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2.5 text-sm placeholder:text-slate-600 focus:border-sky-500 focus:outline-none"
                  data-testid="confirm-input"
                />
              </label>
            )}
            {error && (
              <p className="rounded-lg border border-red-500/40 bg-red-950/50 px-3 py-2 text-xs text-red-300" role="alert" data-testid="auth-error">
                {error}
              </p>
            )}
            <button
              type="submit"
              disabled={busy}
              className="w-full rounded-lg bg-sky-600 px-4 py-2.5 text-sm font-medium text-white transition hover:bg-sky-500 disabled:opacity-50"
              data-testid="auth-submit"
            >
              {busy ? "处理中…" : mode === "login" ? "登录" : "注册并登录"}
            </button>
          </form>
        </div>
        <p className="mt-4 text-center text-xs text-slate-600">
          MVP：邮箱密码 + JWT，无第三方登录。
        </p>
      </div>
    </div>
  );
}