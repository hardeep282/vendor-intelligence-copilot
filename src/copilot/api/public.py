"""What the browser is allowed to receive for one question.

Purpose : turn the orchestrator's full internal result into the smaller one the web API sends.
          The specialists' notes are included only when the Guardian allowed the answer and no
          draft in it is still waiting for a person.
Inputs  : an `OrchestratorResult`, which holds everything, including text nobody has checked.
Outputs : a `PublicResult`. No LLM call: these are fixed rules.

Why a separate model and not "delete a few fields": this one lists what may go out. A field added
to `OrchestratorResult` later stays on the server until somebody adds it here on purpose.

Before 27 Dec 2026 the whole internal result was sent. The Guardian had replaced the answer, but
the same package still carried the specialists' raw notes, and the page printed them (RAID R16).
A withheld draft also travelled inside `guardian_verdict.safe_answer`.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field

from copilot.agents.contracts import AgentName, AgentResult, AgentStatus
from copilot.agents.orchestrator import OrchestratorResult, PendingReview, StreamEvent
from copilot.guardrails.guardian import Guardian
from copilot.guardrails.policy import DisclosurePolicy, Role, load_policy

NOT_ALLOWED = "The specialists' notes are not shown, because the safety check held this answer."
NOT_APPROVED = "The specialists' notes are not shown, because a person must approve this draft."


class PublicNote(BaseModel):
    """One specialist. `findings` is None when its notes may not be shown."""

    agent: AgentName
    status: AgentStatus
    confidence: Literal["high", "medium", "low"]
    findings: str | None = None
    evidence: list[str] = Field(default_factory=list)


class PublicVerdict(BaseModel):
    """The outcome and its reason codes. The checks' own details stay on the server, because they
    can name the very thing that was blocked."""

    outcome: str
    reason_codes: list[str] = Field(default_factory=list)


class PublicResult(BaseModel):
    question: str
    role: Role
    answer: str | None = None
    verified: bool = False
    results: list[PublicNote] = Field(default_factory=list)
    notes_hidden: str | None = None
    guardian_verdict: PublicVerdict | None = None
    input_gate_verdict: PublicVerdict | None = None
    pending_review: PendingReview | None = None
    pending_approval: bool = False
    approval_decision: Literal["approved", "edited", "rejected", "withheld"] | None = None
    failed_step: Literal["plan", "draft", "verify"] | None = None
    total_cost_usd: float = 0.0
    total_latency_s: float = 0.0
    llm_calls: int = 0


class PublicEvent(BaseModel):
    """The same two kinds of event as `StreamEvent`, with the public result inside."""

    type: Literal["node", "result"]
    node: str | None = None
    result: PublicResult | None = None


@lru_cache
def _checks() -> tuple[Guardian, DisclosurePolicy]:
    policy = load_policy()
    return Guardian(policy), policy


def _why_hidden(result: OrchestratorResult) -> str | None:
    """None means the notes may be shown."""
    if result.pending_approval or result.approval_decision not in (None, "approved"):
        return NOT_APPROVED
    verdict = result.guardian_verdict
    if verdict is None or verdict.outcome != "allow":
        return NOT_ALLOWED
    return None


def _note(source: AgentResult, role: Role, *, hidden: bool) -> PublicNote:
    note = PublicNote(agent=source.agent, status=source.status, confidence=source.confidence)
    if hidden or source.status == "failed":
        # A failed specialist's notes are an error message, which can quote anything.
        return note
    guardian, policy = _checks()
    findings = guardian.clean_text(source.findings)
    if findings is None:
        return note
    evidence = source.evidence
    if source.agent == "data_analyst" and not policy.can_view(role, "confidential"):
        evidence = []  # it is the generated SQL, which policies/disclosure.yaml calls confidential
    cleaned = [text for item in evidence if (text := guardian.clean_text(item)) is not None]
    return note.model_copy(update={"findings": findings, "evidence": cleaned})


def public_result(result: OrchestratorResult) -> PublicResult:
    """The version of `result` that may leave the server."""
    hidden = _why_hidden(result)
    gate, guardian = result.input_gate_verdict, result.guardian_verdict
    return PublicResult(
        question=result.question,
        role=result.role,
        answer=result.answer,
        verified=result.verified,
        results=[_note(r, result.role, hidden=hidden is not None) for r in result.results],
        notes_hidden=hidden if result.results else None,
        guardian_verdict=PublicVerdict(outcome=guardian.outcome, reason_codes=guardian.reason_codes)
        if guardian
        else None,
        input_gate_verdict=PublicVerdict(outcome=gate.outcome, reason_codes=gate.reason_codes)
        if gate
        else None,
        pending_review=result.pending_review,
        pending_approval=result.pending_approval,
        approval_decision=result.approval_decision,
        failed_step=result.failed_step,
        total_cost_usd=result.total_cost_usd,
        total_latency_s=result.total_latency_s,
        llm_calls=result.llm_calls,
    )


def public_event(event: StreamEvent) -> PublicEvent:
    return PublicEvent(
        type=event.type,
        node=event.node,
        result=public_result(event.result) if event.result is not None else None,
    )


__all__ = [
    "NOT_ALLOWED",
    "NOT_APPROVED",
    "PublicEvent",
    "PublicNote",
    "PublicResult",
    "PublicVerdict",
    "public_event",
    "public_result",
]
