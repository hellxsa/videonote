/**
 * Axios instance for the VideoNote API.
 *
 * Auth model (MVP per docs/CONTRACTS.md): email/password + JWT bearer, no
 * refresh tokens. The token lives in localStorage — a deliberate tradeoff:
 * localStorage is readable by any script on the origin, so an XSS hole would
 * leak the token (a cookie would at least confine it to HTTP traffic with
 * HttpOnly). We accept that for the MVP because the API is stateless-JWT and
 * the token expires (access_token_ttl_minutes); hardening (httpOnly cookie /
 * CSP) is post-MVP work. Do not store anything else secret here.
 */
import axios, { AxiosError } from "axios";

import type { ApiErrorBody } from "./types";

export const TOKEN_KEY = "vns_token";
export const EMAIL_KEY = "vns_email";

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function setToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token);
}

export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(EMAIL_KEY);
}

export const api = axios.create({ baseURL: "/api", timeout: 120_000 });

api.interceptors.request.use((config) => {
  const token = getToken();
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

/** Set by AuthContext: clears the session and bounces to /login on 401. */
let onUnauthorized: (() => void) | null = null;

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  onUnauthorized = handler;
}

api.interceptors.response.use(
  (response) => response,
  (error: AxiosError<ApiErrorBody>) => {
    const status = error.response?.status;
    if (status === 401) {
      clearToken();
      onUnauthorized?.();
    }
    return Promise.reject(error);
  },
);

/** Machine-readable code from a failed call ("platform_unsupported", ...). */
export function apiErrorCode(error: unknown): string | undefined {
  const detail = (error as AxiosError<ApiErrorBody>)?.response?.data?.detail;
  if (detail && typeof detail === "object") {
    return detail.code;
  }
  return undefined;
}

/**
 * Human-readable message from a failed call. The API returns
 * {"detail": {"code", "message"}} — surface the message, keep the code for
 * logic (apiErrorCode). Network errors and non-JSON bodies fall back to a
 * generic Chinese string.
 */
export function apiErrorMessage(error: unknown): string {
  const detail = (error as AxiosError<ApiErrorBody>)?.response?.data?.detail;
  if (detail && typeof detail === "object" && detail.message) {
    return detail.message;
  }
  if (typeof detail === "string" && detail) {
    return detail;
  }
  const status = (error as AxiosError)?.response?.status;
  if (!status) {
    return "网络错误，请确认后端服务是否可用。";
  }
  return `请求失败（HTTP ${status}），请稍后重试。`;
}

/** Authenticated file download: blob -> temporary object URL -> click. */
export async function downloadArtifact(url: string, filename: string): Promise<void> {
  const res = await api.get(relativeApiPath(url), { responseType: "blob" });
  const blobUrl = URL.createObjectURL(res.data as Blob);
  const anchor = document.createElement("a");
  anchor.href = blobUrl;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  // Revoke after the click has been handed to the browser.
  setTimeout(() => URL.revokeObjectURL(blobUrl), 10_000);
}

/**
 * The API returns download_url as a full path ("/api/jobs/.../content");
 * the axios instance already carries the /api baseURL, so strip the prefix
 * before handing a server-provided path to it.
 */
export function relativeApiPath(fullPath: string): string {
  return fullPath.startsWith("/api") ? fullPath.slice("/api".length) : fullPath;
}
