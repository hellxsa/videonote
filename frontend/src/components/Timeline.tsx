/** Pipeline progress timeline: the 7 stages with Chinese labels. */
import { PIPELINE_STAGES, STATUS_LABELS } from "./StatusBadge";
import type { JobStatus } from "../api/types";

/** Index of the stage the job is currently at (-1 for terminal-non-done). */
function stageIndex(status: JobStatus): number {
  return PIPELINE_STAGES.indexOf(status);
}

export function Timeline({ status }: { status: JobStatus }) {
  const current = stageIndex(status);
  const failed = status === "failed";
  const cancelled = status === "cancelled";

  return (
    <ol className="flex flex-col gap-0" aria-label="处理进度">
      {PIPELINE_STAGES.map((stage, index) => {
        const reached = status === "done" || (current >= 0 && index <= current);
        const isCurrent = status !== "done" && index === current;
        const isLast = index === PIPELINE_STAGES.length - 1;
        return (
          <li key={stage} className="flex gap-3">
            <div className="flex flex-col items-center">
              <span
                className={
                  isCurrent
                    ? "h-3.5 w-3.5 animate-pulse rounded-full bg-sky-400 ring-4 ring-sky-400/20"
                    : reached
                      ? "h-3.5 w-3.5 rounded-full bg-emerald-400"
                      : "h-3.5 w-3.5 rounded-full bg-slate-700"
                }
                aria-hidden
              />
              {!isLast && (
                <span
                  className={`w-0.5 flex-1 ${index < current || status === "done" ? "bg-emerald-500/50" : "bg-slate-800"}`}
                  aria-hidden
                />
              )}
            </div>
            <div className={`pb-4 ${isLast ? "pb-0" : ""}`}>
              <p
                className={
                  isCurrent
                    ? "text-sm font-medium text-sky-300"
                    : reached
                      ? "text-sm text-slate-200"
                      : "text-sm text-slate-500"
                }
              >
                {STATUS_LABELS[stage]}
                {isCurrent && <span className="ml-2 text-xs text-sky-400/80">进行中…</span>}
              </p>
            </div>
          </li>
        );
      })}
      {(failed || cancelled) && (
        <li className="flex gap-3">
          <div className="flex flex-col items-center">
            <span
              className={`h-3.5 w-3.5 rounded-full ${failed ? "bg-red-500" : "bg-zinc-500"}`}
              aria-hidden
            />
          </div>
          <div>
            <p className={`text-sm font-medium ${failed ? "text-red-300" : "text-zinc-300"}`}>
              {failed ? "失败" : "已取消"}
            </p>
          </div>
        </li>
      )}
    </ol>
  );
}