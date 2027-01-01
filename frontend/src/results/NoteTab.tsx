/** 笔记 tab: note.md rendered as Markdown (react-markdown + typography).
 *  2027-01-01: 「导出 Markdown」按钮——已加载的笔记文本经认证 API 取回，
 *  Blob 下载为 {任务标题}.md（auth header 走 axios 实例，普通 <a> 带不上）。 */
import { useEffect, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import { apiErrorMessage, downloadArtifact } from "../api/client";
import { fetchArtifactText } from "../api/jobs";
import type { ArtifactItem } from "../api/types";
import { EmptyState, Skeleton } from "../components/States";

export function NoteTab({
  note,
  title,
}: {
  note: ArtifactItem | undefined;
  title?: string;
}) {
  const [markdown, setMarkdown] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!note) return;
    let cancelled = false;
    fetchArtifactText(note.download_url)
      .then((text) => {
        if (!cancelled) setMarkdown(text);
      })
      .catch((err) => {
        if (!cancelled) setError(apiErrorMessage(err));
      });
    return () => {
      cancelled = true;
    };
  }, [note]);

  if (!note) {
    return (
      <EmptyState
        title="笔记尚未生成"
        hint="该任务没有笔记产物。笔记生成依赖 LLM 服务。"
        icon="📝"
      />
    );
  }

  if (error) {
    return (
      <div className="rounded-xl border border-red-500/40 bg-red-950/40 p-4 text-sm text-red-300" role="alert">
        笔记加载失败：{error}
      </div>
    );
  }

  if (markdown == null) {
    return (
      <div className="space-y-3" data-testid="note-skeleton">
        <Skeleton className="h-6 w-1/3" />
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-5/6" />
        <Skeleton className="h-4 w-4/6" />
        <Skeleton className="h-4 w-full" />
      </div>
    );
  }

  function exportMarkdown() {
    if (!note) return;
    const stem =
      (title || "note")
        .replace(/[\\/:*?"<>|\u0000-\u001f]/g, "_")
        .trim()
        .slice(0, 100) || "note";
    void downloadArtifact(note.download_url, `${stem}.md`);
  }

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between gap-3">
        <span className="text-xs text-slate-500">笔记（Markdown 渲染）</span>
        <button
          type="button"
          onClick={exportMarkdown}
          data-testid="note-export"
          className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-300 transition hover:border-sky-500 hover:text-white"
        >
          导出 Markdown
        </button>
      </div>
      <article
        className="prose prose-invert prose-sm max-w-none prose-headings:scroll-mt-20 prose-a:text-sky-400"
        data-testid="note-markdown"
      >
        <ReactMarkdown remarkPlugins={[remarkGfm]}>{markdown}</ReactMarkdown>
      </article>
    </div>
  );
}