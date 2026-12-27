"""The specialist time limit (RAID R12) and money spent on a question nobody waited for.

Purpose : prove that a slow specialist no longer keeps the user waiting past its limit, and that
          every cost is recorded once, however the question ends.
Inputs  : the orchestrator with scripted Claude replies and small pretend specialists; one test
          runs the real web app and hangs up halfway. No network, no key.
Outputs : pass or fail.

A slow specialist here waits for a signal from the test (`until`), not for a number of seconds. The
first version used `sleep(0.5)` and assumed the rest of the question would be quicker than that. On
a slower laptop it wasn't, and the test failed although the money was counted correctly.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any

import anyio
import pytest

from copilot.agents.contracts import AgentBudget, AgentResult, TaskSpec
from copilot.agents.orchestrator import Orchestrator, StreamEvent
from copilot.agents.run_spend import RunSpend
from copilot.api.auth import AuthStore
from copilot.api.dependencies import (
    get_auth_store,
    get_ip_rate_limiter,
    get_orchestrator,
    get_user_budget_tracker,
    get_user_rate_limiter,
)
from copilot.api.main import app
from copilot.api.rate_limit import DailyBudgetTracker, RequestRateLimiter
from copilot.guardrails.input_gate import InputGate, SpendTracker
from copilot.llm.client import LLMClient
from copilot.llm.pricing import cost_usd
from tests.fakes.anthropic_fakes import FakeMessagesResource, structured_response

ONE_CALL = cost_usd("claude-sonnet-5", 100, 20)  # what each scripted reply costs
DRAFT = structured_response({"answer": "Done.", "cited_tasks": [], "conflicts_noted": []})
PASS = structured_response(
    {
        "grounded": True,
        "citations_ok": True,
        "sufficient": True,
        "contradictions": [],
        "feedback": "",
    }
)
Executor = Callable[[TaskSpec], AgentResult]
SAFETY_S = 10.0  # only so that a broken test ends; no test needs this time to pass


def _plan(*agents: str) -> object:
    return structured_response(
        {"tasks": [{"agent": a, "objective": "x", "constraints": {}} for a in agents]}
    )


def _specialist(
    agent: str,
    *,
    cost: float = 0.01,
    until: Event | None = None,
    then_s: float = 0.0,
    ended: Event | None = None,
) -> Executor:
    """A pretend specialist. It works until `until` is set, then `then_s` longer."""

    def _run(spec: TaskSpec) -> AgentResult:
        if until is not None:
            until.wait(SAFETY_S)
            time.sleep(then_s)
        if ended is not None:
            ended.set()
        return AgentResult.model_validate(
            {
                "task_id": spec.task_id,
                "agent": agent,
                "status": "ok",
                "findings": "x",
                "cost_usd": cost,
            }
        )

    return _run


def _build(
    tmp_path: Path, executors: dict[str, Executor], *, limit_s: float = 30.0
) -> tuple[Orchestrator, SpendTracker, FakeMessagesResource]:
    claude = FakeMessagesResource([_plan(*executors), DRAFT, PASS])
    llm = LLMClient(api_key="sk-test-not-real")
    llm._client.messages = claude  # type: ignore[assignment]
    spent = SpendTracker(tmp_path / "roles.json")
    orch = Orchestrator(
        llm,
        executors=executors,  # type: ignore[arg-type]
        input_gate=InputGate(spend_tracker=spent),
        default_budget=AgentBudget(max_latency_s=limit_s),
    )
    return orch, spent, claude


def _wait_until(check: Callable[[], bool], seconds: float = SAFETY_S) -> None:
    end = time.monotonic() + seconds
    while not check() and time.monotonic() < end:
        time.sleep(0.02)
    assert check()


# -- the time limit ---------------------------------------------------------------------------


def test_the_user_does_not_wait_for_a_specialist_past_its_limit(tmp_path: Path) -> None:
    release, ended = Event(), Event()
    slow = _specialist("knowledge", until=release, ended=ended)
    orch, _, _ = _build(tmp_path, {"knowledge": slow}, limit_s=0.05)

    try:
        result = list(orch.stream_answer("x?", role="analyst"))[-1].result
        still_working = not ended.is_set()
    finally:
        release.set()

    assert still_working  # before the fix the question ended only after the specialist had
    assert result is not None
    assert result.results[0].status == "failed"


def test_a_specialist_that_ends_after_the_question_is_still_paid_for(tmp_path: Path) -> None:
    """Nobody can stop the thread, so its Claude calls are billed and must be counted."""
    release = Event()
    slow = _specialist("knowledge", until=release)
    orch, spent, _ = _build(tmp_path, {"knowledge": slow}, limit_s=0.05)
    costs: list[float] = []

    try:
        events = list(orch.stream_answer("x?", "analyst", on_spend=costs.append))
        at_the_end = list(costs)
    finally:
        release.set()

    assert events[-1].result is not None
    assert at_the_end == [pytest.approx(3 * ONE_CALL)]
    _wait_until(lambda: len(costs) == 2)
    assert costs[1] == pytest.approx(0.01)
    assert spent.spent_today("analyst") == pytest.approx(3 * ONE_CALL + 0.01)


def test_a_late_specialist_that_ends_before_the_question_is_counted_in_its_total(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Past its limit, but the answer is still being written. One total, nothing counted twice."""
    release = Event()
    slow = _specialist("knowledge", until=release)
    orch, spent, _ = _build(tmp_path, {"knowledge": slow}, limit_s=0.05)
    costs: list[float] = []

    stream = orch.stream_answer("x?", "analyst", on_spend=costs.append)
    try:
        assert next(stream).node == "plan"
        assert next(stream).node == "run_specialist"  # given up on
    finally:
        release.set()
    _wait_until(lambda: "finished after its time limit" in caplog.text)  # its cost is in
    result = list(stream)[-1].result

    assert result is not None
    assert result.results[0].status == "failed"
    assert costs == [pytest.approx(3 * ONE_CALL + 0.01)]
    assert spent.spent_today("analyst") == pytest.approx(3 * ONE_CALL + 0.01)


# -- the money --------------------------------------------------------------------------------


def test_a_normal_question_is_recorded_once_before_the_answer_goes_out(tmp_path: Path) -> None:
    orch, spent, _ = _build(tmp_path, {"knowledge": _specialist("knowledge")})
    costs: list[float] = []

    for event in orch.stream_answer("x?", "analyst", on_spend=costs.append):
        if event.type == "result":
            assert event.result is not None
            assert costs == [pytest.approx(event.result.total_cost_usd)]
            assert spent.spent_today("analyst") == pytest.approx(event.result.total_cost_usd)

    assert costs == [pytest.approx(3 * ONE_CALL + 0.01)]


def test_closing_halfway_stops_the_work_and_records_the_cost(tmp_path: Path) -> None:
    """Closed after the quick specialist, while the slow one is still running."""
    closing = Event()
    orch, spent, claude = _build(
        tmp_path,
        {
            "knowledge": _specialist("knowledge", cost=0.01),
            "data_analyst": _specialist("data_analyst", cost=0.02, until=closing, then_s=0.1),
        },
    )
    costs: list[float] = []

    stream = orch.stream_answer("x?", "analyst", on_spend=costs.append)
    assert next(stream) == StreamEvent(type="node", node="plan")
    assert next(stream) == StreamEvent(type="node", node="run_specialist")
    closing.set()
    stream.close()

    assert sum(costs) == pytest.approx(ONE_CALL + 0.03)
    assert spent.spent_today("analyst") == pytest.approx(ONE_CALL + 0.03)
    assert len(claude.calls) == 1  # only the plan: nothing was written or checked afterwards


def test_a_bug_in_our_own_code_is_still_loud_and_its_cost_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch, spent, _ = _build(tmp_path, {"knowledge": _specialist("knowledge")})

    def _broken(_result: object) -> object:
        raise KeyError("our bug")

    monkeypatch.setattr(orch._guardian, "review", _broken)

    with pytest.raises(KeyError, match="our bug"):
        orch.answer("x?", role="analyst")

    assert spent.spent_today("analyst") == pytest.approx(3 * ONE_CALL + 0.01)


def test_the_web_app_records_the_cost_when_someone_closes_the_page(tmp_path: Path) -> None:
    """The real app, called the way the web server calls it. After the second progress message the
    browser hangs up. The slow specialist works on for a moment after that."""
    page_closed = Event()
    orch, spent, claude = _build(
        tmp_path,
        {
            "knowledge": _specialist("knowledge", cost=0.01),
            "data_analyst": _specialist("data_analyst", cost=0.02, until=page_closed, then_s=0.5),
        },
    )
    store = AuthStore(tmp_path / "auth.json")
    key = store.issue_api_key(role="analyst", label="x")
    budget = DailyBudgetTracker(tmp_path / "users.json")
    app.dependency_overrides = {
        get_auth_store: lambda: store,
        get_orchestrator: lambda: orch,
        get_user_budget_tracker: lambda: budget,
        get_user_rate_limiter: lambda: RequestRateLimiter(1000),
        get_ip_rate_limiter: lambda: RequestRateLimiter(1000),
    }

    async def _visit() -> None:
        hung_up = anyio.Event()
        body = json.dumps({"question": "x?"}).encode()
        inbox: list[dict[str, Any]] = [{"type": "http.request", "body": body, "more_body": False}]
        seen = 0

        async def receive() -> dict[str, Any]:
            if inbox:
                return inbox.pop()
            await hung_up.wait()
            return {"type": "http.disconnect"}

        async def send(message: Any) -> None:  # noqa: ANN401 -- the ASGI message shape
            nonlocal seen
            seen += message.get("body", b"").count(b"event: node")
            if seen >= 2:
                hung_up.set()
                page_closed.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "path": "/ask",
            "raw_path": b"/ask",
            "query_string": b"",
            "headers": [
                (b"content-type", b"application/json"),
                (b"authorization", f"Bearer {key}".encode()),
            ],
            "client": ("127.0.0.1", 1),
            "server": ("test", 80),
            "scheme": "http",
        }
        with anyio.fail_after(3 * SAFETY_S):
            await app(scope, receive, send)

    try:
        anyio.run(_visit)
    finally:
        app.dependency_overrides.clear()

    assert len(claude.calls) == 1
    assert spent.spent_today("analyst") == pytest.approx(ONE_CALL + 0.03)
    assert budget.spent_today(store.authenticate(key).key_id) == pytest.approx(ONE_CALL + 0.03)


def test_a_cost_that_arrives_after_the_end_is_recorded_on_its_own() -> None:
    recorded: list[float] = []
    spend = RunSpend(recorded.append)

    spend.add(0.01)
    spend.add(0.02)
    spend.close()
    spend.close()  # a second call must not record the total twice
    spend.add(0.0)
    spend.add(0.005)

    assert recorded == [pytest.approx(0.03), 0.005]


def test_two_questions_ending_together_do_not_lose_a_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tracker = SpendTracker(tmp_path / "roles.json")
    load = tracker._load

    def _slow_load() -> dict[str, dict[str, float]]:
        data = load()
        time.sleep(0.005)  # widen the gap between reading the old total and writing the new one
        return data

    monkeypatch.setattr(tracker, "_load", _slow_load)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: tracker.record("analyst", 0.01), range(24)))

    assert tracker.spent_today("analyst") == pytest.approx(0.24)
