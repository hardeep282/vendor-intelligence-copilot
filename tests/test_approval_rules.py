"""Who decides on a draft, and how an answer is worded (27 Dec 2026).

Purpose : prove four things about approvals: the log names the person who decided, nobody approves
          their own draft, an email can't skip the approval, and what is allowed still works. And
          two about wording: an assumption is not a gap, and no internal task label reaches a user.
Inputs  : the real /ask and /ask/approve endpoints, and the orchestrator, with scripted Claude
          replies. No network, no key.
Outputs : pass or fail.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from copilot.agents.contracts import AgentResult, TaskSpec
from copilot.agents.orchestrator import Orchestrator, without_task_labels
from copilot.agents.specialists import run_data_analyst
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
from copilot.guardrails.audit_log import read_decisions
from copilot.guardrails.guardian import looks_like_a_message
from copilot.guardrails.policy import Role
from copilot.llm.client import LLMClient
from copilot.sql.service import TextToSqlResult
from tests.fakes.anthropic_fakes import FakeMessagesResource, structured_response

DRAFT = "Please confirm the reorder of 40 cases."
EMAIL = (
    "Subject: Our contract\n\nDear Diageo team,\n\nWe would like to talk.\n\nKind regards,\nAsha"
)


def _orchestrator(
    *,
    agent: str = "action",
    answer: str = DRAFT,
    data_class: str = "public",
    checkpoint_path: str | None = None,
    **result: Any,  # noqa: ANN401
) -> tuple[Orchestrator, FakeMessagesResource]:
    claude = FakeMessagesResource(
        [
            structured_response({"tasks": [{"agent": agent, "objective": "x", "constraints": {}}]}),
            structured_response({"answer": answer, "cited_tasks": ["t0"], "conflicts_noted": []}),
            structured_response(
                {
                    "grounded": True,
                    "citations_ok": True,
                    "sufficient": True,
                    "contradictions": [],
                    "feedback": "",
                }
            ),
        ]
    )
    llm = LLMClient(api_key="sk-test-not-real")
    llm._client.messages = claude  # type: ignore[assignment]

    def _run(spec: TaskSpec) -> AgentResult:
        fields = {"status": "ok", "findings": "x", "data_classes": [data_class], **result}
        return AgentResult.model_validate({"task_id": spec.task_id, "agent": agent, **fields})

    return Orchestrator(llm, executors={agent: _run}, checkpoint_path=checkpoint_path), claude


def _approval_rows() -> list[dict[str, object]]:
    return [row for row in read_decisions() if row["event"] == "approval_decision"]


class _Office:
    """The web app with some people in it. Each person has their own key."""

    def __init__(self, client: TestClient, store: AuthStore) -> None:
        self._client, self._store = client, store

    def person(self, role: Role) -> tuple[dict[str, str], str]:
        """Their login header and the id of their key."""
        key = self._store.issue_api_key(role=role, label=role)
        return {"Authorization": f"Bearer {key}"}, self._store.authenticate(key).key_id

    def ask(self, who: dict[str, str]) -> dict[str, Any]:
        body = {"question": "draft it", "thread_id": "t"}
        lines = self._client.post("/ask", json=body, headers=who).text.splitlines()
        last = [line for line in lines if line.startswith("data: ")][-1]
        result: dict[str, Any] = json.loads(last.removeprefix("data: "))["result"]
        return result

    def decide(self, who: dict[str, str], decision: str) -> tuple[int, dict[str, Any]]:
        body = {"thread_id": "t", "decision": decision, "edited_answer": "Please confirm 30 cases."}
        response = self._client.post("/ask/approve", json=body, headers=who)
        return response.status_code, response.json()


@pytest.fixture
def office(tmp_path: Path) -> Iterator[_Office]:
    store = AuthStore(tmp_path / "auth.json")
    budget = DailyBudgetTracker(tmp_path / "users.json")
    orch, _ = _orchestrator(checkpoint_path=str(tmp_path / "saved.sqlite"))
    app.dependency_overrides[get_auth_store] = lambda: store
    app.dependency_overrides[get_user_rate_limiter] = lambda: RequestRateLimiter(1000)
    app.dependency_overrides[get_ip_rate_limiter] = lambda: RequestRateLimiter(1000)
    app.dependency_overrides[get_user_budget_tracker] = lambda: budget
    app.dependency_overrides[get_orchestrator] = lambda: orch
    with TestClient(app) as client:
        yield _Office(client, store)
    app.dependency_overrides.clear()


# -- who decided ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("decision", "logged"), [("approve", "approved"), ("edit", "edited"), ("reject", "rejected")]
)
def test_the_log_names_who_decided_and_who_asked(
    office: _Office, decision: str, logged: str
) -> None:
    """Before the fix the row said `role: analyst`, the person who asked, and no id at all."""
    analyst, analyst_id = office.person("analyst")
    approver, approver_id = office.person("approver")

    office.ask(analyst)
    status, _ = office.decide(approver, decision)

    assert status == 200
    (row,) = _approval_rows()
    assert row["decision"] == logged
    assert (row["role"], row["approver_id"]) == ("approver", approver_id)
    assert (row["requester_role"], row["requester_id"]) == ("analyst", analyst_id)


# -- nobody approves their own draft --------------------------------------------------------------


@pytest.mark.parametrize("decision", ["approve", "edit"])
def test_you_cannot_approve_your_own_draft(office: _Office, decision: str) -> None:
    me, _ = office.person("approver")
    colleague, _ = office.person("approver")
    assert office.ask(me)["pending_approval"] is True

    status, body = office.decide(me, decision)

    assert status == 403
    assert "can't approve it" in body["detail"]
    assert _approval_rows() == []  # nothing was decided
    # The draft is still waiting, and somebody else can release it.
    status, body = office.decide(colleague, "approve")
    assert (status, body["approval_decision"]) == (200, "approved")


def test_you_can_reject_your_own_draft(office: _Office) -> None:
    me, _ = office.person("approver")
    office.ask(me)

    status, body = office.decide(me, "reject")

    assert (status, body["approval_decision"]) == (200, "rejected")


def test_an_approver_without_a_name_cannot_release_a_draft_with_a_known_author(
    tmp_path: Path,
) -> None:
    orch, _ = _orchestrator(checkpoint_path=str(tmp_path / "saved.sqlite"))
    list(orch.stream_answer("draft it", "approver", thread_id="t", requested_by="key-1"))

    with pytest.raises(PermissionError):
        orch.resume_approval("t", "approve", approver_role="approver")

    done = orch.resume_approval("t", "approve", approver_role="approver", approver_id="key-2")
    assert done.approval_decision == "approved"


# -- an email can't skip the approval -------------------------------------------------------------


def test_an_email_without_the_action_specialist_still_waits_for_a_person(tmp_path: Path) -> None:
    """The planner (Claude) chose only `knowledge`, but the answer is an email anyway."""
    orch, _ = _orchestrator(
        agent="knowledge", answer=EMAIL, checkpoint_path=str(tmp_path / "saved.sqlite")
    )

    result = orch.answer("x?", role="analyst", thread_id="t")

    assert result.pending_approval is True
    done = orch.resume_approval("t", "approve", approver_role="approver")
    assert done.approval_decision == "approved"


def test_an_email_without_the_action_specialist_is_blocked_next_to_internal_figures(
    tmp_path: Path,
) -> None:
    orch, _ = _orchestrator(
        agent="knowledge",
        answer=EMAIL,
        data_class="internal",
        checkpoint_path=str(tmp_path / "saved.sqlite"),
    )

    result = orch.answer("x?", role="analyst", thread_id="t")

    assert result.guardian_verdict is not None
    assert result.guardian_verdict.outcome == "block"
    assert "vendor_audience_violation" in result.guardian_verdict.reason_codes
    assert result.pending_approval is False


def test_an_email_is_withheld_when_nobody_could_approve_it() -> None:
    orch, _ = _orchestrator(agent="knowledge", answer=EMAIL)

    result = orch.answer("x?", role="analyst")

    assert result.approval_decision == "withheld"
    assert "Dear Diageo" not in (result.answer or "")
    (row,) = _approval_rows()
    assert (row["role"], row["approver_id"], row["requester_role"]) == (None, None, "analyst")


@pytest.mark.parametrize(
    "text",
    [
        EMAIL,
        "Here is a draft:\n\n**Subject:** Payment terms\n\nWe would like 60 days.",
        "Subject line: Payment terms\nWe would like 60 days.",
        "Hi Asha,\n\nCan we talk about the rebate?\n\nBest,\nHardeep",
        "Good morning Mr Rao,\n\nCan we talk?\n\n*Yours sincerely*\nHardeep",
    ],
)
def test_text_written_like_a_message_is_recognised(text: str) -> None:
    assert looks_like_a_message(text)


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "Your blended margin is 28.72%. It is a ratio of sums, not an average.",
        "The subject of the contract is a rebate: 3% above 500 cases.",
        "Reorder point for DIAGEO: 1,240 units.\n\nThis uses a lead time of 2 weeks.",
        "Dear vendors cost more: the top three take 40% of freight.",
        "| Vendor | Margin |\n|---|---|\n| MARTIGNETTI | 31.98% |",
    ],
)
def test_an_ordinary_answer_is_not_taken_for_a_message(text: str | None) -> None:
    assert not looks_like_a_message(text)


# -- wording --------------------------------------------------------------------------------------


def _sql_result(**fields: Any) -> AgentResult:  # noqa: ANN401
    service = Mock()
    service.answer.return_value = TextToSqlResult(
        question="q",
        role="analyst",
        sql="SELECT 28.72 AS margin",
        rows=[{"margin": 28.72}],
        abstained=False,
        **fields,
    )
    spec = TaskSpec(task_id="t0", agent="data_analyst", objective="q", role="analyst")
    return run_data_analyst(spec, service)


def test_an_assumption_does_not_make_a_result_partial() -> None:
    result = _sql_result(assumptions=["used vendor_full_cost"])

    assert result.status == "ok"
    assert result.gaps == []
    assert result.assumptions == ["used vendor_full_cost"]


def test_figures_that_leave_something_out_are_still_partial() -> None:
    result = _sql_result(left_out=["vendors with fewer than 5 products are left out"])

    assert result.status == "partial"
    assert result.gaps == ["vendors with fewer than 5 products are left out"]


def test_the_writer_and_the_checker_see_assumptions_apart_from_gaps() -> None:
    orch, claude = _orchestrator(
        agent="knowledge",
        answer="28.72%",
        status="partial",
        gaps=["2023 is missing"],
        assumptions=["used vendor_full_cost"],
    )

    orch.answer("x?", role="analyst")

    for call in claude.calls[1:]:  # the writer, then the checker
        seen = json.dumps([call["system"], call["messages"]])
        assert "gaps: 2023 is missing | assumptions: used vendor_full_cost" in seen


def test_task_labels_do_not_reach_the_reader() -> None:
    orch, _ = _orchestrator(
        agent="knowledge", answer="Per the policy (t1), the margin (t0) is 28.72% [t0, t1]."
    )

    result = orch.answer("x?", role="analyst")

    assert result.answer == "Per the policy, the margin is 28.72%."


@pytest.mark.parametrize(
    "text", ["Tier (T1) vendors", "in 2024 (12 weeks)", "at t0 the stock is 40", "f(t10x)"]
)
def test_only_task_labels_are_removed(text: str) -> None:
    assert without_task_labels(text) == text
