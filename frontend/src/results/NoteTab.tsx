/** 笔记 tab: note.md rendered as Markdown (react-markdown + typography). */
import { useEffect, useState } from "react";
import ReactMarkdown from "react-markdown";

import { apiErrorMessage } from "../api/client";
import { fetchArtifactText } from "../api/jobs";
import type { ArtifactItem } from "../api/types";
import { EmptyState, Skeleton } from "../components/States";

export function NoteTab({ note }: { note: ArtifactItem | undefined }) {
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

  return (
    <article
      className="prose prose-invert prose-sm max-w-none prose-headings:scroll-mt-20 prose-a:text-sky-400"
      data-testid="note-markdown"
    >
      <ReactMarkdown>{markdown}</ReactMarkdown>
    </article>
  );
}