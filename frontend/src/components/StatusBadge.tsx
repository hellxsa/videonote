/** Status badges and labels (Chinese UI per plan section 1). */
import type { JobStatus } from "../api/types";

export const STATUS_LABELS: Record<JobStatus, string> = {
  pending: "排队中",
  downloading: "下载中",
  transcribing: "转写中",
  analyzing_frames: "画面分析中",
  generating_note: "生成笔记中",
  generating_ppt: "生成 PPT 中",
  done: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

/** The 7 pipeline states in order (done last); failed/cancelled are not stages. */
export const PIPELINE_STAGES: readonly JobStatus[] = [
  "pending",
  "downloading",
  "transcribing",
  "analyzing_frames",
  "generating_note",
  "generating_ppt",
  "done",
];

const BADGE_STYLES: Record<JobStatus, string> = {
  pending: "bg-slate-700/60 text-slate-200",
  downloading: "bg-sky-500/20 text-sky-300",
  transcribing: "bg-sky-500/20 text-sky-300",
  analyzing_frames: "bg-sky-500/20 text-sky-300",
  generating_note: "bg-sky-500/20 text-sky-300",
  generating_ppt: "bg-sky-500/20 text-sky-300",
  done: "bg-emerald-500/20 text-emerald-300",
  failed: "bg-red-500/20 text-red-300",
  cancelled: "bg-zinc-600/40 text-zinc-300",
};

export function statusBadgeClass(status: JobStatus): string {
  return `inline-flex items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-0.5 text-xs font-medium ${BADGE_STYLES[status]}`;
}

export function StatusBadge({ status }: { status: JobStatus }) {
  const active = !["done", "failed", "cancelled"].includes(status);
  return (
    <span className={statusBadgeClass(status)}>
      {active && (
        <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-current" aria-hidden />
      )}
      {STATUS_LABELS[status]}
    </span>
  );
}

export function platformLabel(platform: string | null, sourceType: string): string {
  if (sourceType === "upload") return "文件上传";
  switch (platform) {
    case "youtube":
      return "YouTube";
    case "bilibili":
      return "B站";
    default:
      return "通用链接";
  }
}