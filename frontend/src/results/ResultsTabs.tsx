/**
 * Results view for DONE jobs: four tabs — 转写稿 / 关键帧 / 笔记 / PPT.
 * Artifacts are fetched once here and handed to each tab.
 */
import { useEffect, useState } from "react";

import { apiErrorMessage } from "../api/client";
import { listArtifacts } from "../api/jobs";
import type { ArtifactItem, Job } from "../api/types";
import { Skeleton } from "../components/States";
import { FramesTab } from "./FramesTab";
import { NoteTab } from "./NoteTab";
import { PptTab } from "./PptTab";
import { TranscriptTab } from "./TranscriptTab";

type TabKey = "transcript" | "frames" | "note" | "ppt";

const TABS: readonly (readonly [TabKey, string])[] = [
  ["transcript", "转写稿"],
  ["frames", "关键帧"],
  ["note", "笔记"],
  ["ppt", "PPT"],
];

export function ResultsTabs({ job }: { job: Job }) {
  const [artifacts, setArtifacts] = useState<ArtifactItem[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tab, setTab] = useState<TabKey>("transcript");

  useEffect(() => {
    let cancelled = false;
    listArtifacts(job.id)
      .then((items) => {
        if (!cancelled) setArtifacts(items);
      })
      .catch((err) => {
        if (!cancelled) setError(apiErrorMessage(err));
      });
    return () => {
      cancelled = true;
    };
  }, [job.id]);

  if (error) {
    return (
      <div className="rounded-xl border border-red-500/40 bg-red-950/40 p-4 text-sm text-red-300" role="alert">
        产物加载失败：{error}
      </div>
    );
  }

  if (artifacts == null) {
    return (
      <section data-testid="results-skeleton" aria-label="产物加载中">
        <Skeleton className="h-9 w-72 rounded-lg" />
        <div className="mt-4 space-y-3">
          <Skeleton className="h-48 w-full rounded-xl" />
          <Skeleton className="h-4 w-2/3" />
          <Skeleton className="h-4 w-1/2" />
        </div>
      </section>
    );
  }

  const byKind = new Map(artifacts.map((a) => [a.kind, a]));
  const transcript = byKind.get("transcript_json");
  const frames = byKind.get("frames");
  const note = byKind.get("note_md");
  const pptx = byKind.get("pptx");
  // A DONE video job always carries the FRAMES artifact; audio-only jobs
  // complete the frames stage with zero frames and no artifact. No artifact
  // => no video stream => transcript tab hides the player.
  const hasVideo = frames != null;

  return (
    <section aria-label="任务产物" data-testid="results-tabs">
      <div className="flex gap-1 overflow-x-auto rounded-lg bg-slate-800/60 p-1" role="tablist">
        {TABS.map(([key, label]) => (
          <button
            key={key}
            type="button"
            role="tab"
            aria-selected={tab === key}
            onClick={() => setTab(key)}
            className={`whitespace-nowrap rounded-md px-4 py-1.5 text-sm transition ${
              tab === key
                ? "bg-slate-950 font-medium text-white shadow"
                : "text-slate-400 hover:text-slate-200"
            }`}
            data-testid={`tab-${key}`}
          >
            {label}
          </button>
        ))}
      </div>
      <div className="mt-4">
        {tab === "transcript" && (
          <TranscriptTab job={job} transcript={transcript} artifacts={artifacts} hasVideo={hasVideo} />
        )}
        {tab === "frames" && <FramesTab job={job} frames={frames} />}
        {tab === "note" && <NoteTab note={note} title={job.title || job.source_ref} />}
        {tab === "ppt" && <PptTab pptx={pptx} />}
      </div>
    </section>
  );
}