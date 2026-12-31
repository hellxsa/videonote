/** LLM gateway settings (UI-editable, 2026-12-31).
 *
 * The backend stores the key and never returns it in full — the GET view
 * carries a mask. An empty api_key in a PUT means "keep the stored key".
 */
import { api } from "./client";

export interface LlmConfigView {
  configured: boolean;
  base_url: string;
  model: string;
  api_key_masked: string;
  max_context_tokens: number;
}

export interface LlmConfigUpdate {
  base_url: string;
  api_key: string;
  model: string;
  max_context_tokens: number;
}

export async function getLlmConfig(): Promise<LlmConfigView> {
  const res = await api.get<LlmConfigView>("/llm-config");
  return res.data;
}

export async function putLlmConfig(payload: LlmConfigUpdate): Promise<LlmConfigView> {
  const res = await api.put<LlmConfigView>("/llm-config", payload);
  return res.data;
}