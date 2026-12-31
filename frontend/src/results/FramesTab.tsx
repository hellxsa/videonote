/**
 * 关键帧 tab: thumbnail grid from the FRAMES artifact meta, lightbox with
 * decoded timestamp + per-frame download. Audio-only jobs get an honest
 * empty state (the frames stage completes with zero frames and no artifact).
 */
import { useEffect, useMemo, useRef, useState } from "react";

import { api } from "../api/client";
import type { ArtifactItem, Job } from "../api/types";
import { EmptyState, Skeleton } from "../components/States";
import { formatTimestamp } from "../utils/time";

const FRAME_NAME_RE = /^frame_(\d+)_(\d{2})\.jpg$/;

/** Decode frame_{mm}_{ss}.jpg to seconds; null when the name is unexpected. */
export function frameSeconds(filename: string): number | null {
  const match = FRAME_NAME_RE.exec(filename);
  if (!match) return null;
  return Number(match[1]) * 60 + Number(match[2]);
}

function basename(path: string): string {
  return path.replace(/\\/g, "/").split("/").pop() ?? path;
}

interface Frame {
  name: string;
  url: string | null; // blob URL once fetched
}

export function FramesTab({ job, frames }: { job: Job; frames: ArtifactItem | undefined }) {
  const names = useMemo(() => {
    if (!frames) return [];
    const list = frames.meta?.frames;
    if (!Array.isArray(list)) return [];
    return list.map((p) => basename(String(p)));
  }, [frames]);

  const [loaded, setLoaded] = useState<Frame[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [selected, setSelected] = useState<number | null>(null);
  // Blob URLs must be revoked on unmount; a ref keeps the cleanup from
  // capturing the initial (null) value of `loaded`.
  const loadedRef = useRef<Frame[]>([]);
  loadedRef.current = loaded ?? [];

  useEffect(() => {
    if (names.length === 0) {
      setLoaded([]);
      return;
    }
    let cancelled = false;
    // Frames are served by the per-frame endpoint (owner-only), so each one
    // is fetched as a blob and handed to the <img> as an object URL.
    Promise.all(
      names.map(async (name): Promise<Frame> => {
        try {
          const res = await api.get(`/jobs/${job.id}/frames/${encodeURIComponent(name)}`, {
            responseType: "blob",
          });
          return { name, url: URL.createObjectURL(res.data as Blob) };
        } catch {
          return { name, url: null };
        }
      }),
    ).then((result) => {
      if (cancelled) {
        result.forEach((f) => f.url && URL.revokeObjectURL(f.url));
        return;
      }
      setLoaded(result);
      if (result.some((f) => f.url == null)) setFailed(true);
    });
    return () => {
      cancelled = true;
    };
  }, [job.id, names]);

  // Revoke blob URLs when the tab unmounts.
  useEffect(() => {
    return () => {
      loadedRef.current.forEach((f) => f.url && URL.revokeObjectURL(f.url));
    };
  }, []);

  if (!frames) {
    return (
      <EmptyState
        title="纯音频内容，无关键帧"
        hint="该任务的内容是纯音频，画面分析阶段没有产生关键帧。"
        icon="🖼️"
      />
    );
  }

  if (loaded == null) {
    return (
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 md:grid-cols-4" data-testid="frames-skeleton">
        {Array.from({ length: 8 }, (_, i) => (
          <Skeleton key={i} className="aspect-video w-full rounded-lg" />
        ))}
      </div>
    );
  }

  if (loaded.length === 0) {
    return <EmptyState title="没有关键帧" hint="关键帧产物存在，但清单为空。" icon="🖼️" />;
  }

  const current = selected != null ? loaded[selected] : null;

  return (
    <div className="space-y-3" data-testid="frames-tab">
      {failed && (
        <p className="rounded-lg border border-yellow-500/40 bg-yellow-950/30 px-3 py-2 text-xs text-yellow-200/90" role="alert">
          部分关键帧加载失败，其余仍可浏览。
        </p>
      )}
      <ul className="grid grid-cols-2 gap-3 sm:grid-cols-3 md:grid-cols-4">
        {loaded.map((frame, index) => {
          const seconds = frameSeconds(frame.name);
          return (
            <li key={frame.name}>
              <button
                type="button"
                onClick={() => frame.url && setSelected(index)}
                disabled={!frame.url}
                className="group block w-full overflow-hidden rounded-lg border border-slate-800 bg-slate-900 transition enabled:hover:border-sky-500/60 disabled:opacity-40"
                data-testid="frame-thumb"
                aria-label={`查看关键帧 ${seconds != null ? formatTimestamp(seconds) : frame.name}`}
              >
                {frame.url ? (
                  <img
                    src={frame.url}
                    alt={frame.name}
                    loading="lazy"
                    className="aspect-video w-full object-cover"
                  />
                ) : (
                  <div className="flex aspect-video items-center justify-center text-xs text-slate-600">
                    加载失败
                  </div>
                )}
                <span className="block px-2 py-1 text-left font-mono text-[11px] text-slate-500 group-hover:text-sky-400">
                  {seconds != null ? formatTimestamp(seconds) : frame.name}
                </span>
              </button>
            </li>
          );
        })}
      </ul>

      {current && (
        <Lightbox
          frame={current}
          index={selected!}
          total={loaded.length}
          onClose={() => setSelected(null)}
          onNavigate={(next) => setSelected(next)}
        />
      )}
    </div>
  );
}

function Lightbox({
  frame,
  index,
  total,
  onClose,
  onNavigate,
}: {
  frame: Frame;
  index: number;
  total: number;
  onClose: () => void;
  onNavigate: (index: number) => void;
}) {
  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") onClose();
      if (event.key === "ArrowLeft" && index > 0) onNavigate(index - 1);
      if (event.key === "ArrowRight" && index < total - 1) onNavigate(index + 1);
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [index, total, onClose, onNavigate]);

  const seconds = frameSeconds(frame.name);

  function download() {
    if (!frame.url) return;
    const anchor = document.createElement("a");
    anchor.href = frame.url;
    anchor.download = frame.name;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/85 p-4"
      role="dialog"
      aria-modal="true"
      aria-label="关键帧预览"
      onClick={onClose}
      data-testid="frame-lightbox"
    >
      <div className="max-h-full w-full max-w-3xl" onClick={(e) => e.stopPropagation()}>
        {frame.url && (
          <img src={frame.url} alt={frame.name} className="mx-auto max-h-[70vh] rounded-lg" />
        )}
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2 text-sm">
          <span className="font-mono text-slate-300">
            {seconds != null ? `[${formatTimestamp(seconds)}]` : frame.name}
            <span className="ml-2 text-xs text-slate-500">
              {index + 1} / {total}
            </span>
          </span>
          <div className="flex gap-2">
            <button
              type="button"
              onClick={() => onNavigate(index - 1)}
              disabled={index === 0}
              className="rounded-lg border border-slate-600 px-3 py-1.5 text-xs text-slate-300 disabled:opacity-40"
            >
              ← 上一张
            </button>
            <button
              type="button"
              onClick={() => onNavigate(index + 1)}
              disabled={index === total - 1}
              className="rounded-lg border border-slate-600 px-3 py-1.5 text-xs text-slate-300 disabled:opacity-40"
            >
              下一张 →
            </button>
            <button
              type="button"
              onClick={download}
              className="rounded-lg bg-sky-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-sky-500"
              data-testid="frame-download"
            >
              下载此帧
            </button>
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-slate-600 px-3 py-1.5 text-xs text-slate-300"
            >
              关闭
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
