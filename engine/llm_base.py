"""Shared gateway-LLM choke point (WP-7 extraction from the note facade).

WP-6's ``_NoteGPT`` grew three pieces of plumbing that the WP-7 slides
facade needs verbatim, so they live here as a mixin instead of being
duplicated or re-forked:

1. **Explicit token budget** (``_do_create``): the vendored call sends no
   ``max_tokens``, leaving reasoning models to exhaust the server default.
   The temperature-unsupported fallback (o1/o3-style models reject custom
   temperature) stays too.
2. **Null-content retry** (``_create_nonempty``): a reasoning model that
   spends its whole budget in ``reasoning_content`` returns
   ``content=null`` (``finish_reason=length``). Empty content is a RETRYABLE
   failure: retry once with a doubled budget, then fail with
   ``llm_empty_content``. Empty content is never success.
3. **Usage accumulation** (``_call_and_record``): gateway usage
   (prompt/completion/reasoning/total tokens, call count) accumulates across
   every call — the cost baseline both the note and slides artifacts record.

On top of that sits the vendored transient-error retry loop
(``_chat_completion_create``: exponential backoff, quota errors excluded).

The mixin is deliberately NOT a standalone class: it expects its host to be
a vendored :class:`~engine.vendor.gpt.universal_gpt.UniversalGPT` subclass
providing ``client`` / ``model`` / ``temperature``, the retry config
(``_max_retry_attempts`` / ``_retry_base_backoff``) and the two error
classifiers (``_is_retryable_error`` / ``_is_temperature_unsupported_error``).
Python's MRO resolves those against the UniversalGPT ancestor, so the site
code carries zero duplicated vendor logic and ``engine/vendor/`` stays
untouched. Hosts:

- ``engine.notes._NoteGPT(GatewayChokePoint, UniversalGPT)`` — chunked
  summarize; the choke point wraps every chunk AND merge call.
- ``engine.slides._SlidesGPT(GatewayChokePoint, UniversalGPT)`` — ONE
  un-chunked call (the gateway's n_ctx fits any corpus transcript); the
  choke point wraps that single call.

Hosts call :meth:`GatewayChokePoint._init_gateway` from their own
``__init__`` (after ``super().__init__``) to set up budget + usage state.
"""
from __future__ import annotations

import logging
import time

from engine.errors import LLMEmptyContentError

logger = logging.getLogger(__name__)

# Completion-token budgets for the reasoning model. The gateway model thinks
# in reasoning_content before writing; a small budget gets exhausted by
# reasoning and yields null content (finish_reason=length). First attempt is
# generous; the single retry doubles it. n_ctx on the operator gateway is
# 524288, so prompt+output headroom is not a concern. (Moved here from
# engine/notes.py in WP-7; notes.py re-exports both names.)
DEFAULT_MAX_TOKENS = 16384
RETRY_MAX_TOKENS = 32768

# Per-chunk input budget derivation (2026-12-31, 128k context): the context
# window also carries the system prompt, frame block, outline injection, and
# the model's reasoning — so the transcript chunk gets context minus this
# headroom. 131072 - 32768 = 98304 (~96k input per chunk on a 128k gateway).
# The floor is the vendored UniversalGPT default: never chunk smaller than
# the upstream baseline even on a tiny-context gateway.
CONTEXT_HEADROOM_TOKENS = 32768
MIN_CHUNK_TOKENS = 12000


def chunk_budget(context_tokens: int) -> int:
    """Per-chunk transcript input budget for a gateway context window."""
    return max(MIN_CHUNK_TOKENS, context_tokens - CONTEXT_HEADROOM_TOKENS)


class GatewayChokePoint:
    """Mixin: every gateway LLM call runs through here (see module docstring).

    Host contract (all provided by a ``UniversalGPT`` ancestor):
    ``self.client`` (OpenAI-compatible chat client), ``self.model``,
    ``self.temperature``, ``self._max_retry_attempts``,
    ``self._retry_base_backoff``, and the static classifiers
    ``_is_retryable_error`` / ``_is_temperature_unsupported_error``.
    """

    def _init_gateway(
        self,
        *,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        retry_max_tokens: int = RETRY_MAX_TOKENS,
    ) -> None:
        """Budget + usage-accumulation state (call once from ``__init__``)."""
        self._max_tokens = max_tokens
        self._retry_max_tokens = retry_max_tokens
        self._budget = max_tokens
        # Usage accumulation across every call (chunk + merge + retries).
        self.usage_reported = False
        self.llm_calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.reasoning_tokens = 0
        self.total_tokens = 0

    def _do_create(self, messages: list):
        """Vendored temperature-fallback, plus the explicit max_tokens budget."""
        try:
            return self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=self.temperature,
                max_tokens=self._budget,
            )
        except Exception as exc:
            if self._is_temperature_unsupported_error(exc):
                logger.warning(
                    "模型 %s 不支持自定义 temperature，改用默认值重试", self.model
                )
                return self.client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    max_tokens=self._budget,
                )
            raise

    def _chat_completion_create(self, messages: list):
        """Vendored transient-retry loop, wrapping the empty-content rule."""
        for attempt in range(self._max_retry_attempts):
            try:
                return self._create_nonempty(messages)
            except Exception as exc:
                if (
                    attempt == self._max_retry_attempts - 1
                    or not self._is_retryable_error(exc)
                ):
                    raise
                sleep_seconds = self._retry_base_backoff * (2**attempt)
                time.sleep(sleep_seconds)

    def _create_nonempty(self, messages: list):
        """One logical completion: budget attempt, then ONE larger retry.

        Null/empty content (reasoning exhausted ``max_tokens``,
        finish_reason=length) is a retryable failure — retry once with the
        larger budget, then fail with ``llm_empty_content``. Never returns an
        empty-content response.
        """
        self._budget = self._max_tokens
        response = self._call_and_record(messages)
        if self._content_or_none(response):
            return response
        logger.warning(
            "模型 content 为空（finish_reason=%s；推理可能耗尽了 max_tokens=%d "
            "预算），以更大预算 %d 重试一次",
            self._finish_reason(response),
            self._max_tokens,
            self._retry_max_tokens,
        )
        self._budget = self._retry_max_tokens
        response = self._call_and_record(messages)
        if self._content_or_none(response):
            return response
        raise LLMEmptyContentError(
            f"模型连续返回空 content（finish_reason="
            f"{self._finish_reason(response)}；预算 {self._max_tokens}->"
            f"{self._retry_max_tokens} 均被推理耗尽）"
        )

    def _call_and_record(self, messages: list):
        response = self._do_create(messages)
        self.llm_calls += 1
        usage = getattr(response, "usage", None)
        if usage is None:
            return response
        self.usage_reported = True
        self.prompt_tokens += getattr(usage, "prompt_tokens", None) or 0
        self.completion_tokens += getattr(usage, "completion_tokens", None) or 0
        self.total_tokens += getattr(usage, "total_tokens", None) or 0
        details = getattr(usage, "completion_tokens_details", None)
        reasoning = (
            getattr(details, "reasoning_tokens", None) if details is not None else None
        )
        if reasoning:
            self.reasoning_tokens += reasoning
        return response

    @staticmethod
    def _content_or_none(response) -> str | None:
        """Stripped first-choice content, or None when absent/empty.

        A response with no choices at all also counts as "no usable content"
        here: the larger-budget retry is cheap insurance, and the terminal
        error names finish_reason instead of crashing on IndexError.
        """
        choices = getattr(response, "choices", None)
        if not choices:
            return None
        message = getattr(choices[0], "message", None)
        content = getattr(message, "content", None) if message is not None else None
        if isinstance(content, str) and content.strip():
            return content.strip()
        return None

    @staticmethod
    def _finish_reason(response) -> str:
        choices = getattr(response, "choices", None)
        if not choices:
            return "?"
        return str(getattr(choices[0], "finish_reason", "?"))
