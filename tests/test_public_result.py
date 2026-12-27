"""What reaches the browser (RAID R16, fixed 27 Dec 2026).

Purpose : prove that the specialists' notes leave the server only when the Guardian allowed the
          answer and no draft is waiting for a person, and that the notes themselves are checked.
Inputs  : the real /ask and /ask/approve endpoints with scripted Claude replies. No network, no key.
Outputs : pass or fail.

Most tests look for a marker word in the WHOLE response body, not in one field. The old leak was
in a field nobody was looking at.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from copilot.agents.contracts import AgentResult, TaskSpec
from copilot.agents.orchestrator import Orchestrator, OrchestratorResult
from copilot.api.auth import AuthStore
from copilot.api.dependencies import (
    get_auth_store,
    get_ip_rate_limiter,
    get_orchestrator,
    get_user_budget_tracker,
    get_user_rate_limiter,
)
from copilot.api.main import app
from copilot.api.public import NOT_ALLOWED, NOT_APPROVED, PublicResult
from copilot.api.rate_limit import DailyBudgetTracker, RequestRateLimiter
from copilot.guardrails.policy import Role
from copilot.llm.client import LLMClient
from tests.fakes.anthropic_fakes import FakeMessagesResource, structured_response

NOTE = "NOTE-MARKER rebate is 3%"
DRAFT = "DRAFT-MARKER please confirm the reorder"


def _verdict(*, passed: bool) -> object:
    return structured_response(
        {
            "grounded": passed,
            "citations_ok": passed,
            "sufficient": passed,
            "contradictions": [],
            "feedback": "" if passed else "not supported",
        }
    )


def _orchestrator(
    *,
    agent: str = "knowledge",
    answer: str = "All good.",
    passed: bool = True,
    findings: str = NOTE,
    evidence: list[str] | None = None,
    data_class: str = "internal",
    checkpoint_path: str | None = None,
    fails: bool = False,
) -> Orchestrator:
    draft = structured_response({"answer": answer, "cited_tasks": ["t0"], "conflicts_noted": []})
    # A draft that never passes is written three times: the first one and two rewrites.
    rounds = 1 if passed else 3
    llm = LLMClient(api_key="sk-test-not-real")
    llm._client.messages = FakeMessagesResource(  # type: ignore[assignment]
        [
            structured_response({"tasks": [{"agent": agent, "objective": "x", "constraints": {}}]}),
            *[draft, _verdict(passed=passed)] * rounds,
        ]
    )

    def _run(spec: TaskSpec) -> AgentResult:
        if fails:
            raise ValueError(NOTE)
        return AgentResult.model_validate(
            {
                "task_id": spec.task_id,
                "agent": agent,
                "status": "ok",
                "findings": findings,
                "evidence": evidence or [],
                "data_classes": [data_class],
            }
        )

    return Orchestrator(llm, executors={agent: _run}, checkpoint_path=checkpoint_path)


@pytest.fixture
def store(tmp_path: Path) -> AuthStore:
    return AuthStore(tmp_path / "auth.json")


@pytest.fixture
def client(store: AuthStore, tmp_path: Path) -> Iterator[TestClient]:
    app.dependency_overrides[get_auth_store] = lambda: store
    app.dependency_overrides[get_user_rate_limiter] = lambda: RequestRateLimiter(1000)
    app.dependency_overrides[get_ip_rate_limiter] = lambda: RequestRateLimiter(1000)
    budget = DailyBudgetTracker(tmp_path / "users.json")
    app.dependency_overrides[get_user_budget_tracker] = lambda: budget
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _ask(
    client: TestClient, store: AuthStore, orch: Orchestrator, role: Role = "analyst"
) -> tuple[str, dict[str, Any]]:
    """The whole response body, and the final result inside it."""
    app.dependency_overrides[get_orchestrator] = lambda: orch
    key = store.issue_api_key(role=role, label="x")
    response = client.post(
        "/ask",
        json={"question": "What are the terms?", "thread_id": "t"},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert response.status_code == 200
    last = [line for line in response.text.splitlines() if line.startswith("data: ")][-1]
    return response.text, json.loads(last.removeprefix("data: "))["result"]


def test_an_allowed_answer_still_shows_the_notes(client: TestClient, store: AuthStore) -> None:
    _, result = _ask(client, store, _orchestrator(evidence=["contract-7#2"]))

    assert result["answer"] == "All good."
    assert result["notes_hidden"] is None
    assert result["results"][0]["findings"] == NOTE
    assert result["results"][0]["evidence"] == ["contract-7#2"]


@pytest.mark.parametrize(
    ("outcome", "settings"),
    [
        ("escalate", {"passed": False}),
        ("block", {"answer": "see vendor_sales_summary"}),
        ("redact", {"answer": "write to jane.doe@example.com"}),
    ],
)
def test_the_notes_stay_on_the_server_unless_the_answer_was_allowed(
    client: TestClient, store: AuthStore, outcome: str, settings: dict[str, Any]
) -> None:
    body, result = _ask(client, store, _orchestrator(**settings))

    assert result["guardian_verdict"]["outcome"] == outcome
    assert "NOTE-MARKER" not in body
    assert result["notes_hidden"] == NOT_ALLOWED
    assert [(r["agent"], r["status"]) for r in result["results"]] == [("knowledge", "ok")]


def test_the_reason_details_stay_on_the_server_too(client: TestClient, store: AuthStore) -> None:
    """The check's own explanation names the restricted table it found."""
    body, _ = _ask(client, store, _orchestrator(answer="see vendor_sales_summary"))

    assert "vendor_sales_summary" not in body
    assert "restricted_name_leak" in body


def test_a_withheld_draft_is_nowhere_in_the_response(client: TestClient, store: AuthStore) -> None:
    """No checkpointer means nobody could ever approve it. The draft used to travel inside the
    Guardian's record even though the answer had been replaced."""
    body, result = _ask(
        client,
        store,
        _orchestrator(agent="action", answer=DRAFT, findings=DRAFT, data_class="public"),
    )

    assert result["approval_decision"] == "withheld"
    assert "DRAFT-MARKER" not in body
    assert result["notes_hidden"] == NOT_APPROVED


@pytest.mark.parametrize(
    ("decision", "notes_shown"), [("approve", True), ("edit", False), ("reject", False)]
)
def test_a_draft_waiting_for_a_person(
    client: TestClient, store: AuthStore, tmp_path: Path, decision: str, notes_shown: bool
) -> None:
    orch = _orchestrator(
        agent="action", answer=DRAFT, data_class="public", checkpoint_path=str(tmp_path / "c.db")
    )
    body, waiting = _ask(client, store, orch)

    assert waiting["pending_approval"] is True
    assert waiting["answer"] == DRAFT  # the approver has to read it to decide
    assert "NOTE-MARKER" not in body
    assert waiting["notes_hidden"] == NOT_APPROVED

    approver = store.issue_api_key(role="approver", label="boss")
    decided = client.post(
        "/ask/approve",
        json={"thread_id": "t", "decision": decision, "edited_answer": "Shorter text."},
        headers={"Authorization": f"Bearer {approver}"},
    )

    assert decided.status_code == 200
    assert ("NOTE-MARKER" in decided.text) is notes_shown


def test_notes_beside_an_allowed_answer_are_checked_themselves(
    client: TestClient, store: AuthStore
) -> None:
    """The Guardian reads only the answer, so the notes need the same text checks."""
    body, result = _ask(
        client, store, _orchestrator(findings="read from vendor_sales_summary, 12 rows")
    )
    assert result["guardian_verdict"]["outcome"] == "allow"
    assert "vendor_sales_summary" not in body
    assert result["results"][0]["findings"] is None

    body, result = _ask(client, store, _orchestrator(findings="contact jane.doe@example.com"))
    assert "jane.doe" not in body
    assert result["results"][0]["findings"] == "contact [REDACTED:EMAIL_ADDRESS]"


@pytest.mark.parametrize(("role", "sql_shown"), [("analyst", True), ("viewer", False)])
def test_generated_sql_is_only_for_roles_that_may_see_confidential_data(
    client: TestClient, store: AuthStore, role: Role, sql_shown: bool
) -> None:
    orch = _orchestrator(agent="data_analyst", evidence=["SELECT Vendor FROM vendor_rankings"])
    body, result = _ask(client, store, orch, role=role)

    assert result["results"][0]["findings"] == NOTE
    assert ("SELECT Vendor" in body) is sql_shown


def test_an_error_text_from_a_specialist_is_not_sent(client: TestClient, store: AuthStore) -> None:
    body, result = _ask(client, store, _orchestrator(fails=True))

    assert result["results"][0]["status"] == "failed"
    assert "NOTE-MARKER" not in body


def test_every_internal_field_is_a_deliberate_choice() -> None:
    """Adding a field to OrchestratorResult fails here until somebody decides: public or not."""
    kept_on_the_server = {"plan", "conflicts_noted", "verify_attempts", "error_type"}

    internal = set(OrchestratorResult.model_fields)
    public = set(PublicResult.model_fields)

    assert internal - public == kept_on_the_server
    assert public - internal == {"notes_hidden"}
