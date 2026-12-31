/** API surface types, mirroring backend/app/{auth,jobs,sse}.py responses. */

export type JobStatus =
  | "pending"
  | "downloading"
  | "transcribing"
  | "analyzing_frames"
  | "generating_note"
  | "generating_ppt"
  | "done"
  | "failed"
  | "cancelled";

export const ACTIVE_STATUSES: readonly JobStatus[] = [
  "pending",
  "downloading",
  "transcribing",
  "analyzing_frames",
  "generating_note",
  "generating_ppt",
];

export const TERMINAL_STATUSES: readonly JobStatus[] = ["done", "failed", "cancelled"];

export function isActiveStatus(status: JobStatus): boolean {
  return ACTIVE_STATUSES.includes(status);
}

export type SourceType = "upload" | "url";

export interface Job {
  id: string;
  source_type: SourceType;
  /** Sanitized URL or original file name. Never a secret (models.py). */
  source_ref: string;
  platform: string | null;
  title: string | null;
  duration_s: number | null;
  status: JobStatus;
  status_message: string;
  error_code: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export type ArtifactKind =
  | "transcript_json"
  | "srt"
  | "vtt"
  | "note_md"
  | "frames"
  | "slides_json"
  | "pptx";

export interface ArtifactItem {
  id: string;
  kind: ArtifactKind;
  mime: string;
  /** Per-kind metadata: FRAMES lists frame paths; PPTX carries slide stats. */
  meta: Record<string, unknown>;
  size_bytes: number;
  created_at: string | null;
  download_url: string;
}

export interface TranscriptSegment {
  start: number;
  end: number;
  text: string;
}

export interface TranscriptJson {
  language?: string;
  full_text?: string;
  segments: TranscriptSegment[];
}

/** SSE `event: status` payload (backend/app/sse.py). */
export interface JobEventSnapshot {
  status: JobStatus;
  status_message: string;
  updated_at: string | null;
}

/** FastAPI error shape: {"detail": {"code": ..., "message": ...}}. */
export interface ApiErrorBody {
  detail?: { code?: string; message?: string } | string;
}

export interface JobListResponse {
  items: Job[];
  limit: number;
  offset: number;
}