"""What happens when Claude can't give a usable reply (27 Dec 2026): is it still paid for in our
numbers, and does the person asking still get a clean ending?

Two groups:
  1. Cost: a reply that doesn't fit the required shape is billed by Anthropic, so it must be in
     `CallMetrics`. Most of these run the REAL Anthropic SDK over a pretend network
     (`httpx2.MockTransport`), because the SDK rejects a bad reply by raising halfway through the
     stream, and the usual fakes skip that step.
  2. Failure: plan, draft and verify each failing for good inside a real `Orchestrator` graph.

Nothing here can reach the internet or spend money.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import anthropic
import anthropic.resources.messages as anthropic_messages
import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from copilot.agents.contracts import AgentResult, TaskSpec
from copilot.agents.orchestrator import FAILED_MESSAGE, Orchestrator, OrchestratorResult
from copilot.api.auth import AuthStore
from copilot.api.dependencies import get_auth_store, get_orchestrator, get_user_budget_tracker
from copilot.api.main import app
from copilot.api.rate_limit import DailyBudgetTracker
from copilot.guardrails.input_gate import InputGate, SpendTracker
from copilot.llm.client import LLMClient
from copilot.llm.pricing import cost_usd
from copilot.llm.types import StructuredOutputError
from tests.fakes.anthropic_fakes import FakeMessagesResource, structured_response

MODEL = "claude-haiku-5-5"

#: Kept before conftest's safety net replaces it. Only `_real_sdk_client` puts it back, and only
#: together with a pretend network, so the real API still can't be reached.
_REAL_SDK_STREAM = anthropic_messages.Messages.stream


class Thing(BaseModel):
    name: str
    score: int = Field(ge=0, le=10)


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)


# -- 1. cost ----------------------------------------------------------------------------------


def _sse_reply(text: str, tokens_in: int, tokens_out: int) -> bytes:
    """The exact event order Anthropic streams. The final output count comes AFTER the text."""
    events: list[dict[str, Any]] = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": MODEL,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {
                    "input_tokens": tokens_in,
                    "output_tokens": 1,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
            },
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": tokens_out},
        },
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def _real_sdk_client(monkeypatch: pytest.MonkeyPatch, replies: list[bytes]) -> LLMClient:
    """An `LLMClient` running the real SDK code, whose "network" is a list of ready replies."""
    queue = list(replies)

    def _answer(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=queue.pop(0)
        )

    monkeypatch.setattr(anthropic_messages.Messages, "stream", _REAL_SDK_STREAM)
    client = LLMClient(api_key="sk-test-not-real")
    client._client = anthropic.Anthropic(
        api_key="sk-test-not-real",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(_answer)),
    )
    return client


def _ask_for_a_thing(client: LLMClient, max_repairs: int = 1) -> Any:
    return client.structured(
        model=MODEL,
        system="s",
        messages=[{"role": "user", "content": "give me a Thing"}],
        output_model=Thing,
        max_tokens=50,
        max_repairs=max_repairs,
    )


def test_real_sdk_a_repaired_call_counts_both_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _real_sdk_client(
        monkeypatch,
        [
            _sse_reply('{"name": "x", "score": 99}', tokens_in=1000, tokens_out=200),  # rejected
            _sse_reply('{"name": "x", "score": 5}', tokens_in=1100, tokens_out=30),
        ],
    )

    thing, metrics = _ask_for_a_thing(client)

    assert thing == Thing(name="x", score=5)
    assert metrics.repair_attempt == 1
    assert (metrics.input_tokens, metrics.output_tokens) == (2100, 230)
    assert metrics.cost_usd == pytest.approx(cost_usd(MODEL, 2100, 230))
    assert metrics.rejected_cost_usd == pytest.approx(cost_usd(MODEL, 1000, 200))


def test_real_sdk_a_good_first_reply_is_counted_once(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _real_sdk_client(monkeypatch, [_sse_reply('{"name": "x", "score": 5}', 1000, 200)])

    _, metrics = _ask_for_a_thing(client)

    assert (metrics.input_tokens, metrics.output_tokens) == (1000, 200)
    assert metrics.cost_usd == pytest.approx(cost_usd(MODEL, 1000, 200))
    assert metrics.rejected_cost_usd == 0.0


@pytest.mark.parametrize("bad_text", ['{"name": "x", "score": 99}', '{"name": "x", "sc'])
def test_real_sdk_giving_up_still_reports_the_cost(
    monkeypatch: pytest.MonkeyPatch, bad_text: str
) -> None:
    """Wrong value, and a reply cut off in the middle: both are billed, both are counted."""
    client = _real_sdk_client(
        monkeypatch, [_sse_reply(bad_text, 1000, 200), _sse_reply(bad_text, 1100, 50)]
    )

    with pytest.raises(StructuredOutputError) as caught:
        _ask_for_a_thing(client)

    metrics = caught.value.metrics
    assert metrics is not None
    assert (metrics.input_tokens, metrics.output_tokens) == (2100, 250)
    assert metrics.cost_usd == pytest.approx(cost_usd(MODEL, 2100, 250))
    assert metrics.rejected_cost_usd == pytest.approx(metrics.cost_usd)


def test_a_reply_rejected_by_our_own_check_is_counted_too() -> None:
    """The other route to a repair: the SDK accepts the reply and our own validation doesn't."""
    client = LLMClient(api_key="sk-test-not-real")
    client._client.messages = FakeMessagesResource(  # type: ignore[assignment]
        [
            structured_response({"name": "x", "score": 99}, input_tokens=10, output_tokens=5),
            structured_response({"name": "x", "score": 5}, input_tokens=20, output_tokens=6),
        ]
    )

    _, metrics = _ask_for_a_thing(client)

    assert (metrics.input_tokens, metrics.output_tokens) == (30, 11)
    assert metrics.rejected_cost_usd == pytest.approx(cost_usd(MODEL, 10, 5))


def test_a_rejected_reply_still_counts_when_the_fallback_model_answers() -> None:
    down = anthropic.InternalServerError(
        message="down",
        response=httpx2.Response(500, request=httpx2.Request("POST", "https://example.test")),
        body=None,
    )
    client = LLMClient(api_key="sk-test-not-real", fallback_model="claude-sonnet-5")
    client._client.messages = FakeMessagesResource(  # type: ignore[assignment]
        [
            structured_response({"name": "x", "score": 99}, input_tokens=10, output_tokens=5),
            *[down] * 4,
            structured_response({"name": "x", "score": 5}, input_tokens=20, output_tokens=6),
        ]
    )

    _, metrics = _ask_for_a_thing(client)

    assert metrics.used_fallback_model is True
    assert metrics.cost_usd == pytest.approx(
        cost_usd(MODEL, 10, 5) + cost_usd("claude-sonnet-5", 20, 6)
    )


def test_the_eval_gate_counts_failed_calls_against_its_budget() -> None:
    gate = _load_eval_gate()
    client = LLMClient(api_key="sk-test-not-real")
    client._client.messages = FakeMessagesResource(  # type: ignore[assignment]
        [structured_response({"name": "x", "score": 99}, input_tokens=10, output_tokens=5)] * 2
    )
    tracked = gate._CostTrackingLLMClient(client, max_budget_usd=2.0)

    with pytest.raises(StructuredOutputError):
        _ask_for_a_thing(tracked)

    assert tracked.total_cost_usd == pytest.approx(2 * cost_usd(MODEL, 10, 5))


def _load_eval_gate() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / "run_eval_gate.py"
    spec = importlib.util.spec_from_file_location("run_eval_gate", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["run_eval_gate"] = module
    spec.loader.exec_module(module)
    return module


# -- 2. failure -------------------------------------------------------------------------------

PRIVATE_FINDING = "Diageo's rebate is 3%"

PLAN = structured_response(
    {"tasks": [{"agent": "knowledge", "objective": "rebate terms", "constraints": {}}]}
)
DRAFT = structured_response(
    {"answer": "The rebate is 3%.", "cited_tasks": ["t0"], "conflicts_noted": []}
)
PASS = structured_response(
    {
        "grounded": True,
        "citations_ok": True,
        "sufficient": True,
        "contradictions": [],
        "feedback": "",
    }
)
#: Two of these in a row (the first try and its repair) make a call fail for good.
UNUSABLE = structured_response({"wrong": "shape"})
ONE_CALL = cost_usd("claude-sonnet-5", 100, 20)  # the fakes' default token counts


def _refused() -> anthropic.BadRequestError:
    return anthropic.BadRequestError(
        message="credit balance too low",
        response=httpx2.Response(400, request=httpx2.Request("POST", "https://example.test")),
        body=None,
    )


def _specialist(spec: TaskSpec) -> AgentResult:
    return AgentResult(
        task_id=spec.task_id,
        agent="knowledge",
        status="ok",
        findings=PRIVATE_FINDING,
        data_classes=["confidential"],
        cost_usd=0.01,
        latency_s=0.5,
        llm_calls=2,
    )


def _orchestrator(
    responses: list[Any], tmp_path: Path, **kwargs: Any
) -> tuple[Orchestrator, SpendTracker]:
    llm = LLMClient(api_key="sk-test-not-real")
    llm._client.messages = FakeMessagesResource(responses)  # type: ignore[assignment]
    spend = SpendTracker(tmp_path / "spend.json")
    executors = kwargs.pop("executors", {"knowledge": _specialist})
    orch = Orchestrator(
        llm, executors=executors, input_gate=InputGate(spend_tracker=spend), **kwargs
    )
    return orch, spend


def _ask(orch: Orchestrator, thread_id: str | None = None) -> tuple[list[Any], OrchestratorResult]:
    events = list(orch.stream_answer("What are the rebate terms?", "analyst", thread_id=thread_id))
    results = [e.result for e in events if e.type == "result"]
    assert len(results) == 1, "every question must end with exactly one result"
    assert events[-1].type == "result"
    assert results[0] is not None
    return events, results[0]


def test_a_failed_plan_ends_cleanly_and_is_paid_for(tmp_path: Path) -> None:
    orch, spend = _orchestrator([UNUSABLE, UNUSABLE], tmp_path)

    _, result = _ask(orch)

    assert result.answer == FAILED_MESSAGE
    assert (result.failed_step, result.error_type) == ("plan", "StructuredOutputError")
    assert result.verified is False
    assert result.total_cost_usd == pytest.approx(2 * ONE_CALL)
    assert spend.spent_today("analyst") == pytest.approx(result.total_cost_usd)


def test_a_refused_request_ends_cleanly_too(tmp_path: Path) -> None:
    """For example, no credit left: Anthropic refuses the call, and nothing is billed."""
    orch, _ = _orchestrator([_refused()], tmp_path)

    _, result = _ask(orch)

    assert (result.failed_step, result.error_type) == ("plan", "BadRequestError")
    assert result.total_cost_usd == 0.0
    assert "credit balance" not in result.model_dump_json()


def test_a_failed_draft_counts_the_specialists_but_does_not_show_their_findings(
    tmp_path: Path,
) -> None:
    orch, spend = _orchestrator([PLAN, UNUSABLE, UNUSABLE], tmp_path)

    _, result = _ask(orch)

    assert result.failed_step == "draft"
    assert result.answer == FAILED_MESSAGE
    # plan + the specialist + the two unusable drafts
    assert result.total_cost_usd == pytest.approx(ONE_CALL + 0.01 + 2 * ONE_CALL)
    assert result.llm_calls == 1 + 2 + 1
    assert spend.spent_today("analyst") == pytest.approx(result.total_cost_usd)
    # The Guardian never saw these findings, so they must not leave the building.
    assert PRIVATE_FINDING not in result.model_dump_json()


def test_a_failed_check_holds_the_draft_for_review(tmp_path: Path) -> None:
    orch, spend = _orchestrator([PLAN, DRAFT, UNUSABLE, UNUSABLE], tmp_path)

    events, result = _ask(orch)

    # Straight to finalize and the Guardian: no pointless rewrite, and no way round the Guardian.
    assert [e.node for e in events if e.type == "node"] == [
        "plan",
        "run_specialist",
        "draft",
        "verify",
        "finalize",
        "guardian",
    ]
    assert (result.failed_step, result.error_type) == ("verify", "StructuredOutputError")
    assert result.verified is False
    assert result.guardian_verdict is not None
    assert result.guardian_verdict.outcome == "escalate"
    assert result.pending_review is not None
    assert result.answer != "The rebate is 3%."
    assert result.total_cost_usd == pytest.approx(2 * ONE_CALL + 0.01 + 2 * ONE_CALL)
    assert spend.spent_today("analyst") == pytest.approx(result.total_cost_usd)


def test_a_normal_answer_has_no_failure_marks(tmp_path: Path) -> None:
    orch, spend = _orchestrator([PLAN, DRAFT, PASS], tmp_path)

    _, result = _ask(orch)

    assert (result.failed_step, result.error_type) == (None, None)
    assert result.answer == "The rebate is 3%."
    assert result.total_cost_usd == pytest.approx(3 * ONE_CALL + 0.01)
    assert spend.spent_today("analyst") == pytest.approx(result.total_cost_usd)


def test_the_same_conversation_works_again_after_a_failure(tmp_path: Path) -> None:
    orch, _ = _orchestrator(
        [PLAN, UNUSABLE, UNUSABLE, PLAN, DRAFT, PASS],
        tmp_path,
        checkpoint_path=str(tmp_path / "threads.sqlite"),
    )

    _, first = _ask(orch, thread_id="t")
    _, second = _ask(orch, thread_id="t")

    assert first.failed_step == "draft"
    assert second.failed_step is None
    assert second.answer == "The rebate is 3%."
    assert len(second.results) == 1  # nothing left over from the failed run


def test_a_bug_in_our_own_code_still_stops_loudly(tmp_path: Path) -> None:
    """Only "Claude gave us nothing usable" is handled. The eval gate's budget stop is a
    RuntimeError raised from inside a Claude call, and must never be turned into a polite answer."""
    orch, _ = _orchestrator([RuntimeError("budget exhausted")], tmp_path)

    with pytest.raises(RuntimeError, match="budget exhausted"):
        _ask(orch)


def test_a_specialist_that_fails_still_reports_what_it_paid(tmp_path: Path) -> None:
    paid = LLMClient(api_key="sk-test-not-real")
    paid._client.messages = FakeMessagesResource(  # type: ignore[assignment]
        [structured_response({"name": "x", "score": 99}, input_tokens=10, output_tokens=5)] * 2
    )

    def _fails(_spec: TaskSpec) -> AgentResult:
        _ask_for_a_thing(paid)
        raise AssertionError("not reached")

    orch, _ = _orchestrator([PLAN, DRAFT, PASS], tmp_path, executors={"knowledge": _fails})

    _, result = _ask(orch)

    assert result.failed_step is None  # one failed specialist never sinks the whole question
    assert result.results[0].status == "failed"
    assert result.results[0].cost_usd == pytest.approx(2 * cost_usd(MODEL, 10, 5))


def test_the_api_stream_ends_properly_when_a_call_fails(tmp_path: Path) -> None:
    """What the browser gets: a normal, finished stream, and the user's daily budget is charged."""
    orch, _ = _orchestrator([UNUSABLE, UNUSABLE], tmp_path)
    auth = AuthStore(tmp_path / "auth.json")
    budget = DailyBudgetTracker(tmp_path / "user_spend.json")
    key = auth.issue_api_key(role="analyst", label="x")
    app.dependency_overrides[get_auth_store] = lambda: auth
    app.dependency_overrides[get_orchestrator] = lambda: orch
    app.dependency_overrides[get_user_budget_tracker] = lambda: budget
    try:
        with TestClient(app) as http:
            response = http.post(
                "/ask", json={"question": "Terms?"}, headers={"Authorization": f"Bearer {key}"}
            )
    finally:
        app.dependency_overrides.clear()

    last = json.loads(response.text.strip().split("\n\n")[-1].split("data: ", 1)[1])
    assert response.status_code == 200
    assert last["type"] == "result"
    assert last["result"]["answer"] == FAILED_MESSAGE
    assert budget.spent_today(auth.authenticate(key).key_id) == pytest.approx(2 * ONE_CALL)
