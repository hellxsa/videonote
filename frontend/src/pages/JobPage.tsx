/**
 * Job detail: live SSE progress timeline, actions (cancel/retry), terminal
 * states, and — when DONE — the four-tab results view.
 */
import { useCallback, useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";

import { apiErrorMessage } from "../api/client";
import { cancelJob, getJob, retryJob } from "../api/jobs";
import { isActiveStatus, type Job } from "../api/types";
import { useJobEvents } from "../hooks/useJobEvents";
import { PageSkeleton } from "../components/States";
import { StatusBadge, platformLabel } from "../components/StatusBadge";
import { Timeline } from "../components/Timeline";
import { useToast } from "../components/Toast";
import { formatDateTime, formatDuration, relativeTime } from "../utils/time";
import { ResultsTabs } from "../results/ResultsTabs";

export function JobPage() {
  const { jobId } = useParams<{ jobId: string }>();
  const [job, setJob] = useState<Job | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionBusy, setActionBusy] = useState(false);
  const toast = useToast();

  const fetchJob = useCallback(async () => {
    if (!jobId) return;
    try {
      const next = await getJob(jobId);
      setJob(next);
      setLoadError(null);
    } catch (err) {
      setLoadError(apiErrorMessage(err));
    }
  }, [jobId]);

  useEffect(() => {
    setJob(null);
    void fetchJob();
  }, [fetchJob]);

  // SSE snapshots keep the header/timeline live; a terminal snapshot triggers
  // one authoritative refetch (error_code, title, duration_s all settle).
  const { connected } = useJobEvents(
    job,
    useCallback((status, message) => {
      setJob((prev) => (prev ? { ...prev, status, status_message: message } : prev));
    }, []),
    useCallback(() => {
      void fetchJob();
    }, [fetchJob]),
  );

  async function handleCancel() {
    if (!job || actionBusy) return;
    setActionBusy(true);
    try {
      const updated = await cancelJob(job.id);
      setJob(updated);
      toast.success("已发送取消请求。");
    } catch (err) {
      // 409 illegal_transition: the job finished/failed while we were asking.
      toast.error(apiErrorMessage(err));
      void fetchJob();
    } finally {
      setActionBusy(false);
    }
  }

  async function handleRetry() {
    if (!job || actionBusy) return;
    setActionBusy(true);
    try {
      const updated = await retryJob(job.id);
      setJob(updated);
      toast.success("任务已重新排队。");
    } catch (err) {
      toast.error(apiErrorMessage(err));
    } finally {
      setActionBusy(false);
    }
  }

  if (loadError) {
    return (
      <div className="rounded-xl border border-red-500/40 bg-red-950/40 p-4 text-sm text-red-300" role="alert">
        <p>{loadError}</p>
        <button
          type="button"
          onClick={() => void fetchJob()}
          className="mt-2 rounded-lg border border-red-500/50 px-3 py-1.5 text-xs hover:bg-red-500/10"
        >
          重试
        </button>
      </div>
    );
  }

  if (!job) return <PageSkeleton />;

  const active = isActiveStatus(job.status);
  const duration = formatDuration(job.duration_s);

  return (
    <div className="space-y-6">
      <div>
        <Link to="/" className="text-xs text-slate-500 hover:text-slate-300">
          ← 返回任务列表
        </Link>
        <div className="mt-2 flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0">
            <h1 className="break-words text-lg font-semibold" data-testid="job-title">
              {job.title || job.source_ref}
            </h1>
            <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-slate-500">
              <span className="rounded bg-slate-800 px-1.5 py-0.5 text-slate-400">
                {platformLabel(job.platform, job.source_type)}
              </span>
              <span title={formatDateTime(job.created_at)}>
                创建于 {relativeTime(job.created_at)}
              </span>
              {duration && <span>时长 {duration}</span>}
            </p>
            {job.source_type === "url" && (
              <p className="mt-1 max-w-full truncate text-xs text-slate-600" title={job.source_ref}>
                {job.source_ref}
              </p>
            )}
          </div>
          <StatusBadge status={job.status} />
        </div>
      </div>

      {/* Terminal-state banners */}
      {job.status === "failed" && (
        <div
          className="rounded-xl border border-red-500/40 bg-red-950/40 p-4"
          role="alert"
          data-testid="failed-banner"
        >
          <p className="text-sm font-medium text-red-300">任务失败</p>
          {/* _job_dict does not serialize error_detail separately; the runner
              embeds the same detail text into status_message. */}
          {job.error_code && (
            <p className="mt-1 text-xs text-red-400/80">错误码：{job.error_code}</p>
          )}
          {job.status_message && (
            <p className="mt-1 break-words text-xs leading-relaxed text-red-200/90">
              {job.status_message}
            </p>
          )}
          <button
            type="button"
            onClick={() => void handleRetry()}
            disabled={actionBusy}
            className="mt-3 rounded-lg bg-red-600/80 px-4 py-2 text-sm font-medium text-white transition hover:bg-red-500 disabled:opacity-50"
            data-testid="retry-button"
          >
            {actionBusy ? "处理中…" : "重试任务"}
          </button>
        </div>
      )}
      {job.status === "cancelled" && (
        <div
          className="rounded-xl border border-zinc-600/50 bg-zinc-800/40 p-4"
          data-testid="cancelled-banner"
        >
          <p className="text-sm font-medium text-zinc-200">任务已取消</p>
          {job.status_message && (
            <p className="mt-1 text-xs text-zinc-400">{job.status_message}</p>
          )}
        </div>
      )}

      {/* Progress card */}
      <section className="rounded-2xl border border-slate-800 bg-slate-900/60 p-5">
        <div className="mb-4 flex items-center justify-between gap-3">
          <h2 className="text-sm font-medium text-slate-300">处理进度</h2>
          {active && (
            <span className="flex items-center gap-1.5 text-xs text-slate-500">
              <span
                className={`h-1.5 w-1.5 rounded-full ${connected ? "bg-emerald-400" : "bg-yellow-400"}`}
                aria-hidden
              />
              {connected ? "实时连接" : "连接中…"}
            </span>
          )}
        </div>
        <Timeline status={job.status} />
        {job.status_message && (
          <p
            className="mt-3 rounded-lg bg-slate-950/60 px-3 py-2 text-xs text-slate-400"
            data-testid="status-message"
          >
            {job.status_message}
          </p>
        )}
        {active && (
          <button
            type="button"
            onClick={() => void handleCancel()}
            disabled={actionBusy}
            className="mt-4 rounded-lg border border-slate-600 px-4 py-2 text-sm text-slate-300 transition hover:border-red-500/60 hover:text-red-300 disabled:opacity-50"
            data-testid="cancel-button"
          >
            {actionBusy ? "处理中…" : "取消任务"}
          </button>
        )}
      </section>

      {/* Results */}
      {job.status === "done" && <ResultsTabs job={job} />}
    </div>
  );
}