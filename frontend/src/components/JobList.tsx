/** Task list: newest first, simple offset pagination, per-row status. */
import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";

import { apiErrorMessage } from "../api/client";
import { listJobs } from "../api/jobs";
import type { Job } from "../api/types";
import { formatDateTime, formatDuration, relativeTime } from "../utils/time";
import { EmptyState, JobListSkeleton } from "./States";
import { StatusBadge, platformLabel } from "./StatusBadge";

const PAGE_SIZE = 20;

export function JobList({ refreshKey = 0 }: { refreshKey?: number }) {
  const [jobs, setJobs] = useState<Job[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [offset, setOffset] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);

  const load = useCallback(async (nextOffset: number, append: boolean) => {
    if (append) setLoadingMore(true);
    try {
      const res = await listJobs(PAGE_SIZE, nextOffset);
      setJobs((prev) => (append && prev ? [...prev, ...res.items] : res.items));
      setOffset(nextOffset + res.items.length);
      setHasMore(res.items.length === PAGE_SIZE);
      setError(null);
    } catch (err) {
      setError(apiErrorMessage(err));
    } finally {
      setLoadingMore(false);
    }
  }, []);

  // Reload when the mount changes or a job was just created elsewhere.
  useEffect(() => {
    setJobs(null);
    void load(0, false);
  }, [load, refreshKey]);

  if (error && jobs == null) {
    return (
      <div className="rounded-xl border border-red-500/40 bg-red-950/40 p-4 text-sm text-red-300" role="alert">
        <p>{error}</p>
        <button
          type="button"
          onClick={() => void load(0, false)}
          className="mt-2 rounded-lg border border-red-500/50 px-3 py-1.5 text-xs hover:bg-red-500/10"
        >
          重试
        </button>
      </div>
    );
  }

  if (jobs == null) return <JobListSkeleton />;

  if (jobs.length === 0) {
    return (
      <EmptyState
        title="还没有任务"
        hint="在上方粘贴视频链接，或拖入音视频文件，开始生成转写稿、关键帧、笔记与 PPT。"
        icon="🎬"
      />
    );
  }

  return (
    <div className="space-y-3">
      <ul className="space-y-3" data-testid="job-list">
        {jobs.map((job) => (
          <li key={job.id}>
            <Link
              to={`/jobs/${job.id}`}
              className="block rounded-xl border border-slate-800 bg-slate-900/60 p-4 transition hover:border-slate-600"
              data-testid="job-row"
            >
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <p className="truncate text-sm font-medium text-slate-100">
                    {job.title || job.source_ref}
                  </p>
                  <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-slate-500">
                    <span className="rounded bg-slate-800 px-1.5 py-0.5 text-slate-400">
                      {platformLabel(job.platform, job.source_type)}
                    </span>
                    {job.duration_s != null && <span>{formatDuration(job.duration_s)}</span>}
                    <span title={formatDateTime(job.created_at)}>
                      {relativeTime(job.created_at)}
                    </span>
                  </p>
                </div>
                <StatusBadge status={job.status} />
              </div>
            </Link>
          </li>
        ))}
      </ul>
      {hasMore && (
        <button
          type="button"
          disabled={loadingMore}
          onClick={() => void load(offset, true)}
          className="w-full rounded-lg border border-slate-700 px-4 py-2 text-sm text-slate-300 transition hover:border-slate-500 disabled:opacity-50"
        >
          {loadingMore ? "加载中…" : "加载更多"}
        </button>
      )}
    </div>
  );
}