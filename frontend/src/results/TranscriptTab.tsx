/**
 * 转写稿 tab: timestamped segment list + source-video player with seek
 * linkage (plan: 时间轴播放器联动). Export links for SRT/VTT/JSON.
 *
 * The <video> element cannot attach the Authorization header to its own
 * requests, so the media endpoint is fetched (owner-only, Range-capable) and
 * handed to the player as a blob object URL.
 */
import { useEffect, useRef, useState } from "react";

import { apiErrorMessage, downloadArtifact } from "../api/client";
import { fetchArtifactJson, fetchMediaBlobUrl } from "../api/jobs";
import type { ArtifactItem, Job, TranscriptJson } from "../api/types";
import { EmptyState, Skeleton } from "../components/States";
import { useToast } from "../components/Toast";
import { formatTimestamp } from "../utils/time";

export function TranscriptTab({
  job,
  transcript,
  artifacts,
  hasVideo,
}: {
  job: Job;
  transcript: ArtifactItem | undefined;
  artifacts: ArtifactItem[];
  hasVideo: boolean;
}) {
  const [data, setData] = useState<TranscriptJson | null>(null);
  const [error, setError] = useState<string | null>(null);
  const videoRef = useRef<HTMLVideoElement>(null);
  const [videoState, setVideoState] = useState<"idle" | "loading" | "ready" | "error">(
    hasVideo ? "loading" : "idle",
  );
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const toast = useToast();

  // Transcript content.
  useEffect(() => {
    if (!transcript) return;
    let cancelled = false;
    fetchArtifactJson<TranscriptJson>(transcript.download_url)
      .then((json) => {
        if (!cancelled) setData(json);
      })
      .catch((err) => {
        if (!cancelled) setError(apiErrorMessage(err));
      });
    return () => {
      cancelled = true;
    };
  }, [transcript]);

  // Source media as blob URL (only when the job has a video stream).
  useEffect(() => {
    if (!hasVideo) return;
    let cancelled = false;
    let url: string | null = null;
    fetchMediaBlobUrl(job.id)
      .then((objectUrl) => {
        if (cancelled) {
          URL.revokeObjectURL(objectUrl);
          return;
        }
        url = objectUrl;
        setBlobUrl(objectUrl);
        setVideoState("ready");
      })
      .catch(() => {
        if (!cancelled) setVideoState("error");
      });
    return () => {
      cancelled = true;
      if (url) URL.revokeObjectURL(url);
    };
  }, [job.id, hasVideo]);

  function seekTo(seconds: number) {
    const video = videoRef.current;
    if (!video) return;
    video.currentTime = seconds;
    void video.play().catch(() => undefined); // autoplay may be blocked; seek still applies
  }

  async function exportArtifact(kind: "srt" | "vtt" | "transcript_json") {
    const artifact = artifacts.find((a) => a.kind === kind);
    if (!artifact) return;
    const names = { srt: "transcript.srt", vtt: "transcript.vtt", transcript_json: "transcript.json" };
    try {
      await downloadArtifact(artifact.download_url, names[kind]);
    } catch (err) {
      toast.error(apiErrorMessage(err));
    }
  }

  if (!transcript) {
    return <EmptyState title="转写稿尚未生成" hint="该任务没有转写稿产物。" icon="📄" />;
  }

  if (error) {
    return (
      <div className="rounded-xl border border-red-500/40 bg-red-950/40 p-4 text-sm text-red-300" role="alert">
        转写稿加载失败：{error}
      </div>
    );
  }

  if (!data) {
    return (
      <div className="space-y-3" data-testid="transcript-skeleton">
        <Skeleton className="h-56 w-full rounded-xl" />
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-5/6" />
        <Skeleton className="h-4 w-2/3" />
      </div>
    );
  }

  const segments = data.segments ?? [];

  return (
    <div className="space-y-4" data-testid="transcript-tab">
      {/* Export row */}
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <span className="text-slate-500">导出：</span>
        {(
          [
            ["srt", "SRT"],
            ["vtt", "VTT"],
            ["transcript_json", "JSON"],
          ] as const
        ).map(([kind, label]) => (
          <button
            key={kind}
            type="button"
            onClick={() => void exportArtifact(kind)}
            className="rounded-lg border border-slate-700 px-2.5 py-1 text-slate-300 transition hover:border-slate-500"
          >
            {label}
          </button>
        ))}
        {data.language && <span className="ml-auto text-slate-600">语言：{data.language}</span>}
      </div>

      <div className="grid gap-4 lg:grid-cols-[minmax(0,380px)_minmax(0,1fr)]">
        {/* Player */}
        <div>
          {hasVideo && videoState === "loading" && (
            <Skeleton className="aspect-video w-full rounded-xl" />
          )}
          {hasVideo && videoState === "error" && (
            <div className="rounded-xl border border-yellow-500/40 bg-yellow-950/30 p-4 text-xs text-yellow-200/90">
              源视频加载失败，转写稿仍可正常阅读与导出。
            </div>
          )}
          {hasVideo && videoState === "ready" && blobUrl && (
            // eslint-disable-next-line jsx-a11y/media-has-caption -- source media, captions come as SRT/VTT exports
            <video
              ref={videoRef}
              src={blobUrl}
              controls
              preload="metadata"
              className="w-full rounded-xl border border-slate-800 bg-black"
              data-testid="video-player"
            />
          )}
          {!hasVideo && (
            <p className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 text-xs text-slate-500">
              纯音频内容，无视频播放器。
            </p>
          )}
        </div>

        {/* Segment list */}
        <div>
          {segments.length === 0 ? (
            <EmptyState title="转写稿为空" hint="该转写不含任何片段。" icon="📄" />
          ) : (
            <ol className="max-h-[32rem] space-y-1 overflow-y-auto pr-1" data-testid="transcript-segments">
              {segments.map((seg, index) => (
                <li key={index}>
                  <button
                    type="button"
                    onClick={() => seekTo(seg.start)}
                    disabled={!hasVideo || videoState !== "ready"}
                    className="flex w-full gap-3 rounded-lg px-2 py-1.5 text-left transition enabled:hover:bg-slate-800/60 disabled:cursor-default"
                    data-testid="transcript-segment"
                    title={hasVideo ? "跳转到此时间点" : undefined}
                  >
                    <span className="shrink-0 pt-0.5 font-mono text-xs text-sky-400/90">
                      [{formatTimestamp(seg.start)}]
                    </span>
                    <span className="whitespace-pre-wrap break-words text-sm leading-relaxed text-slate-300">
                      {seg.text}
                    </span>
                  </button>
                </li>
              ))}
            </ol>
          )}
        </div>
      </div>
    </div>
  );
}