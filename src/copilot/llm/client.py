"""LLM client wrapper around the Anthropic Messages API.

Purpose : the one place every agent and service calls an LLM through, so retries, timeouts,
          prompt caching, tracing and per-call cost/latency logging are never re-implemented
          per caller. This is the B1 "baseline every later phase must beat".
Inputs  : model id, system prompt, messages, and (for structured()) a Pydantic output model.
Outputs : LLMResult / a validated Pydantic instance, each paired with a CallMetrics row.

API surface verified against the installed SDK (anthropic==1.13.0, checked 14 Oct 2026) --
this corrects the sprint plan's assumption that `temperature` still works the old way:

  - **`temperature`, `top_p` and `top_k` are gone from this model generation's Messages API.**
    They are not even parameters of `client.messages.create()` / `.stream()` in this SDK
    version, and Anthropic's Sonnet 5.5 migration guide confirms a non-default value on these
    now returns a 400 ("Remove them"). The replacement sampling-adjacent control is
    `output_config.effort` (`low` / `medium` / `high` / `xhigh` / `max`), which trades
    reasoning depth for latency/cost -- it is not a temperature substitute, but it is the one
    per-call knob this generation exposes, so Day 3's "temperature lab" is rebuilt as an
    **effort lab** (B1 step 8): same question, `effort` swept instead of `temperature`,
    same metrics (execution accuracy / grounding / output diversity / latency / cost).
  - `client.messages.stream(..., output_format=SomePydanticModel)` both streams (for TTFT) and
    parses the final text block into that model via `ParsedMessage.content[0].parsed_output`.
  - Prompt caching is a `cache_control={"type": "ephemeral"}` block on a system TextBlockParam.
  - Retryable exceptions: RateLimitError, (API)ConnectionError, (API)TimeoutError,
    InternalServerError, ServiceUnavailableError, OverloadedError, DeadlineExceededError.
    `max_retries=0` is passed to the SDK client so *we* control backoff, jitter and logging
    (tenacity), instead of the SDK silently retrying underneath us.

**Day 7 step 7: LangSmith trace masking.** `complete`/`structured` -- the one choke point every
LLM call in this project already goes through -- are decorated with `process_inputs=mask_run_
payload, process_outputs=mask_run_payload` (`copilot.guardrails.trace_masking`). These are plain
functions, not a `Client(anonymizer=...)`: no network call at decoration time (constructing a
`langsmith.Client()` eagerly calls `GET /info`, confirmed before choosing this), and no
`contextvars` propagation problem into `_run_specialist`'s `ThreadPoolExecutor` worker thread
(confirmed a `ContextVar.set()` in the main thread is invisible there). What actually reaches
LangSmith is masked; what the caller gets back from `complete`/`structured` is never touched.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Sequence
from typing import Any, Literal, TypeVar, cast

import anthropic
from anthropic.types import MessageParam, TextBlockParam
from langsmith import traceable
from pydantic import BaseModel, ValidationError
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_random_exponential,
)

from copilot.guardrails.trace_masking import mask_run_payload
from copilot.llm.pricing import cost_usd
from copilot.llm.types import CallMetrics, LLMCallError, LLMResult, StructuredOutputError
from copilot.settings import get_settings

log = logging.getLogger("copilot.llm")

T = TypeVar("T", bound=BaseModel)
R = TypeVar("R")  # LLMResult or tuple[T, CallMetrics] -- whatever _with_fallback is wrapping.

Effort = Literal["low", "medium", "high", "xhigh", "max"]

# Errors worth retrying: transient network/server conditions, not bad requests or bad auth.
_RETRYABLE: tuple[type[Exception], ...] = (
    anthropic.APIConnectionError,
    anthropic.APITimeoutError,
    anthropic.RateLimitError,
    anthropic.InternalServerError,
    anthropic.ServiceUnavailableError,
    anthropic.OverloadedError,
    anthropic.DeadlineExceededError,
)


def _retrying() -> Any:
    """A fresh tenacity decorator per call, so `attempt` numbers never leak between calls."""
    return retry(
        retry=retry_if_exception_type(_RETRYABLE),
        wait=wait_random_exponential(multiplier=1, max=20),  # backoff + jitter
        stop=stop_after_attempt(4),  # 1 try + up to 3 retries
        reraise=True,
    )


def _system_blocks(system: str, cache: bool) -> list[TextBlockParam]:
    """One text block, cached (prompt caching) when the caller says the system prompt is stable."""
    block: TextBlockParam = {"type": "text", "text": system}
    if cache:
        block["cache_control"] = {"type": "ephemeral"}
    return [block]


def _metrics_from_usage(
    model: str,
    usage: Any,
    ttft: float | None,
    total: float,
    stop_reason: str | None,
    attempt: int,
    repair_attempt: int = 0,
    prompt_name: str | None = None,
    prompt_version: int | None = None,
    used_fallback_model: bool = False,
) -> CallMetrics:
    return CallMetrics(
        model=model,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_write_tokens=usage.cache_creation_input_tokens or 0,
        cache_read_tokens=usage.cache_read_input_tokens or 0,
        cost_usd=cost_usd(
            model,
            usage.input_tokens,
            usage.output_tokens,
            usage.cache_creation_input_tokens or 0,
            usage.cache_read_input_tokens or 0,
        ),
        ttft_s=ttft if ttft is not None else total,
        total_latency_s=total,
        stop_reason=stop_reason,
        attempt=attempt,
        repair_attempt=repair_attempt,
        prompt_name=prompt_name,
        prompt_version=prompt_version,
        used_fallback_model=used_fallback_model,
    )


def _usage_of_rejected_reply(stream: Any) -> tuple[Any, str | None] | None:
    """Token counts for a reply the SDK refused to parse, or None if they can't be read.

    The SDK checks the text against `output_format` as soon as the text ends, and raises there.
    That is one event too early: the final output token count arrives in the next event
    (`message_delta`). The reply is already paid for, so read what is left of the raw stream to
    get the real number. This only does bookkeeping, so it must never raise: if the rest of the
    stream can't be read, the counts seen so far are used (input exact, output too low).
    """
    try:
        usage = stream.current_message_snapshot.usage
    except Exception:  # noqa: BLE001 -- see docstring: bookkeeping must not hide the real error
        return None
    stop_reason: str | None = None
    try:
        for event in stream._raw_stream:
            if event.type == "message_delta":
                usage.output_tokens = event.usage.output_tokens
                stop_reason = event.delta.stop_reason
    except Exception as exc:  # noqa: BLE001 -- same reason
        log.warning("llm.structured rejected reply: output tokens may be too low (%s)", exc)
    return usage, stop_reason


def _add_rejected(metrics: CallMetrics, rejected: Sequence[CallMetrics]) -> CallMetrics:
    """`metrics` with the tokens, cost and time of the rejected replies added on top."""
    if not rejected:
        return metrics
    rejected_cost = sum(r.cost_usd for r in rejected)
    return metrics.model_copy(
        update={
            "input_tokens": metrics.input_tokens + sum(r.input_tokens for r in rejected),
            "output_tokens": metrics.output_tokens + sum(r.output_tokens for r in rejected),
            "cache_write_tokens": metrics.cache_write_tokens
            + sum(r.cache_write_tokens for r in rejected),
            "cache_read_tokens": metrics.cache_read_tokens
            + sum(r.cache_read_tokens for r in rejected),
            "total_latency_s": metrics.total_latency_s + sum(r.total_latency_s for r in rejected),
            "cost_usd": metrics.cost_usd + rejected_cost,
            "rejected_cost_usd": rejected_cost,
        }
    )


class LLMClient:
    """Thin, instrumented wrapper over `anthropic.Anthropic`. One instance per process is fine."""

    def __init__(
        self,
        api_key: str | None = None,
        timeout_s: float = 60.0,
        fallback_model: str | None | Literal["_unset"] = "_unset",
    ) -> None:
        settings_key = get_settings().anthropic_api_key
        key = api_key or (settings_key.get_secret_value() if settings_key is not None else None)
        if not key:
            raise LLMCallError(
                "no Anthropic API key: set ANTHROPIC_API_KEY in .env (dev keys only; "
                "see ADR-004 and docs/HANDOFF.md -- keys never go in chat)"
            )
        # max_retries=0: tenacity below owns retry/backoff so every attempt is logged and costed.
        self._client = anthropic.Anthropic(api_key=key, timeout=timeout_s, max_retries=0)
        # Day 8, Addendum A2 §1.1: "_unset" (not None) as the sentinel default lets a caller
        # explicitly pass fallback_model=None to disable fallback even when Settings configures
        # one -- a plain `None` default couldn't tell "caller wants no fallback" apart from
        # "caller didn't say, use Settings". Every existing construction site (no fallback_model
        # argument at all) is unaffected: it still reads Settings, same as before this existed.
        self._fallback_model = (
            get_settings().fallback_model if fallback_model == "_unset" else fallback_model
        )
        self._configure_tracing()

    @staticmethod
    def _configure_tracing() -> None:
        """Export LangSmith's own env vars from our settings, so `@traceable` picks them up
        without the caller having to `export` anything by hand (dev tracing project by default).
        """
        s = get_settings()
        if s.langsmith_tracing and s.langsmith_api_key:
            os.environ.setdefault("LANGSMITH_TRACING", "true")
            os.environ.setdefault("LANGSMITH_API_KEY", s.langsmith_api_key.get_secret_value())
            os.environ.setdefault("LANGSMITH_PROJECT", s.langsmith_project)

    def _with_fallback(self, primary_model: str, attempt: Callable[[str, bool], R]) -> R:
        """Day 8, Addendum A2 §1.1: run `attempt(primary_model, False)` (itself already wrapped
        in `_retrying()` by the caller); if every retry against the primary model is exhausted
        and a different fallback model is configured, log the fallback and run
        `attempt(fallback_model, True)` once (with its own fresh retry budget). If the fallback
        also fails, its exception is what propagates -- the most recent, most relevant failure,
        not the primary's now-stale one.

        No fallback configured, or it's the same model as the primary (nothing to fail over
        to): the primary's exception propagates unchanged, exactly Day 3's original behaviour.
        """
        try:
            return attempt(primary_model, False)
        except _RETRYABLE as primary_exc:
            fb = self._fallback_model
            if fb is None or fb == primary_model:
                raise
            log.warning(
                "llm.fallback primary=%s fallback=%s after exhausting retries: %s",
                primary_model,
                fb,
                primary_exc,
            )
            return attempt(fb, True)

    @traceable(
        run_type="llm",
        name="LLMClient.complete",
        process_inputs=mask_run_payload,
        process_outputs=mask_run_payload,
    )
    def complete(
        self,
        *,
        model: str,
        system: str,
        messages: Sequence[MessageParam],
        max_tokens: int,
        effort: Effort | None = None,
        cache_system: bool = False,
        prompt_name: str | None = None,
        prompt_version: int | None = None,
    ) -> LLMResult:
        """Plain text completion. Streams internally so TTFT is measured, not estimated.

        No `temperature`: this model generation's API does not accept it (see module docstring).
        `effort` is this generation's nearest per-call lever and is optional.
        `prompt_name`/`prompt_version` (Day 8, A2 §1.5): pass the `Prompt` you loaded via
        `copilot.llm.prompts.load_prompt`'s own `.name`/`.version` so the version that produced
        this call is on the returned `CallMetrics` and therefore in the trace -- optional, since
        not every call necessarily goes through a versioned prompt file.
        """

        def _attempt(call_model: str, is_fallback: bool) -> LLMResult:
            attempt_count = 0

            @_retrying()  # type: ignore[untyped-decorator]
            def _call() -> LLMResult:
                nonlocal attempt_count
                attempt_count += 1
                t0 = time.perf_counter()
                ttft: float | None = None
                kwargs: dict[str, Any] = {}
                if effort is not None:
                    kwargs["output_config"] = {"effort": effort}
                with self._client.messages.stream(
                    model=call_model,
                    system=_system_blocks(system, cache_system),
                    messages=list(messages),
                    max_tokens=max_tokens,
                    **kwargs,
                ) as stream:
                    for event in stream:
                        if ttft is None and event.type == "content_block_delta":
                            ttft = time.perf_counter() - t0
                    final = stream.get_final_message()
                total = time.perf_counter() - t0
                metrics = _metrics_from_usage(
                    call_model,
                    final.usage,
                    ttft,
                    total,
                    final.stop_reason,
                    attempt_count,
                    prompt_name=prompt_name,
                    prompt_version=prompt_version,
                    used_fallback_model=is_fallback,
                )
                text = "".join(b.text for b in final.content if b.type == "text")
                log.info(
                    "llm.complete model=%s attempt=%d ttft=%.3fs total=%.3fs tokens_in=%d "
                    "tokens_out=%d cache_read=%d cost_usd=%.5f stop=%s fallback=%s",
                    call_model,
                    attempt_count,
                    metrics.ttft_s,
                    metrics.total_latency_s,
                    metrics.input_tokens,
                    metrics.output_tokens,
                    metrics.cache_read_tokens,
                    metrics.cost_usd,
                    metrics.stop_reason,
                    is_fallback,
                )
                return LLMResult(text=text, metrics=metrics)

            return cast(LLMResult, _call())

        return self._with_fallback(model, _attempt)

    @traceable(
        run_type="llm",
        name="LLMClient.structured",
        process_inputs=mask_run_payload,
        process_outputs=mask_run_payload,
    )
    def structured(
        self,
        *,
        model: str,
        system: str,
        messages: Sequence[MessageParam],
        output_model: type[T],
        max_tokens: int,
        effort: Effort | None = None,
        cache_system: bool = False,
        max_repairs: int = 1,
        prompt_name: str | None = None,
        prompt_version: int | None = None,
    ) -> tuple[T, CallMetrics]:
        """Forced structured output via the SDK's native `output_format`, with one repair loop.

        A repair loop matters because a model can emit JSON that satisfies the API's schema
        check but still fails *our* stricter Pydantic validators (business rules, enums with
        extra checks) -- `output_format` guarantees shape, not business-rule validity.
        `prompt_name`/`prompt_version`: see `complete()`'s docstring -- same purpose here.

        The returned metrics cover every reply this call paid for, including ones rejected on the
        way (27 Dec 2026; before that only the accepted reply was counted). When no reply is ever
        accepted, the `StructuredOutputError` carries the same totals as `.metrics`.
        """
        # Outside `_attempt`, so replies rejected on the primary model still count when the
        # fallback model ends up giving the answer.
        rejected: list[CallMetrics] = []

        def _attempt(call_model: str, is_fallback: bool) -> tuple[T, CallMetrics]:
            # A fallback model gets its own fresh repair loop and its own fresh conversation --
            # repair turns built against the primary's possibly-different output shape/wording
            # shouldn't carry over to a different model.
            convo: list[MessageParam] = list(messages)
            last_error: Exception | None = None

            for repair_attempt in range(max_repairs + 1):
                attempt_count = 0

                @_retrying()  # type: ignore[untyped-decorator]
                def _call(
                    _convo: list[MessageParam] = convo, _repair: int = repair_attempt
                ) -> tuple[T, CallMetrics]:
                    nonlocal attempt_count
                    attempt_count += 1
                    t0 = time.perf_counter()
                    ttft: float | None = None
                    kwargs: dict[str, Any] = {}
                    if effort is not None:
                        kwargs["output_config"] = {"effort": effort}
                    with self._client.messages.stream(
                        model=call_model,
                        system=_system_blocks(system, cache_system),
                        messages=_convo,
                        max_tokens=max_tokens,
                        output_format=output_model,
                        **kwargs,
                    ) as stream:
                        try:
                            for event in stream:
                                if ttft is None and event.type == "content_block_delta":
                                    ttft = time.perf_counter() - t0
                            final = stream.get_final_message()
                        except ValidationError:
                            # The SDK's own shape check failed. Count what the reply cost, then
                            # let the repair loop below handle the error exactly as before.
                            paid = _usage_of_rejected_reply(stream)
                            if paid is not None:
                                rejected.append(
                                    _metrics_from_usage(
                                        call_model,
                                        paid[0],
                                        ttft,
                                        time.perf_counter() - t0,
                                        paid[1],
                                        attempt_count,
                                        _repair,
                                        prompt_name=prompt_name,
                                        prompt_version=prompt_version,
                                        used_fallback_model=is_fallback,
                                    )
                                )
                            raise
                    total = time.perf_counter() - t0
                    metrics = _metrics_from_usage(
                        call_model,
                        final.usage,
                        ttft,
                        total,
                        final.stop_reason,
                        attempt_count,
                        _repair,
                        prompt_name=prompt_name,
                        prompt_version=prompt_version,
                        used_fallback_model=is_fallback,
                    )
                    try:
                        parsed = next(
                            (
                                b.parsed_output
                                for b in final.content
                                if b.type == "text" and b.parsed_output
                            ),
                            None,
                        )
                        if parsed is None:
                            raise StructuredOutputError(
                                f"model did not return a parseable {output_model.__name__} "
                                f"(stop_reason={final.stop_reason})"
                            )
                        # Re-validate through our own model in case the SDK's TypeAdapter and our
                        # model's stricter validators (if any were added later) diverge.
                        validated = output_model.model_validate(
                            parsed.model_dump() if isinstance(parsed, BaseModel) else parsed
                        )
                    except (ValidationError, StructuredOutputError):
                        rejected.append(metrics)
                        raise
                    log.info(
                        "llm.structured model=%s output=%s attempt=%d repair=%d ttft=%.3fs "
                        "total=%.3fs tokens_in=%d tokens_out=%d cost_usd=%.5f fallback=%s",
                        call_model,
                        output_model.__name__,
                        attempt_count,
                        _repair,
                        metrics.ttft_s,
                        metrics.total_latency_s,
                        metrics.input_tokens,
                        metrics.output_tokens,
                        metrics.cost_usd,
                        is_fallback,
                    )
                    return validated, _add_rejected(metrics, rejected)

                try:
                    return cast("tuple[T, CallMetrics]", _call())
                except (ValidationError, StructuredOutputError) as exc:
                    last_error = exc
                    if repair_attempt >= max_repairs:
                        break
                    log.warning(
                        "llm.structured repair %d/%d after validation failure: %s",
                        repair_attempt + 1,
                        max_repairs,
                        exc,
                    )
                    convo = [
                        *convo,
                        {"role": "assistant", "content": str(exc)[:500]},
                        {
                            "role": "user",
                            "content": (
                                f"That did not validate against the required schema: {exc}\n"
                                "Return corrected output matching the schema exactly."
                            ),
                        },
                    ]

            raise StructuredOutputError(
                f"gave up after {max_repairs} repair attempt(s) producing {output_model.__name__}",
                metrics=(
                    _add_rejected(rejected[-1], rejected[:-1]).model_copy(
                        update={"rejected_cost_usd": sum(r.cost_usd for r in rejected)}
                    )
                    if rejected
                    else None
                ),
            ) from last_error

        return self._with_fallback(model, _attempt)


__all__ = ["Effort", "LLMClient", "MessageParam"]
