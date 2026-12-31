/** Auth endpoints: register, login, session storage. */
import { api, clearToken, EMAIL_KEY, setToken } from "./client";

export interface LoginResponse {
  access_token: string;
  token_type: string;
  expires_in: number;
}

export async function register(email: string, password: string): Promise<void> {
  await api.post("/auth/register", { email, password });
}

/** Logs in and persists the token (+ email for the header greeting). */
export async function login(email: string, password: string): Promise<void> {
  const res = await api.post<LoginResponse>("/auth/login", { email, password });
  setToken(res.data.access_token);
  localStorage.setItem(EMAIL_KEY, email.trim().toLowerCase());
}

export function logout(): void {
  clearToken();
}

export function storedEmail(): string | null {
  return localStorage.getItem(EMAIL_KEY);
}