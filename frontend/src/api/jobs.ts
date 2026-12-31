/** Job CRUD + artifacts + SSE-adjacent calls. */
import { api, relativeApiPath } from "./client";
import type { ArtifactItem, Job, JobListResponse } from "./types";

export async function listJobs(limit = 20, offset = 0): Promise<JobListResponse> {
  const res = await api.get<JobListResponse>("/jobs", { params: { limit, offset } });
  return res.data;
}

export async function getJob(jobId: string): Promise<Job> {
  const res = await api.get<Job>(`/jobs/${jobId}`);
  return res.data;
}

export async function createUrlJob(url: string): Promise<{ job_id: string }> {
  const res = await api.post<{ job_id: string }>("/jobs/url", { url });
  return res.data;
}

/**
 * Upload with progress. XHR (via axios onUploadProgress) is the only way to
 * observe multipart upload progress in the browser.
 */
export async function uploadJobFile(
  file: File,
  onProgress?: (percent: number) => void,
): Promise<{ job_id: string }> {
  const form = new FormData();
  form.append("file", file);
  const res = await api.post<{ job_id: string }>("/jobs/upload", form, {
    // Large uploads (cap 2GB) must not hit the default 120s client timeout.
    timeout: 0,
    onUploadProgress: (event) => {
      if (onProgress && event.total) {
        onProgress(Math.round((event.loaded / event.total) * 100));
      }
    },
  });
  return res.data;
}

export async function cancelJob(jobId: string): Promise<Job> {
  const res = await api.post<Job>(`/jobs/${jobId}/cancel`);
  return res.data;
}

export async function retryJob(jobId: string): Promise<Job> {
  const res = await api.post<Job>(`/jobs/${jobId}/retry`);
  return res.data;
}

export async function listArtifacts(jobId: string): Promise<ArtifactItem[]> {
  const res = await api.get<{ items: ArtifactItem[] }>(`/jobs/${jobId}/artifacts`);
  return res.data.items;
}

/** Fetch an artifact's content (JSON/text) as parsed/typed data. */
export async function fetchArtifactJson<T>(downloadUrl: string): Promise<T> {
  const res = await api.get<T>(relativeApiPath(downloadUrl));
  return res.data;
}

export async function fetchArtifactText(downloadUrl: string): Promise<string> {
  const res = await api.get(relativeApiPath(downloadUrl), {
    responseType: "text",
    transformResponse: (d) => d,
  });
  return res.data as string;
}

/**
 * Source media as a blob URL. The <video> element cannot send the Authorization
 * header on its own requests, so the media endpoint is fetched here (owner-
 * only, Range-capable) and handed to the player as a local object URL. For
 * very large sources this holds the file in memory — acceptable MVP tradeoff;
 * direct-src streaming lands with cookie auth post-MVP.
 */
export async function fetchMediaBlobUrl(jobId: string): Promise<string> {
  const res = await api.get(`/jobs/${jobId}/media`, { responseType: "blob" });
  return URL.createObjectURL(res.data as Blob);
}
