/** LLM 网关设置页（2026-12-31）。
 *
 * 界面配置的网关优先级高于 .env（build_job_config 按任务解析，DB 优先），
 * 保存后下一个任务即生效，无需重启。API key 只写不读：后端仅返回掩码，
 * 输入框留空表示保持已存 key 不变。
 */
import { useEffect, useState } from "react";

import { getLlmConfig, putLlmConfig } from "../api/llmConfig";

type Status = { kind: "ok" | "err"; text: string } | null;

export function SettingsPage() {
  const [loading, setLoading] = useState(true);
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [model, setModel] = useState("");
  const [maxContext, setMaxContext] = useState("131072");
  const [masked, setMasked] = useState("");
  const [configured, setConfigured] = useState(false);
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState<Status>(null);

  useEffect(() => {
    getLlmConfig()
      .then((cfg) => {
        setBaseUrl(cfg.base_url);
        setModel(cfg.model);
        setMasked(cfg.api_key_masked);
        setConfigured(cfg.configured);
        setMaxContext(String(cfg.max_context_tokens || 131072));
      })
      .catch(() => setStatus({ kind: "err", text: "加载配置失败，请确认已登录" }))
      .finally(() => setLoading(false));
  }, []);

  async function onSave(e: React.FormEvent) {
    e.preventDefault();
    setSaving(true);
    setStatus(null);
    try {
      const res = await putLlmConfig({
        base_url: baseUrl.trim(),
        api_key: apiKey,
        model: model.trim(),
        max_context_tokens: Number(maxContext) || 131072,
      });
      setMasked(res.api_key_masked);
      setConfigured(res.configured);
      setApiKey(""); // 保存后不保留明文 key
      setStatus({ kind: "ok", text: "已保存——下一个任务即生效，无需重启" });
    } catch (err) {
      const text = err instanceof Error ? err.message : "未知错误";
      setStatus({ kind: "err", text: `保存失败：${text}` });
    } finally {
      setSaving(false);
    }
  }

  const inputCls =
    "w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-slate-100 " +
    "placeholder:text-slate-600 focus:border-sky-500 focus:outline-none";

  return (
    <div className="mx-auto max-w-xl">
      <div className="mb-4 flex items-center justify-between">
        <h1 className="text-xl font-bold">LLM 网关设置</h1>
        <span
          className={`rounded-full px-2.5 py-1 text-xs ${
            configured
              ? "bg-emerald-500/15 text-emerald-400"
              : "bg-amber-500/15 text-amber-400"
          }`}
        >
          {configured ? "已配置" : "未配置"}
        </span>
      </div>

      <p className="mb-4 text-xs leading-relaxed text-slate-500">
        此处配置优先于服务器 .env（VNS_LLM_*）。保存后对下一个任务生效，无需重启服务。
        API key 仅写入不回显；留空表示保持不变。
      </p>

      {loading ? (
        <p className="text-sm text-slate-500">加载中…</p>
      ) : (
        <form onSubmit={onSave} className="space-y-4">
          <div>
            <label className="mb-1 block text-xs text-slate-400" htmlFor="llm-base-url">
              Base URL
            </label>
            <input
              id="llm-base-url"
              className={inputCls}
              value={baseUrl}
              onChange={(e) => setBaseUrl(e.target.value)}
              placeholder="http://192.168.31.110:8082/v1"
              required
            />
          </div>

          <div>
            <label className="mb-1 block text-xs text-slate-400" htmlFor="llm-api-key">
              API key {masked && <span className="text-slate-600">（当前：{masked}）</span>}
            </label>
            <input
              id="llm-api-key"
              type="password"
              className={inputCls}
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              placeholder={masked ? "留空保持不变" : "输入 API key"}
              autoComplete="off"
            />
          </div>

          <div>
            <label className="mb-1 block text-xs text-slate-400" htmlFor="llm-model">
              模型
            </label>
            <input
              id="llm-model"
              className={inputCls}
              value={model}
              onChange={(e) => setModel(e.target.value)}
              placeholder="Qwen4-35B-A3B GSQ-RCO Q4_K_S DFlash2"
              required
            />
          </div>

          <div>
            <label className="mb-1 block text-xs text-slate-400" htmlFor="llm-context">
              上下文窗口（tokens）
            </label>
            <input
              id="llm-context"
              type="number"
              min={4096}
              max={2000000}
              step={1024}
              className={inputCls}
              value={maxContext}
              onChange={(e) => setMaxContext(e.target.value)}
              required
            />
            <p className="mt-1 text-[11px] text-slate-600">
              128k = 131072。转写分块预算 = 上下文 − 32768 余量；越长单次调用吞下的转写越多。
            </p>
          </div>

          {status && (
            <p
              className={`text-xs ${status.kind === "ok" ? "text-emerald-400" : "text-rose-400"}`}
              role="status"
            >
              {status.text}
            </p>
          )}

          <button
            type="submit"
            disabled={saving}
            className="rounded-lg bg-sky-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-sky-500 disabled:opacity-50"
          >
            {saving ? "保存中…" : "保存"}
          </button>
        </form>
      )}
    </div>
  );
}