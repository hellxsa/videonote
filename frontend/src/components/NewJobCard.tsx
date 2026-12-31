/**
 * New-job card: two entry points per plan section 1 — platform URL or file
 * upload. Login-gated platforms (Douyin/Xiaohongshu/Kuaishou) are rejected
 * by the API with a clear message; we surface that message verbatim.
 */
import { useRef, useState } from "react";

import { apiErrorMessage, apiErrorCode } from "../api/client";
import { createUrlJob, uploadJobFile } from "../api/jobs";
import { useToast } from "./Toast";

// Mirrors backend UPLOAD_EXTENSIONS (jobs.py) — client-side check gives
// instant feedback; the API remains the authority.
const UPLOAD_EXTENSIONS = ["mp4", "mkv", "mov", "webm", "mp3", "wav", "m4a", "flac"] as const;
const MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024; // settings.max_upload_bytes

type EntryTab = "url" | "upload";

export function NewJobCard({ onCreated }: { onCreated: (jobId: string) => void }) {
  const [tab, setTab] = useState<EntryTab>("url");
  return (
    <section
      className="rounded-2xl border border-slate-800 bg-slate-900/60 p-5"
      aria-label="新建任务"
    >
      <h2 className="text-base font-semibold">新建任务</h2>
      <p className="mt-1 text-xs text-slate-500">
        传入视频或音频，分解出转写稿、关键帧、结构化笔记与 PPT。
      </p>
      <div className="mt-4 flex gap-1 rounded-lg bg-slate-800/60 p-1" role="tablist">
        {(
          [
            ["url", "链接"],
            ["upload", "上传文件"],
          ] as const
        ).map(([value, label]) => (
          <button
            key={value}
            type="button"
            role="tab"
            aria-selected={tab === value}
            onClick={() => setTab(value)}
            className={`flex-1 rounded-md px-3 py-1.5 text-sm transition ${
              tab === value
                ? "bg-slate-950 font-medium text-white shadow"
                : "text-slate-400 hover:text-slate-200"
            }`}
          >
            {label}
          </button>
        ))}
      </div>
      {tab === "url" ? <UrlForm onCreated={onCreated} /> : <UploadForm onCreated={onCreated} />}
    </section>
  );
}

function UrlForm({ onCreated }: { onCreated: (jobId: string) => void }) {
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const toast = useToast();

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (!url.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      const { job_id } = await createUrlJob(url.trim());
      toast.success("任务已创建，开始处理。");
      onCreated(job_id);
    } catch (err) {
      // Surface the API's message (platform_unsupported explains login-gated
      // platforms); keep the code only for logic if needed later.
      const code = apiErrorCode(err);
      setError(apiErrorMessage(err));
      if (code === "quota_exceeded") toast.error(apiErrorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={submit} className="mt-4 space-y-3">
      <label className="block">
        <span className="mb-1.5 block text-xs text-slate-400">视频链接</span>
        <input
          type="url"
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          placeholder="https://www.youtube.com/watch?v=… 或 B站链接"
          required
          maxLength={512}
          className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2.5 text-sm text-slate-100 placeholder:text-slate-600 focus:border-sky-500 focus:outline-none"
          data-testid="url-input"
        />
      </label>
      <p className="text-xs leading-relaxed text-slate-500">
        支持 YouTube、B站公开视频与通用直链。抖音 / 小红书 / 快手需要登录态，公开站点无法下载，暂不支持。
      </p>
      {error && (
        <p className="rounded-lg border border-red-500/40 bg-red-950/50 px-3 py-2 text-xs text-red-300" role="alert">
          {error}
        </p>
      )}
      <button
        type="submit"
        disabled={busy || !url.trim()}
        className="w-full rounded-lg bg-sky-600 px-4 py-2.5 text-sm font-medium text-white transition hover:bg-sky-500 disabled:cursor-not-allowed disabled:opacity-50"
        data-testid="url-submit"
      >
        {busy ? "创建中…" : "解析并创建任务"}
      </button>
    </form>
  );
}

function UploadForm({ onCreated }: { onCreated: (jobId: string) => void }) {
  const [dragOver, setDragOver] = useState(false);
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const toast = useToast();

  function validate(file: File): string | null {
    const dot = file.name.lastIndexOf(".");
    const ext = dot >= 0 ? file.name.slice(dot + 1).toLowerCase() : "";
    if (!UPLOAD_EXTENSIONS.includes(ext as (typeof UPLOAD_EXTENSIONS)[number])) {
      return `不支持的文件类型「.${ext || "?"}」。允许：${UPLOAD_EXTENSIONS.join("、")}。`;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      return `文件超过 2GB 上限（当前 ${(file.size / 1024 / 1024 / 1024).toFixed(2)} GB）。`;
    }
    if (file.size === 0) return "文件为空。";
    return null;
  }

  async function handleFile(file: File) {
    const problem = validate(file);
    if (problem) {
      setError(problem);
      return;
    }
    setBusy(true);
    setError(null);
    setProgress(0);
    try {
      const { job_id } = await uploadJobFile(file, setProgress);
      toast.success(`「${file.name}」上传完成，开始处理。`);
      onCreated(job_id);
    } catch (err) {
      setError(apiErrorMessage(err));
      setProgress(null);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="mt-4 space-y-3">
      <div
        role="button"
        tabIndex={0}
        aria-label="上传文件拖放区"
        data-testid="dropzone"
        onClick={() => inputRef.current?.click()}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") inputRef.current?.click();
        }}
        onDragOver={(e) => {
          e.preventDefault();
          setDragOver(true);
        }}
        onDragLeave={() => setDragOver(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragOver(false);
          const file = e.dataTransfer.files?.[0];
          if (file && !busy) void handleFile(file);
        }}
        className={`flex cursor-pointer flex-col items-center gap-2 rounded-xl border-2 border-dashed px-4 py-8 text-center transition ${
          dragOver ? "border-sky-400 bg-sky-500/10" : "border-slate-700 bg-slate-950/40 hover:border-slate-500"
        }`}
      >
        <span className="text-2xl" aria-hidden>
          🎬
        </span>
        <p className="text-sm text-slate-300">拖入文件，或点击选择</p>
        <p className="text-xs text-slate-500">
          支持 {UPLOAD_EXTENSIONS.join(" / ")}，单文件最大 2GB
        </p>
        <input
          ref={inputRef}
          type="file"
          accept={UPLOAD_EXTENSIONS.map((e) => `.${e}`).join(",")}
          className="hidden"
          data-testid="file-input"
          onChange={(e) => {
            const file = e.target.files?.[0];
            if (file) void handleFile(file);
            e.target.value = "";
          }}
        />
      </div>
      {busy && progress != null && (
        <div data-testid="upload-progress" aria-label="上传进度">
          <div className="mb-1 flex justify-between text-xs text-slate-400">
            <span>上传中…</span>
            <span>{progress}%</span>
          </div>
          <div className="h-2 overflow-hidden rounded-full bg-slate-800">
            <div
              className="h-full rounded-full bg-sky-500 transition-all"
              style={{ width: `${progress}%` }}
            />
          </div>
        </div>
      )}
      {error && (
        <p className="rounded-lg border border-red-500/40 bg-red-950/50 px-3 py-2 text-xs text-red-300" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}