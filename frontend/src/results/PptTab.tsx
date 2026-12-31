/**
 * PPT tab: download card when a deck artifact exists (slide count / theme /
 * token usage from PPTX meta), honest empty state when it does not. DONE
 * corpus jobs created before the PPT stage landed have no deck — that is a
 * data state, not an error, so the empty state says so plainly.
 */
import { useState } from "react";

import { apiErrorMessage, downloadArtifact } from "../api/client";
import type { ArtifactItem } from "../api/types";
import { EmptyState } from "../components/States";
import { useToast } from "../components/Toast";
import { formatBytes } from "../utils/time";

function metaNumber(meta: Record<string, unknown>, key: string): number | null {
  const value = meta?.[key];
  return typeof value === "number" ? value : null;
}

function metaString(meta: Record<string, unknown>, key: string): string | null {
  const value = meta?.[key];
  return typeof value === "string" && value ? value : null;
}

export function PptTab({ pptx }: { pptx: ArtifactItem | undefined }) {
  const [busy, setBusy] = useState(false);
  const toast = useToast();

  if (!pptx) {
    return (
      <EmptyState
        title="PPT 尚未生成"
        hint="该任务完成时没有生成演示文稿产物。PPT 阶段依赖 LLM 服务，服务可用时创建的任务会包含 PPT 产物。"
        icon="📊"
      />
    );
  }

  const meta = pptx.meta ?? {};
  const slides = metaNumber(meta, "slides");
  const theme = metaString(meta, "theme");
  const model = metaString(meta, "model");
  const totalTokens = metaNumber(meta, "total_tokens");

  async function download() {
    if (!pptx || busy) return;
    setBusy(true);
    try {
      await downloadArtifact(pptx.download_url, "deck.pptx");
    } catch (err) {
      toast.error(apiErrorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-5" data-testid="ppt-card">
      <div className="flex items-start gap-4">
        <span className="text-3xl" aria-hidden>
          📊
        </span>
        <div className="min-w-0 flex-1">
          <p className="text-sm font-medium text-slate-100">deck.pptx</p>
          <p className="mt-0.5 text-xs text-slate-500">
            PowerPoint 演示文稿 · {formatBytes(pptx.size_bytes)}
          </p>
          <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-1.5 text-xs sm:grid-cols-4">
            {slides != null && (
              <div>
                <dt className="text-slate-500">页数</dt>
                <dd className="text-slate-200">{slides} 页</dd>
              </div>
            )}
            {theme && (
              <div>
                <dt className="text-slate-500">主题</dt>
                <dd className="text-slate-200">{theme}</dd>
              </div>
            )}
            {totalTokens != null && (
              <div>
                <dt className="text-slate-500">Token 用量</dt>
                <dd className="text-slate-200">{totalTokens.toLocaleString()}</dd>
              </div>
            )}
            {model && (
              <div className="min-w-0">
                <dt className="text-slate-500">模型</dt>
                <dd className="truncate text-slate-200" title={model}>
                  {model}
                </dd>
              </div>
            )}
          </dl>
          <button
            type="button"
            onClick={() => void download()}
            disabled={busy}
            className="mt-4 rounded-lg bg-sky-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-sky-500 disabled:opacity-50"
            data-testid="ppt-download"
          >
            {busy ? "下载中…" : "下载 .pptx"}
          </button>
        </div>
      </div>
    </div>
  );
}