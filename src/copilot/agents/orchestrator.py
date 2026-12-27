"""Day 6 step 3: the Orchestrator -- typed plan, `Send` fan-out for independent tasks, join,
merge and (logged-only, per the sprint doc's cut-first) conflict handling.

Purpose : master prompt C3's main agent. Turns one user question into a typed plan (a list of
          `TaskSpec`s, one per specialist needed), runs every planned task -- independent ones
          in parallel via LangGraph's `Send` -- collects their `AgentResult`s, and drafts the
          one answer the user actually sees. The Orchestrator is the only agent that talks to
          the user (C3); specialists never do.
Inputs  : a plain-text question + a Role. Also, at construction time, an `LLMClient` and a
          mapping of `AgentName -> SpecialistExecutor` -- the already-built, already-tested
          `run_*` functions from `copilot.agents.specialists`, wired in by the caller.
Outputs : an `OrchestratorResult` -- the plan, every specialist's `AgentResult`, the drafted
          answer, any conflicts noted (logged, not resolved -- see below), and cost/latency/
          call accounting across the whole run.

**Why specialists are injected as a dict of callables, not constructed here:** each specialist
needs a different real dependency (`TextToSqlService`, a DuckDB connection, a
`CorrectiveRagService` + its `PermissionedRetriever`, an `LLMClient`) -- the Orchestrator's job
is coordination, not reproducing Day 3-5's service wiring a second time. This also makes the
Orchestrator trivially testable: tests inject fake executors and never need a real snapshot,
Chroma index, or API key to exercise the plan/fan-out/merge/draft logic itself (the specialists'
own correctness is Day 6 step 2's job, already covered there).

**Conflict handling is logged only, not resolved** (sprint doc Day 6 cut-first list): the draft
step asks the model to name any disagreement it notices between specialists' findings in
`conflicts_noted`, but nothing here re-queries a specialist or arbitrates between them. A later
day can act on `conflicts_noted` without this module changing.

**A specialist executor raising is caught, not let crash the graph:** one specialist's bug
(or Day 5's known "needs a real API key" case) shouldn't take down every other task in the plan.
A raised exception becomes a `status="failed"` `AgentResult` with the exception message in
`gaps`, so the draft step can say plainly what's missing -- same posture `run_data_analyst`/
`run_knowledge` already take toward their own services' abstentions.

**Day 6 step 4: the Verifier.** After `draft`, a separate judge call (`orchestrator_verify`)
checks the drafted answer against the specialist findings it was supposed to be built from --
numeric grounding, citations, sufficiency, contradictions between agents -- same propose/
critique/revise/accept shape `ModelSelectionAgent` already uses (`_verify` is the critique,
`_revise_draft` is the pure, LLM-free bookkeeping step that folds the verdict's feedback back
into state, mirroring `_revise`/`MAX_REVISIONS` there). If the draft fails verification, it loops
back to `draft` with that feedback for a redraft, up to `MAX_VERIFICATION_LOOPS` times; after
that it finalizes anyway with `verified=False` rather than looping forever -- a worse answer
delivered honestly-flagged beats no answer at all.

**Day 6 step 5: per-agent budgets, enforced.** `TaskSpec.budget` (an `AgentBudget`) was defined
in step 1 but only ever checked by `AgentResult.exceeds()`, which nothing called -- step 5 is
that call site. `_run_specialist` now (a) waits on the executor through a thread pool bounded by
`budget.max_latency_s`, turning a stuck specialist into a `status="failed"` result instead of an
unbounded hang (the Orchestrator stops *waiting*; it cannot forcibly stop arbitrary synchronous
Python code, so a runaway specialist's thread may still be running in the background -- same
honest limitation `concurrent.futures`-based timeouts always have), and (b) downgrades an
otherwise-`ok` result to `partial` with the specific overage named in `gaps` when
`AgentResult.exceeds(budget)` is true, so a specialist that quietly blew its cost/call budget
is never reported as if nothing happened.

**Day 7 step 4: the Guardian, non-bypassable.** `finalize` no longer edges straight to `END`;
it now edges to a new `guardian` node (`copilot.guardrails.guardian.Guardian`). There is exactly
one path through this graph from `plan` to `END`, and it always passes through `guardian` --
see `test_orchestrator.py`'s topology test for the proof. `OrchestratorResult.answer` is the
Guardian's `safe_answer` by the time `answer()` returns it to a caller; the full verdict is kept
on `OrchestratorResult.guardian_verdict`.

**Day 7 step 5: the approval gate (master prompt C5).** An Action draft (a renegotiation email,
a reorder recommendation -- `run_action` never sends anything itself) that the Guardian didn't
already BLOCK/ESCALATE stops one node short of `END`: `_approval_gate` calls LangGraph's
`interrupt()`, pausing the graph with the draft and verdict as the interrupt payload, until a
human with the `approver`/`admin` role calls `resume_approval()`. `_route_after_guardian` is the
conditional edge that decides whether a run needs this stop at all -- no Action draft, or the
Guardian already BLOCKed/ESCALATEd it, routes straight to `END` instead, same as before this
step. `interrupt()`/`Command(resume=...)` require a checkpointer (confirmed with a throwaway
smoke script against `SqliteSaver` before wiring this in -- resuming without one raises
`RuntimeError` from LangGraph itself); an `Orchestrator` built without `checkpoint_path` (most
existing tests, and any one-shot caller that never intends to resume a paused run) skips the
gate entirely rather than pausing on a run nothing can ever resume -- same "real thing needs
real infrastructure, skip it gracefully otherwise" posture `_run_specialist`'s budget timeouts
and Day 6's Studio cut-first already take. An `edit` decision is re-run through
`self._guardian.review()` before its text is accepted, because an approver's edit is new,
unreviewed text -- see `_approval_gate`'s own docstring. `resume_approval()` checks
`approver_role` in Python *before* touching the graph at all, so a non-approver can't resume a
paused thread even by guessing its `thread_id`.

**Day 7 step 6: the input gate.** `answer()`'s first line of work, before `plan` or anything
else: `self._input_gate.review(question, role)` (`copilot.guardrails.input_gate.InputGate`) --
kill switch, input length, injection heuristics, scope, rate limit, daily spend cap, cheapest
first. A BLOCK returns an `OrchestratorResult` with the gate's safe message straight away; the
graph never even starts, so nothing was spent. On a normal run, `answer()` records the real
`total_cost_usd` the run spent against the role's daily cap once it's known (`InputGate.
record_spend`) -- the gate can only ever check *past* spend against the cap, since it runs before
this request's own cost exists yet.

**27 Dec 2026: counting the cost.** Each paid step adds its cost to a `RunSpend`
(`copilot.agents.run_spend`), which LangGraph hands to the nodes as `runtime.context`. It is
recorded once when the question ends, including when the caller stops listening halfway.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Generator
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import closing
from typing import Annotated, Any, Literal, TypedDict, cast

from anthropic import AnthropicError
from anthropic.types import MessageParam
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, Send, interrupt
from langsmith.run_helpers import LangSmithExtra
from pydantic import BaseModel, ConfigDict, Field

from copilot.agents.contracts import AgentBudget, AgentName, AgentResult, TaskSpec
from copilot.agents.run_spend import RunSpend
from copilot.guardrails.audit_log import log_approval, log_decision
from copilot.guardrails.canary import canary_line
from copilot.guardrails.guardian import Guardian, GuardianVerdict, needs_approval
from copilot.guardrails.input_gate import GateVerdict as InputGateVerdict
from copilot.guardrails.input_gate import InputGate
from copilot.guardrails.policy import Role
from copilot.llm.client import Effort, LLMClient
from copilot.llm.prompts import load_prompt
from copilot.llm.types import CallMetrics, LLMCallError

log = logging.getLogger("copilot.orchestrator")

SpecialistExecutor = Callable[[TaskSpec], AgentResult]

MAX_VERIFICATION_LOOPS = 2

_ROSTER = {
    "data_analyst": "figures from the database via text-to-SQL (lookups, aggregations)",
    "forecasting_risk": "demand forecasts and SKU risk scores",
    "inventory_planning": "safety stock, reorder point, EOQ -- needs forecasting_risk's output",
    "knowledge": "definitions, methodology, contract terms via grounded document retrieval",
    "action": "drafts a renegotiation email or reorder recommendation -- never sends anything",
}


def _roster_block() -> str:
    return "\n".join(f"- {name}: {desc}" for name, desc in _ROSTER.items())


# Fixed 2 Nov 2026. Until then `PlannedTask.constraints` was an open `dict[str, str]`. The
# Anthropic SDK turns an `output_format` model into a strict JSON schema, and a strict schema
# can't hold an open object, so `anthropic.transform_schema` quietly rewrote it as an object with
# NO properties and `additionalProperties: false`: the only value the model could produce was
# `{}`. Every real plan since Day 6 arrived with empty constraints, and the plan prompt's rules
# asking for vendor_name, level and draft_type never reached the code. Found by reading the saved
# checkpoints of the 2 Nov golden run (oq-008: no draft_type, so the default vendor email was
# drafted and correctly blocked; oq-006: no horizon_months, so 3 months instead of 2). The tests
# missed it because the fake LLM skips the SDK's schema step;
# `test_no_structured_output_schema_has_a_closed_empty_object` now runs every output model
# through that same step. NOTE: a model's docstring and field descriptions are sent to the LLM
# as part of the schema, so keep them short and written for the model.
class PlanConstraints(BaseModel):
    """Optional settings for one task. Fill only the fields the planning rules ask for."""

    model_config = ConfigDict(extra="ignore")

    vendor_name: str | None = None
    level: Literal["vendor", "portfolio"] | None = None
    draft_type: Literal["renegotiation_email", "reorder_recommendation"] | None = None
    horizon_months: int | None = Field(default=None, ge=1, le=12)
    service_level: float | None = Field(default=None, gt=0, lt=1)
    lead_time_periods: float | None = Field(default=None, gt=0)
    ordering_cost_per_order: float | None = Field(default=None, gt=0)
    holding_cost_per_unit_per_year: float | None = Field(default=None, gt=0)
    run_risk_classifier: bool | None = None
    context: str | None = None

    def as_dict(self) -> dict[str, str]:
        """The flat string map `TaskSpec.constraints` carries; unset fields are left out."""
        out: dict[str, str] = {}
        for key, value in self.model_dump(exclude_none=True).items():
            out[key] = str(value).lower() if isinstance(value, bool) else str(value)
        return out


class PlannedTask(BaseModel):
    """One task in the Orchestrator's plan -- becomes a `TaskSpec` once a role/budget are
    attached (the plan itself doesn't carry those; they're the Orchestrator's to set).
    """

    agent: AgentName
    objective: str
    constraints: PlanConstraints = Field(default_factory=PlanConstraints)


class OrchestratorPlan(BaseModel):
    """Forced structured output for the orchestrator_plan prompt."""

    tasks: list[PlannedTask]


#: Words that mean "this question needs the inventory calculator". Matched as whole words or
#: phrases, case-insensitive.
INVENTORY_QUESTION = re.compile(
    r"\b(safety[\s-]+stock|re-?order[\s-]+points?|economic\s+order\s+quantity|EOQ|"
    r"order\s+quantity|how\s+much\s+to\s+order)\b",
    re.IGNORECASE,
)

#: Constraints worth copying onto an added task, so it runs at the same level as its siblings.
_LEVEL_KEYS = ("level", "vendor_name")


def ensure_inventory_tasks(question: str, tasks: list[PlannedTask]) -> list[PlannedTask]:
    """Make sure an inventory question reaches the inventory calculator.

    Added 2 Nov 2026. In the full golden run the planner sent "Compute the safety stock for
    DIAGEO CHATEAU ESTATE WINES at a 95% service level" to no inventory specialist at all, so
    no safety stock was ever computed and the answer was escalated as unverified. Choosing the
    right specialist for a safety-stock question is not a judgement call, so it shouldn't
    depend on the model remembering: if the question names safety stock, a reorder point or an
    order quantity, `inventory_planning` is added when missing, and `forecasting_risk` too
    (the plan prompt pairs them, and the forecast's warnings are what tell the reader how much
    to trust the inventory numbers).

    Added tasks take the question itself as their objective and copy the level/vendor
    constraints of a related task already in the plan, if there is one; otherwise
    `resolve_level` finds the vendor in the question, as it does for any task.
    """
    if not INVENTORY_QUESTION.search(question):
        return tasks
    present = {t.agent for t in tasks}
    related = next(
        (t for t in tasks if t.agent in ("inventory_planning", "forecasting_risk", "action")),
        None,
    )
    level_only = (
        PlanConstraints(**related.constraints.model_dump(include=set(_LEVEL_KEYS)))
        if related
        else PlanConstraints()
    )
    added = [
        PlannedTask(agent=agent, objective=question, constraints=level_only.model_copy())
        for agent in ("forecasting_risk", "inventory_planning")
        if agent not in present
    ]
    return [*tasks, *added]


class DraftAnswer(BaseModel):
    """Forced structured output for the orchestrator_draft prompt."""

    answer: str
    cited_tasks: list[str] = Field(default_factory=list)
    conflicts_noted: list[str] = Field(default_factory=list)


def _findings_block(results: list[AgentResult]) -> str:
    """The specialists' notes as the writer and the Verifier both see them. Gaps (something is
    missing) and assumptions (how the query was built) are labelled separately."""

    def line(r: AgentResult) -> str:
        text = f"[{r.task_id}] {r.agent} (status={r.status}, confidence={r.confidence}): "
        text += r.findings
        if r.gaps:
            text += f" | gaps: {'; '.join(r.gaps)}"
        if r.assumptions:
            text += f" | assumptions: {'; '.join(r.assumptions)}"
        return text

    return "\n".join(line(r) for r in results) or "(no specialists were needed for this question)"


class PendingReview(BaseModel):
    """Day 8, ADR-006 question 2: set on `OrchestratorResult` whenever the Guardian's outcome is
    ESCALATE, so a caller (the `/ask` API, the UI) can render a visible "pending review" status
    instead of the Day-7-shipped behaviour of silently withholding the result until someone
    manually finds it in `guardian_log.jsonl`. `answer` on the result is still the Guardian's
    `_ESCALATE_MESSAGE` text either way -- this is the structured, reason-coded companion to it,
    not a replacement for it.
    """

    review_id: str
    reason_codes: list[str]


class VerifierVerdict(BaseModel):
    """Forced structured output for the orchestrator_verify prompt (Day 6 step 4)."""

    grounded: bool
    citations_ok: bool
    sufficient: bool
    contradictions: list[str] = Field(default_factory=list)
    feedback: str = ""

    @property
    def passed(self) -> bool:
        return self.grounded and self.citations_ok and self.sufficient and not self.contradictions


#: The writer's notes carry a label per task: "[t0] data_analyst ...". It may only use them in
#: `cited_tasks`, but a real answer on 27 Dec 2026 said "the documented policy (t1)". The prompt
#: now forbids it, and this removes the ones that slip through.
_TASK_LABEL = re.compile(r"\s*[(\[]\s*t\d+(?:\s*(?:,|/|&|and)\s*t\d+)*\s*[)\]]")


def without_task_labels(answer: str) -> str:
    """Take "(t0)", "[t1]" and "(t0, t1)" out of an answer. Nothing else changes."""
    return _TASK_LABEL.sub("", answer)


#: Shown instead of an Action draft when no approver can ever review it (see
#: `Orchestrator._withhold_action`). Plain English, no draft text, nothing to act on.
WITHHELD_ACTION_MESSAGE = (
    "This request produced an action draft that needs a human approver, but approvals are not "
    "enabled in this setup, so the draft has been held back and not shown."
)


#: The orchestrator's own three Claude calls (the specialists' failures are handled separately,
#: in `Orchestrator._run_specialist`).
LlmStep = Literal["plan", "draft", "verify"]

#: "Claude could not give us a usable reply": the API failed after every retry, refused the
#: request, or never returned the required shape. Kept this narrow on purpose. A bug in our own
#: code, or the eval gate's budget stop, must still stop the run loudly.
_LLM_FAILURES: tuple[type[Exception], ...] = (AnthropicError, LLMCallError)

#: Shown when planning or drafting fails. Fixed text, like the input gate's messages: it contains
#: nothing a model or a specialist wrote, so there is nothing in it for the Guardian to check.
FAILED_MESSAGE = (
    "Something went wrong while working on this question, so there is no answer to show. "
    "Nothing was sent or changed. Please try again in a minute."
)


class StepFailed(RuntimeError):
    """Planning or drafting got no usable reply, so this question can't be answered."""

    def __init__(self, step: LlmStep, cause: Exception) -> None:
        super().__init__(f"{step} failed: {type(cause).__name__}")
        self.step: LlmStep = step
        self.cause = cause


def _paid_for(exc: BaseException) -> CallMetrics | None:
    """What a failed call still cost (`StructuredOutputError.metrics`), if it is known."""
    metrics = getattr(exc, "metrics", None)
    return metrics if isinstance(metrics, CallMetrics) else None


def _count_failed_call(spend: RunSpend, exc: BaseException) -> None:
    """Add what a failed call still cost, when the error knows it."""
    if (paid := _paid_for(exc)) is not None:
        spend.add(paid.cost_usd)


def _count_late_result(spend: RunSpend, late: Future[AgentResult]) -> None:
    """Runs when a specialist that was given up on finally ends. Its answer is ignored, but its
    Claude calls were billed, so their cost still counts."""
    exc = late.exception()
    if exc is None:
        spend.add(late.result().cost_usd)
    else:
        _count_failed_call(spend, exc)
    log.warning("a specialist finished after its time limit; its result was not used")


class OrchestratorResult(BaseModel):
    question: str
    role: Role
    plan: list[TaskSpec] = Field(default_factory=list)
    results: list[AgentResult] = Field(default_factory=list)
    answer: str | None = None
    conflicts_noted: list[str] = Field(default_factory=list)
    verified: bool = False
    verify_attempts: int = 0
    total_cost_usd: float = 0.0
    total_latency_s: float = 0.0
    llm_calls: int = 0
    # Day 7 step 4: set by the graph's mandatory "guardian" node, the one place between
    # "finalize" and END (see `_build_graph`/the topology test in test_orchestrator.py). `answer`
    # above is already the Guardian's `safe_answer` by the time a caller sees this object --
    # `guardian_verdict` is kept alongside it as the full record (outcome, every finding, reason
    # codes), not a second, possibly-unsafe copy of the original draft.
    guardian_verdict: GuardianVerdict | None = None
    # Day 7 step 5: set by `answer()` when the graph paused inside `_approval_gate` (an Action
    # draft the Guardian allowed/redacted, awaiting an approver) -- `answer` above is still the
    # Guardian's `safe_answer` at that point; it only changes once `resume_approval()` runs.
    pending_approval: bool = False
    # "withheld": an Action draft the Guardian allowed, in an Orchestrator built with no
    # checkpointer -- no approver can ever resume it, so the draft is held back (fail closed)
    # instead of being returned as if it needed no approval. See `_withhold_action`.
    approval_decision: Literal["approved", "edited", "rejected", "withheld"] | None = None
    # Day 7 step 6: set by `answer()` when the input gate blocked this request before the graph
    # ever ran -- `plan`/`results` stay empty and `total_cost_usd` stays 0.0 in that case, since
    # nothing was spent. `None` means the gate allowed the request through (its ALLOW verdict
    # isn't worth keeping -- there's nothing to show for it).
    input_gate_verdict: InputGateVerdict | None = None
    # Day 8, ADR-006 question 2: set by `_guardian_node` when `guardian_verdict.outcome ==
    # "escalate"` -- see `PendingReview`'s own docstring. `None` for every other outcome.
    pending_review: PendingReview | None = None
    # 27 Dec 2026: set when one of the orchestrator's own Claude calls failed for good.
    # "plan"/"draft": there is no answer, and `answer` is FAILED_MESSAGE. "verify": there is a
    # draft, but nobody checked it, so `verified` is False and the Guardian holds it for review.
    # `error_type` is the error's class name only, never its text, which can quote the reply.
    failed_step: LlmStep | None = None
    error_type: str | None = None


class StreamEvent(BaseModel):
    """Day 8 step 3: one update from `Orchestrator.stream_answer()` -- a thin, already-typed
    wrapper the API's `/ask` SSE endpoint serializes straight onto the wire, one JSON object per
    server-sent event, no translation layer in `copilot.api` needing to know this graph's node
    names or internal state shape.

    `type="node"` fires once per graph node that actually ran (`node` names one of this
    module's own node methods -- "plan", "run_specialist", "draft", "verify", "revise_draft",
    "finalize", "guardian", "approval_gate" -- in the order LangGraph's own `.stream(stream_mode
    ="updates")` reports them, which is execution order). It carries no payload beyond the name:
    the point is "the agent is now doing X", a progress indicator for a caller who would
    otherwise stare at a blank screen for the seconds a multi-specialist run can take, not a
    partial answer to render early (the Guardian hasn't seen anything yet).

    `type="result"` fires exactly once, last, carrying the same `OrchestratorResult` `answer()`
    has always returned -- `pending_review`/`pending_approval` on it are what the caller checks
    for an ESCALATE-pending or approval-pending run, same fields, same meaning, whether reached
    through `answer()` or `stream_answer()`.
    """

    type: Literal["node", "result"]
    node: str | None = None
    result: OrchestratorResult | None = None


class _FreshResults(list):  # type: ignore[type-arg]
    """Marker list: "start this question's findings from empty". Only ever used as the initial
    `results` value passed in by `stream_answer`; `_add_or_reset` turns it into a plain [].
    """


#: Passed as the initial `results` of every new question (1 Nov 2026). With a plain
#: `operator.add` reducer, an input of [] appends nothing, so a question asked on a thread that
#: already had a finished run kept the old run's findings. A real rerun of oq-001 mixed the first
#: run's wrong portfolio figures and its crash into the second answer this way.
FRESH_RESULTS: list[AgentResult] = _FreshResults()


def _add_or_reset(left: list[AgentResult], right: list[AgentResult]) -> list[AgentResult]:
    """Reducer for `results`: parallel specialists' outputs are appended (the "join"), but the
    FRESH_RESULTS marker at the start of a question resets the list to empty."""
    if isinstance(right, _FreshResults):
        return []
    return left + right


#: Every project type the orchestrator's state can hold, registered with the checkpoint serializer
#: (1 Nov 2026). LangGraph warned "Deserializing unregistered type ... This will be blocked in a
#: future version" whenever a saved thread was loaded, which includes resuming a paused approval.
#: Registering them keeps approvals working once LangGraph enforces the allow-list.
CHECKPOINT_TYPES: list[tuple[str, str]] = [
    ("copilot.agents.contracts", "AgentBudget"),
    ("copilot.agents.contracts", "TaskSpec"),
    ("copilot.agents.contracts", "AgentResult"),
    ("copilot.agents.orchestrator", "DraftAnswer"),
    ("copilot.agents.orchestrator", "PendingReview"),
    ("copilot.agents.orchestrator", "VerifierVerdict"),
    ("copilot.agents.orchestrator", "OrchestratorResult"),
    ("copilot.agents.orchestrator", "_FreshResults"),
    ("copilot.guardrails.guardian", "Finding"),
    ("copilot.guardrails.guardian", "GuardianVerdict"),
    ("copilot.guardrails.input_gate", "Finding"),
    ("copilot.guardrails.input_gate", "GateVerdict"),
]


def checkpoint_serde() -> JsonPlusSerializer:
    """The serializer every checkpointer in this project should use (SQLite and Postgres)."""
    return JsonPlusSerializer(allowed_msgpack_modules=CHECKPOINT_TYPES)


class _State(TypedDict):
    question: str
    role: Role
    plan: list[TaskSpec]
    current_task: TaskSpec | None
    results: Annotated[list[AgentResult], _add_or_reset]
    draft: DraftAnswer | None
    verify_attempt: int
    verify_feedback: str
    last_verdict: VerifierVerdict | None
    verify_error: str | None  # the error's class name when the checking call itself failed
    result: OrchestratorResult | None
    total_cost_usd: float
    total_latency_s: float
    llm_calls: int
    requested_by: str | None  # who asked (an API key's id), so nobody can approve their own draft


class Orchestrator:
    """Wraps an `LLMClient` and a specialist-executor map in the plan -> fan-out -> join ->
    draft -> verify loop, compiled once as a LangGraph graph in `__init__` -- same construction
    pattern `CorrectiveRagService`/`ModelSelectionAgent` already use.

    **Day 6 step 6: a local SQLite checkpointer.** Passing `checkpoint_path` compiles the graph
    with a `SqliteSaver` over that file, so a run's state is durable across process restarts and
    inspectable afterwards (e.g. with `sqlite3 <path> "select * from checkpoints"`) -- the thing
    LangGraph Studio would otherwise visualize; Studio itself is this step's cut-first item per
    the sprint doc (an external tool to point at this process, not code to build). `answer()`
    then takes an optional `thread_id` (LangGraph's checkpoint key) so a caller can resume or
    inspect one specific run; a fresh one is generated when the caller doesn't need to.

    **Day 8 step 7: a pre-built checkpointer, for Postgres.** Pass `checkpointer` instead of
    `checkpoint_path` to compile the graph against any `BaseCheckpointSaver` the caller already
    constructed -- a `PostgresSaver` over the deployed Postgres instance, in the API server's
    case (`copilot.api.dependencies.get_orchestrator`), so checkpoint state survives a process
    restart or a redeploy rather than living on one container's local disk. Building *which*
    checkpointer, and from what connection string, is deliberately the caller's job, not this
    class's -- this module stays storage-agnostic and only ever calls the `BaseCheckpointSaver`
    interface. `checkpoint_path` is kept, unchanged, for local dev and every existing test: it's
    simpler than standing up Postgres for a unit test, and SQLite's simplicity is exactly the
    point there. If both are passed, `checkpointer` wins.
    """

    def __init__(
        self,
        llm: LLMClient,
        executors: dict[AgentName, SpecialistExecutor],
        effort: Effort | None = None,
        default_budget: AgentBudget | None = None,
        checkpoint_path: str | None = None,
        checkpointer: BaseCheckpointSaver[str] | None = None,
        guardian: Guardian | None = None,
        input_gate: InputGate | None = None,
    ) -> None:
        self._llm = llm
        self._executors = executors
        self._effort = effort
        self._default_budget = default_budget or AgentBudget()
        self._checkpointer = checkpointer or (
            SqliteSaver(
                sqlite3.connect(checkpoint_path, check_same_thread=False),
                serde=checkpoint_serde(),
            )
            if checkpoint_path is not None
            else None
        )
        # Day 7 step 4: constructed once (same posture as `self._llm`/`self._executors` --
        # expensive setup, cheap reuse), injected rather than hardcoded so tests can pass a
        # Guardian built from a fake/minimal policy without touching the real
        # policies/disclosure.yaml.
        self._guardian = guardian or Guardian()
        # Day 7 step 6: same posture -- injected so tests can pass an InputGate built with a
        # fake RateLimiter/SpendTracker rather than touching real settings or `data/spend/`.
        self._input_gate = input_gate or InputGate()
        self._graph = self._build_graph()

    def answer(self, question: str, role: Role, thread_id: str | None = None) -> OrchestratorResult:
        """Run to completion and return the final result -- the pre-Day-8 interface, unchanged
        for every existing caller. Drains `stream_answer()` rather than duplicating its gate/
        graph/spend-recording logic; see that method for what actually runs.
        """
        result: OrchestratorResult | None = None
        for event in self.stream_answer(question, role, thread_id=thread_id):
            if event.type == "result":
                result = event.result
        if result is None:
            # Can't happen: stream_answer() always yields exactly one type="result" event,
            # whichever path it takes (gate block, normal finish, or paused for approval).
            # Raised rather than asserted so it survives -O, same posture as the guard it
            # replaces and CorrectiveRagService.answer()'s/ModelSelectionAgent.select()'s.
            raise RuntimeError("stream_answer() finished without yielding a result event")
        return result

    def stream_answer(
        self,
        question: str,
        role: Role,
        thread_id: str | None = None,
        *,
        requested_by: str | None = None,
        on_spend: Callable[[float], object] | None = None,
    ) -> Generator[StreamEvent]:
        """Day 8 step 3: the same run `answer()` does, but yielding a `StreamEvent` as each
        graph node completes, for the API's `/ask` SSE endpoint to forward live instead of the
        caller waiting on one blocking call for the whole multi-specialist run. `answer()` is
        now just this generator, drained for its final event -- there is exactly one place the
        input-gate check, the graph run and the spend recording happen, not two copies that
        could drift.

        Yields zero or more `type="node"` events (one per node LangGraph's own `.stream(stream_
        mode="updates")` reports, in execution order) followed by exactly one `type="result"`
        event, whether the run finished normally, was blocked at the input gate before "plan"
        ever ran, or paused inside "approval_gate" awaiting a human (see `StreamEvent`'s own
        docstring for what each carries).

        `requested_by` is who asked (the API passes the id of the caller's key, never the key). It
        is saved with a paused draft, so that `resume_approval` can refuse the same person.

        `on_spend` is called with every cost that is recorded for this question: once with the
        total when it ends, and again only if a specialist that ran past its time limit reports a
        cost later. The API uses it for the caller's own daily budget. If the caller closes this
        generator early (someone shut the page), no further step starts and the cost so far is
        still recorded.
        """
        # Day 7 step 6: the input gate runs before anything else -- a blocked request never
        # reaches "plan", never spends an LLM call, and never touches a specialist. See
        # `copilot.guardrails.input_gate`'s module docstring for why this list of checks and why
        # BLOCK-only (no redact/escalate) makes sense on the input side.
        gate_verdict = self._input_gate.review(question, role)
        if gate_verdict.outcome == "block":
            yield StreamEvent(
                type="result",
                result=OrchestratorResult(
                    question=question,
                    role=role,
                    answer=gate_verdict.message,
                    input_gate_verdict=gate_verdict,
                ),
            )
            return
        initial: _State = {
            "question": question,
            "role": role,
            "plan": [],
            "current_task": None,
            "results": FRESH_RESULTS,
            "draft": None,
            "verify_attempt": 0,
            "verify_feedback": "",
            "last_verdict": None,
            "verify_error": None,
            "result": None,
            "total_cost_usd": 0.0,
            "total_latency_s": 0.0,
            "llm_calls": 0,
            "requested_by": requested_by,
        }
        config: dict[str, Any] = {}
        if self._checkpointer is not None:
            config = {"configurable": {"thread_id": thread_id or str(uuid.uuid4())}}

        def record(cost_usd: float) -> None:
            self._input_gate.record_spend(role, cost_usd)
            if on_spend is not None:
                on_spend(cost_usd)

        spend = RunSpend(record)
        try:
            yield from self._run_graph(question, role, initial, config, spend)
        finally:
            # Runs on every ending: a normal answer (already closed, so this does nothing), an
            # error in our own code, and a caller who stopped listening.
            spend.close()

    def _run_graph(
        self,
        question: str,
        role: Role,
        initial: _State,
        config: dict[str, Any],
        spend: RunSpend,
    ) -> Generator[StreamEvent]:
        """The graph run itself, for `stream_answer`. The cost is recorded just before the result
        goes out, so the caller's next question already sees it."""
        last_result: OrchestratorResult | None = None
        interrupted = False
        # Running totals, kept outside the graph so that they survive a run that stops halfway.
        own = {"total_cost_usd": 0.0, "total_latency_s": 0.0, "llm_calls": 0}
        finished: list[AgentResult] = []
        # `closing`: when the caller stops listening, LangGraph starts no further step and waits for
        # the specialists that are already running, so their costs are in before we record.
        with closing(
            self._graph.stream(initial, config=config, context=spend, stream_mode="updates")
        ) as updates:
            while True:
                try:
                    update = next(updates)
                except StopIteration:
                    break
                except StepFailed as exc:
                    result = self._failed_result(question, role, exc, own, finished)
                    spend.close()
                    yield StreamEvent(type="result", result=result)
                    return
                for node_name, partial in update.items():
                    if isinstance(partial, dict):
                        own.update({k: partial[k] for k in own if k in partial})
                        if node_name == "run_specialist":
                            finished.extend(partial["results"])
                    if node_name == "__interrupt__":
                        # Day 7 step 5: the graph paused inside "approval_gate" rather than reaching
                        # END -- "partial" here is LangGraph's own Interrupt payload, not this
                        # graph's state; nothing new to report as a node event, but the already-
                        # captured "result" (set by "guardian", the node just before this one on
                        # every path that can pause) needs flagging before it's handed back.
                        interrupted = True
                        continue
                    yield StreamEvent(type="node", node=node_name)
                    if isinstance(partial, dict) and partial.get("result") is not None:
                        last_result = partial["result"]
        if last_result is None:
            # Can't happen: "draft" always sets "result" before END -- raised rather than
            # asserted so it survives -O, same posture as CorrectiveRagService.answer()'s and
            # ModelSelectionAgent.select()'s equivalent guards.
            raise RuntimeError("orchestrator graph reached END without producing a result")
        result = last_result
        if interrupted:
            result = result.model_copy(update={"pending_approval": True})
        # Day 7 step 6: the spend-cap half of the gate. Not recorded again on a resumed thread:
        # resume_approval() makes no Claude call.
        spend.close()
        yield StreamEvent(type="result", result=result)

    @staticmethod
    def _failed_result(
        question: str,
        role: Role,
        failure: StepFailed,
        own: dict[str, Any],
        finished: list[AgentResult],
    ) -> OrchestratorResult:
        """The result for a question that couldn't be planned or drafted: a fixed message, plus
        what the run cost up to that point. The specialists' findings are left out, because the
        Guardian never saw them.
        """
        paid = _paid_for(failure.cause)
        error_type = type(failure.cause).__name__
        log.error("orchestrator step=%s failed error=%s", failure.step, error_type)
        return OrchestratorResult(
            question=question,
            role=role,
            answer=FAILED_MESSAGE,
            total_cost_usd=own["total_cost_usd"]
            + sum(r.cost_usd for r in finished)
            + (paid.cost_usd if paid else 0.0),
            total_latency_s=own["total_latency_s"]
            + sum(r.latency_s for r in finished)
            + (paid.total_latency_s if paid else 0.0),
            llm_calls=own["llm_calls"] + sum(r.llm_calls for r in finished) + 1,
            failed_step=failure.step,
            error_type=error_type,
        )

    def resume_approval(
        self,
        thread_id: str,
        decision: Literal["approve", "edit", "reject"],
        *,
        approver_role: Role,
        approver_id: str | None = None,
        edited_answer: str | None = None,
    ) -> OrchestratorResult:
        """Day 7 step 5: the only way a paused Action-draft approval gate is ever resumed.

        `approver_role` is checked here, in plain Python, *before* `Command(resume=...)` ever
        touches the graph -- master prompt C5 names "approver role" as who may act on this gate,
        and the check has to live on this side of the boundary: `_approval_gate` only runs again
        once this call has already decided to resume it, so putting the check inside that node
        would be too late to stop an unauthorized resume from happening at all. A caller who
        doesn't hold `thread_id` has no way to resume anything; one who does but isn't an
        approver/admin is stopped right here, before touching the paused thread's state.

        **Nobody approves their own draft** (27 Dec 2026). Until then an approver could ask for an
        email and release it alone. `approver_id` is compared with the `requested_by` saved with
        the draft. Rejecting your own draft is fine, because it only stops something. If we know
        who asked but not who is approving, the answer is no. If we don't know who asked (a script,
        or a draft saved before this rule), there is nothing to compare, and the log says so.
        The ids belong to API keys: one person with two keys counts as two.
        """
        if approver_role not in ("approver", "admin"):
            raise PermissionError(
                f"role '{approver_role}' may not approve, edit or reject an Action draft "
                "(requires 'approver' or 'admin')"
            )
        if self._checkpointer is None:
            # Can't happen in practice: nothing can be paused-and-resumable without a
            # checkpointer in the first place (answer() never sets pending_approval=True for an
            # Orchestrator built without checkpoint_path). Guarded anyway rather than letting
            # LangGraph's own "Cannot use Command(resume=...) without checkpointer" RuntimeError
            # surface from deeper in the stack.
            raise RuntimeError(
                "resume_approval requires an Orchestrator built with checkpoint_path set"
            )
        config: dict[str, Any] = {"configurable": {"thread_id": thread_id}}
        requested_by = self._graph.get_state(config).values.get("requested_by")
        if (
            decision != "reject"
            and requested_by is not None
            and approver_id in (None, requested_by)
        ):
            raise PermissionError(
                "The person who asked for this draft can't approve it. Someone else with the "
                "approver or admin role has to do that. You can still reject it."
            )
        final_state = cast(
            "_State",
            self._graph.invoke(
                Command(
                    resume={
                        "decision": decision,
                        "edited_answer": edited_answer,
                        "approver_role": approver_role,
                        "approver_id": approver_id,
                    }
                ),
                config=config,
            ),
        )
        result = final_state["result"]
        if result is None:
            # Can't happen: "_approval_gate" always sets "result" before returning. Raised, not
            # asserted, for the same -O-survival reason as the other guards in this module.
            raise RuntimeError("orchestrator graph reached END without producing a result")
        return result

    # -- graph construction --------------------------------------------------------------

    def _build_graph(self) -> Any:  # noqa: ANN401 -- only ever used via the narrow .invoke()
        # call above; see CorrectiveRagService._build_graph's identical comment.
        graph: StateGraph[_State, RunSpend] = StateGraph(_State, context_schema=RunSpend)
        graph.add_node("plan", self._plan)
        graph.add_node("run_specialist", self._run_specialist)
        graph.add_node("draft", self._draft)
        graph.add_node("verify", self._verify)
        graph.add_node("revise_draft", self._revise_draft)
        graph.add_node("finalize", self._finalize)
        graph.add_node("guardian", self._guardian_node)
        graph.add_node("approval_gate", self._approval_gate)
        graph.add_node("withhold_action", self._withhold_action)
        graph.set_entry_point("plan")
        graph.add_conditional_edges("plan", self._fan_out, ["run_specialist", "draft"])
        graph.add_edge("run_specialist", "draft")
        graph.add_edge("draft", "verify")
        graph.add_conditional_edges(
            "verify", self._route_after_verify, ["finalize", "revise_draft"]
        )
        graph.add_edge("revise_draft", "draft")
        # Day 7 step 4: "guardian" is the single node between "finalize" and END -- every path
        # through this graph reaches END only via "guardian". See `test_orchestrator.py`'s
        # `test_every_path_to_end_passes_through_guardian` for the topology proof.
        graph.add_edge("finalize", "guardian")
        # Day 7 step 5: "guardian" no longer edges straight to END -- an allowed/redacted Action
        # draft routes through "approval_gate" first (`_route_after_guardian` decides per-run;
        # everything else still goes straight to END, same as before this step).
        graph.add_conditional_edges(
            "guardian", self._route_after_guardian, ["approval_gate", "withhold_action", END]
        )
        graph.add_edge("approval_gate", END)
        graph.add_edge("withhold_action", END)
        return graph.compile(checkpointer=self._checkpointer)

    # -- nodes -----------------------------------------------------------------------------

    @staticmethod
    def _ls_extra(node: str, role: Role, **extra_tags: str) -> LangSmithExtra:
        """Day 6 step 6: per-agent LangSmith run names and tags. `LLMClient.structured`/
        `.complete` are already `@traceable`, but every call surfaced under the same generic
        name/tags -- indistinguishable in a trace. `langsmith_extra` is `traceable`'s own
        call-time override (no change needed to `LLMClient` itself): it renames this one run
        `orchestrator.<node>` and tags it `orchestrator`, the node, and the requesting role, so
        a LangSmith trace can be filtered by agent the same way `AgentResult.agent` lets code
        filter by agent. A no-op (not an error) when tracing isn't configured -- same
        `langsmith_tracing`/`langsmith_api_key` gate `LLMClient._configure_tracing` already
        checks.
        """
        tags = ["orchestrator", node, f"role:{role}", *(f"{k}:{v}" for k, v in extra_tags.items())]
        return cast("LangSmithExtra", {"name": f"orchestrator.{node}", "tags": tags})

    def _plan(self, state: _State, runtime: Runtime[RunSpend]) -> dict[str, object]:
        prompt = load_prompt("orchestrator_plan")
        system = prompt.render_system(roster_block=_roster_block()) + canary_line(
            "orchestrator_plan"
        )
        messages: list[MessageParam] = [
            {
                "role": "user",
                "content": prompt.render_user(question=state["question"], role=state["role"]),
            }
        ]
        try:
            planned, metrics = cast(
                "tuple[OrchestratorPlan, CallMetrics]",
                self._llm.structured(
                    model=prompt.model,
                    system=system,
                    messages=messages,
                    output_model=OrchestratorPlan,
                    max_tokens=prompt.max_tokens,
                    effort=self._effort or prompt.effort,
                    cache_system=prompt.cache_system,
                    prompt_name=prompt.name,
                    prompt_version=prompt.version,
                    langsmith_extra=self._ls_extra("plan", state["role"]),
                ),
            )
        except _LLM_FAILURES as exc:
            _count_failed_call(runtime.context, exc)
            raise StepFailed("plan", exc) from exc
        runtime.context.add(metrics.cost_usd)
        tasks = [
            TaskSpec(
                task_id=f"t{i}",
                agent=t.agent,
                objective=t.objective,
                constraints=t.constraints.as_dict(),
                role=state["role"],
                budget=self._default_budget,
            )
            # 2 Nov 2026: inventory questions always reach the inventory calculator, whatever
            # the planner chose (see `ensure_inventory_tasks`).
            for i, t in enumerate(ensure_inventory_tasks(state["question"], planned.tasks))
        ]
        return {
            "plan": tasks,
            "total_cost_usd": state["total_cost_usd"] + metrics.cost_usd,
            "total_latency_s": state["total_latency_s"] + metrics.total_latency_s,
            "llm_calls": state["llm_calls"] + 1,
        }

    def _fan_out(self, state: _State) -> list[Send]:
        """Routing function (not a node): dispatches one `Send` per planned task, so
        independent tasks run as separate parallel invocations of `run_specialist` -- the
        `Send` mechanism LangGraph gives for exactly this (C3's "Send fan-out for independent
        tasks"). Each `Send` carries its own `current_task`, read back out in `_run_specialist`.

        An empty plan (the question needed no specialist) sends straight to `draft` instead --
        `run_specialist` is a no-op for zero tasks, and a conditional-edge router that returns
        no `Send` at all leaves the graph with nothing left to traverse, since `run_specialist`
        never runs to carry it on to `draft` via the static edge.
        """
        if not state["plan"]:
            return [Send("draft", state)]
        return [Send("run_specialist", {**state, "current_task": task}) for task in state["plan"]]

    def _run_specialist(self, state: _State, runtime: Runtime[RunSpend]) -> dict[str, object]:
        task = state["current_task"]
        if task is None:
            # Can't happen: _fan_out never sends without a task. Raised, not asserted, for the
            # same -O-survival reason as the guards above.
            raise RuntimeError("run_specialist invoked with no current_task")
        executor = self._executors.get(task.agent)
        if executor is None:
            result = AgentResult(
                task_id=task.task_id,
                agent=task.agent,
                status="failed",
                findings=f"no executor registered for agent '{task.agent}'",
                gaps=[f"no executor registered for agent '{task.agent}'"],
                confidence="low",
            )
            return {"results": [result]}

        t0 = time.perf_counter()
        pool = ThreadPoolExecutor(max_workers=1)
        future = pool.submit(executor, task)
        # Don't wait for the thread when we leave (27 Dec 2026). With `with ThreadPoolExecutor()`,
        # leaving the block waited for the specialist to finish, so the limit marked it failed
        # but saved the user no time. Python can't stop a running thread: it finishes on its own
        # (each Claude call has its own timeout), and its cost is counted when it does.
        pool.shutdown(wait=False)
        try:
            result = future.result(timeout=task.budget.max_latency_s)
        except FutureTimeoutError:
            future.add_done_callback(lambda late: _count_late_result(runtime.context, late))
            result = AgentResult(
                task_id=task.task_id,
                agent=task.agent,
                status="failed",
                findings=(
                    f"specialist exceeded its {task.budget.max_latency_s:.0f}s latency budget"
                ),
                gaps=[f"timed out after {task.budget.max_latency_s:.0f}s"],
                confidence="low",
                latency_s=time.perf_counter() - t0,
            )
        except Exception as exc:  # noqa: BLE001 -- one specialist's failure must not crash the
            # whole plan; see module docstring.
            result = AgentResult(
                task_id=task.task_id,
                agent=task.agent,
                status="failed",
                findings=f"specialist raised: {exc}",
                gaps=[str(exc)],
                confidence="low",
                # Unusable replies are still billed, so count them when the error knows the cost.
                cost_usd=paid.cost_usd if (paid := _paid_for(exc)) else 0.0,
                llm_calls=1 if paid else 0,
                latency_s=time.perf_counter() - t0,
            )
        else:
            if result.status == "ok" and result.exceeds(task.budget):
                overages = []
                if result.cost_usd > task.budget.max_cost_usd:
                    overages.append(
                        f"cost ${result.cost_usd:.4f} > ${task.budget.max_cost_usd:.4f}"
                    )
                if result.latency_s > task.budget.max_latency_s:
                    overages.append(
                        f"latency {result.latency_s:.1f}s > {task.budget.max_latency_s:.1f}s"
                    )
                if result.llm_calls > task.budget.max_llm_calls:
                    overages.append(f"llm_calls {result.llm_calls} > {task.budget.max_llm_calls}")
                result = result.model_copy(
                    update={
                        "status": "partial",
                        "gaps": [*result.gaps, "exceeded budget: " + "; ".join(overages)],
                    }
                )
        runtime.context.add(result.cost_usd)
        return {"results": [result]}

    def _draft(self, state: _State, runtime: Runtime[RunSpend]) -> dict[str, object]:
        results = state["results"]
        findings_block = _findings_block(results)

        # Only present on a redraft (loop back from _revise_draft); on the first pass the
        # specialists haven't been second-guessed yet, so the prompt gets a plain default line
        # rather than an empty section -- same reasoning the module docstring gives for
        # `orchestrator_draft`'s feedback_block.
        feedback_block = (
            f"The previous draft failed verification -- fix this: {state['verify_feedback']}"
            if state["verify_feedback"]
            else "This is the first draft; no prior verifier feedback."
        )

        prompt = load_prompt("orchestrator_draft")
        system = prompt.render_system(role=state["role"]) + canary_line("orchestrator_draft")
        messages: list[MessageParam] = [
            {
                "role": "user",
                "content": prompt.render_user(
                    question=state["question"],
                    findings_block=findings_block,
                    feedback_block=feedback_block,
                ),
            }
        ]
        try:
            draft, metrics = cast(
                "tuple[DraftAnswer, CallMetrics]",
                self._llm.structured(
                    model=prompt.model,
                    system=system,
                    messages=messages,
                    output_model=DraftAnswer,
                    max_tokens=prompt.max_tokens,
                    effort=self._effort or prompt.effort,
                    cache_system=prompt.cache_system,
                    prompt_name=prompt.name,
                    prompt_version=prompt.version,
                    langsmith_extra=self._ls_extra(
                        "draft", state["role"], attempt=str(state["verify_attempt"])
                    ),
                ),
            )
        except _LLM_FAILURES as exc:
            _count_failed_call(runtime.context, exc)
            raise StepFailed("draft", exc) from exc
        runtime.context.add(metrics.cost_usd)
        return {
            "draft": draft,
            "total_cost_usd": state["total_cost_usd"] + metrics.cost_usd,
            "total_latency_s": state["total_latency_s"] + metrics.total_latency_s,
            "llm_calls": state["llm_calls"] + 1,
        }

    def _verify(self, state: _State, runtime: Runtime[RunSpend]) -> dict[str, object]:
        draft = state["draft"]
        if draft is None:
            # Can't happen: "draft" always runs before "verify". Raised, not asserted, for the
            # same -O-survival reason as the other guards in this module.
            raise RuntimeError("verify invoked with no draft")

        results = state["results"]
        findings_block = _findings_block(results)

        prompt = load_prompt("orchestrator_verify")
        system = prompt.render_system(
            question=state["question"],
            findings_block=findings_block,
            draft_answer=draft.answer,
            cited_tasks=", ".join(draft.cited_tasks) or "(none cited)",
        ) + canary_line("orchestrator_verify")
        messages: list[MessageParam] = [{"role": "user", "content": prompt.render_user()}]
        try:
            verdict, metrics = cast(
                "tuple[VerifierVerdict, CallMetrics]",
                self._llm.structured(
                    model=prompt.model,
                    system=system,
                    messages=messages,
                    output_model=VerifierVerdict,
                    max_tokens=prompt.max_tokens,
                    effort=self._effort or prompt.effort,
                    cache_system=prompt.cache_system,
                    prompt_name=prompt.name,
                    prompt_version=prompt.version,
                    langsmith_extra=self._ls_extra(
                        "verify", state["role"], attempt=str(state["verify_attempt"])
                    ),
                ),
            )
        except _LLM_FAILURES as exc:
            # There is a draft, but nobody has checked it. Don't throw away the work, and don't
            # show it as checked either: no verdict means "unverified", which the Guardian holds
            # for a human to review.
            paid = _paid_for(exc)
            _count_failed_call(runtime.context, exc)
            log.error("orchestrator step=verify failed error=%s", type(exc).__name__)
            return {
                "last_verdict": None,
                "verify_error": type(exc).__name__,
                "total_cost_usd": state["total_cost_usd"] + (paid.cost_usd if paid else 0.0),
                "total_latency_s": state["total_latency_s"]
                + (paid.total_latency_s if paid else 0.0),
                "llm_calls": state["llm_calls"] + 1,
            }
        runtime.context.add(metrics.cost_usd)
        return {
            "last_verdict": verdict,
            "total_cost_usd": state["total_cost_usd"] + metrics.cost_usd,
            "total_latency_s": state["total_latency_s"] + metrics.total_latency_s,
            "llm_calls": state["llm_calls"] + 1,
        }

    def _route_after_verify(self, state: _State) -> str:
        """Pure routing function (no LLM call, no state mutation) -- mirrors
        `ModelSelectionAgent._route_after_critique`. Finalizes on a pass, or once
        `MAX_VERIFICATION_LOOPS` redrafts have already been spent; otherwise loops back for
        one more attempt via `_revise_draft`.
        """
        verdict = state["last_verdict"]
        if verdict is None or verdict.passed:
            # None: the checking call itself failed. Rewriting wouldn't help, because there is no
            # feedback to rewrite from. `_finalize` marks the answer unverified.
            return "finalize"
        if state["verify_attempt"] >= MAX_VERIFICATION_LOOPS:
            return "finalize"
        return "revise_draft"

    def _revise_draft(self, state: _State) -> dict[str, object]:
        """Pure bookkeeping node (no LLM call) -- mirrors `ModelSelectionAgent._revise`: turns
        the verifier's verdict into feedback text for the next `_draft` pass and advances the
        retry counter.
        """
        verdict = state["last_verdict"]
        feedback_parts: list[str] = []
        if verdict is not None:
            if verdict.feedback:
                feedback_parts.append(verdict.feedback)
            if verdict.contradictions:
                feedback_parts.append(
                    "Unresolved contradictions: " + "; ".join(verdict.contradictions)
                )
        return {
            "verify_feedback": " ".join(feedback_parts) or "verification failed",
            "verify_attempt": state["verify_attempt"] + 1,
        }

    def _finalize(self, state: _State) -> dict[str, object]:
        draft = state["draft"]
        if draft is None:
            # Can't happen: "verify" (and therefore "finalize") only ever runs after "draft"
            # has set it. Raised, not asserted, for the same -O-survival reason as above.
            raise RuntimeError("finalize invoked with no draft")
        results = state["results"]
        verdict = state["last_verdict"]

        result = OrchestratorResult(
            question=state["question"],
            role=state["role"],
            plan=state["plan"],
            results=results,
            answer=without_task_labels(draft.answer),
            conflicts_noted=draft.conflicts_noted,
            verified=bool(verdict is not None and verdict.passed),
            verify_attempts=state["verify_attempt"],
            total_cost_usd=state["total_cost_usd"] + sum(r.cost_usd for r in results),
            total_latency_s=state["total_latency_s"] + sum(r.latency_s for r in results),
            llm_calls=state["llm_calls"] + sum(r.llm_calls for r in results),
            # `.get`: a run saved before 27 Dec 2026 has no such field.
            failed_step="verify" if state.get("verify_error") else None,
            error_type=state.get("verify_error"),
        )
        return {"result": result}

    def _guardian_node(self, state: _State) -> dict[str, object]:
        """Day 7 steps 1/3/4: the mandatory final pass. Reads the `OrchestratorResult` `finalize`
        just produced, runs every Guardian check against it, and replaces `answer` with the
        verdict's `safe_answer` -- callers of `Orchestrator.answer()` only ever see Guardian-
        reviewed text, never the raw draft. The full verdict (every finding, not just the
        winning outcome) is kept on `guardian_verdict` and written to the audit log
        (`copilot.guardrails.audit_log`) before this node returns; a logging failure there is
        reported via `log_decision`'s own return value, never raised into the graph (an audit
        write problem must not itself block an already-reviewed answer from reaching the user).
        """
        result = state["result"]
        if result is None:
            # Can't happen: "guardian" only ever runs after "finalize" has set "result" (the
            # same -O-survival guard `answer()`'s own check at the bottom of this class uses).
            raise RuntimeError("guardian invoked with no result to review")
        verdict = self._guardian.review(result)
        # Day 8, ADR-006 question 2: generate the join key *before* logging, so the audit-log
        # row and the `PendingReview` the caller sees carry the identical id -- only when this
        # decision actually needs a reviewer; every other outcome logs review_id=None (nothing
        # to review, nothing to join on).
        review_id = str(uuid.uuid4()) if verdict.outcome == "escalate" else None
        log_decision(verdict, question=result.question, role=result.role, review_id=review_id)
        pending_review = (
            PendingReview(review_id=review_id, reason_codes=verdict.reason_codes)
            if review_id is not None
            else None
        )
        reviewed = result.model_copy(
            update={
                "answer": verdict.safe_answer,
                "guardian_verdict": verdict,
                "pending_review": pending_review,
            }
        )
        return {"result": reviewed}

    def _route_after_guardian(self, state: _State) -> str:
        """Pure routing function (no LLM call, no state mutation, mirrors
        `_route_after_verify`): decides whether this run needs the human approval gate at all.

        Two reasons route straight to `END`: (a) nothing in this run needs a sign-off, see
        `copilot.guardrails.guardian.needs_approval`: no Action draft, and the answer isn't written
        as a message either (until 27 Dec 2026 only the first half was checked, so an email the
        drafting step wrote by itself skipped the human); (b) the
        Guardian already BLOCKed or ESCALATEd -- that draft isn't "awaiting approval", it's
        already been handled, and `answer` is already the Guardian's safe generic message.

        An Action draft the Guardian allowed goes to `"approval_gate"` when there is a
        checkpointer to pause and resume against. **Without one, it fails closed** and goes to
        `"withhold_action"`: `interrupt()`/`Command(resume=...)` need a checkpointer (LangGraph
        raises `RuntimeError` on resume without one), so no approver could ever release the
        draft. Before 29 Oct 2026 this case routed to `END` and returned the draft as a normal
        answer -- human approval silently skipped. Holding it back keeps approval a hard
        requirement in code, not a setting that depends on how the class was constructed.
        """
        result = state["result"]
        if result is None or result.guardian_verdict is None:
            # Can't happen: "guardian" always sets both before this router runs.
            return END
        if result.guardian_verdict.outcome not in ("allow", "redact"):
            return END
        if not needs_approval(result):
            return END
        if self._checkpointer is None:
            return "withhold_action"
        return "approval_gate"

    def _withhold_action(self, state: _State) -> dict[str, object]:
        """Fail-closed branch of the approval requirement: an Action draft the Guardian
        allowed, in an Orchestrator with no checkpointer. The draft text is replaced, never
        shown, and the hold is written to the audit log, so a caller that forgot to configure
        approvals gets an explicit refusal rather than an unapproved draft.
        """
        result = state["result"]
        if result is None:
            # Can't happen: only reached from "guardian", which always sets "result".
            raise RuntimeError("withhold_action invoked with no result to hold")
        held = result.model_copy(
            update={
                "answer": WITHHELD_ACTION_MESSAGE,
                "pending_approval": False,
                "approval_decision": "withheld",
            }
        )
        log_approval(
            question=held.question,
            approver_role=None,  # nobody approved or rejected anything
            approver_id=None,
            requester_role=held.role,
            requester_id=state.get("requested_by"),
            decision="withheld",
            final_answer=held.answer or "",
        )
        return {"result": held}

    def _approval_gate(self, state: _State) -> dict[str, object]:
        """Day 7 step 5: master prompt C5's "Action draft behind interrupt -> Guardian ->
        approver approves/edits/rejects". Only ever reached when `_route_after_guardian` has
        already confirmed there's a checkpointer and an Action draft the Guardian didn't already
        BLOCK/ESCALATE (see that method's docstring) -- so everything below can assume both.

        Calls `interrupt()` with the draft and verdict as the payload, pausing the graph until
        `Orchestrator.resume_approval()` sends back `Command(resume={"decision": ..., "edited_
        answer": ...})`. LangGraph re-runs this node from the top on resume, so everything above
        the `interrupt()` call must stay cheap and side-effect-free -- it is (just reading
        `state["result"]`); nothing here was logged or mutated before the pause.

        **Why an "edit" is re-reviewed, not trusted:** the Guardian already blessed the ORIGINAL
        draft as `safe_answer`. An approver's edited text is new, never-reviewed content -- it
        could just as easily reintroduce a restricted name or PII the original draft never had.
        Re-running `self._guardian.review()` on the edited result keeps the same non-bypassable
        guarantee step 4 established: no text reaches `answer` without a Guardian pass over it,
        approver edits included.
        """
        result = state["result"]
        if result is None:
            # Can't happen: "_approval_gate" only ever runs after "guardian" has set "result".
            raise RuntimeError("approval_gate invoked with no result to review")

        verdict = result.guardian_verdict
        decision_payload = interrupt(
            {
                "question": result.question,
                "draft": result.answer,
                "guardian_outcome": verdict.outcome if verdict else None,
                "reason_codes": verdict.reason_codes if verdict else [],
            }
        )
        # Until 27 Dec 2026 the log stored the requester's role as if it were the approver's.
        payload: dict[str, Any] = decision_payload if isinstance(decision_payload, dict) else {}
        decision = payload.get("decision")

        def log_as(decision: str, final_answer: str | None) -> None:
            log_approval(
                question=result.question,
                approver_role=payload.get("approver_role"),
                approver_id=payload.get("approver_id"),
                requester_role=result.role,
                requester_id=state.get("requested_by"),
                decision=decision,
                final_answer=final_answer or "",
            )

        if decision == "reject":
            updated = result.model_copy(
                update={
                    "answer": "This action draft was rejected by an approver and will not be sent.",
                    "approval_decision": "rejected",
                }
            )
            log_as("rejected", updated.answer)
            return {"result": updated}

        if decision == "edit":
            edited_text = payload.get("edited_answer") or result.answer
            edited_result = result.model_copy(update={"answer": edited_text})
            new_verdict = self._guardian.review(edited_result)
            # Same ADR-006-question-2 join-key logic as `_guardian_node` above: an approver's
            # edit can re-trigger ESCALATE just as easily as it could reintroduce a leak, and
            # that needs the same visible pending-review status, not a second silent path.
            new_review_id = str(uuid.uuid4()) if new_verdict.outcome == "escalate" else None
            log_decision(
                new_verdict,
                question=edited_result.question,
                role=edited_result.role,
                review_id=new_review_id,
            )
            new_pending_review = (
                PendingReview(review_id=new_review_id, reason_codes=new_verdict.reason_codes)
                if new_review_id is not None
                else None
            )
            updated = edited_result.model_copy(
                update={
                    "answer": new_verdict.safe_answer,
                    "guardian_verdict": new_verdict,
                    "approval_decision": "edited",
                    "pending_review": new_pending_review,
                }
            )
            log_as("edited", updated.answer)
            return {"result": updated}

        # Anything else (including the expected "approve") keeps the Guardian's safe_answer
        # as-is -- approving means "send what the Guardian already allowed/redacted", not a
        # fresh draft.
        updated = result.model_copy(update={"approval_decision": "approved"})
        log_as("approved", updated.answer)
        return {"result": updated}


__all__ = [
    "MAX_VERIFICATION_LOOPS",
    "DraftAnswer",
    "Orchestrator",
    "OrchestratorPlan",
    "OrchestratorResult",
    "PlanConstraints",
    "PlannedTask",
    "SpecialistExecutor",
    "VerifierVerdict",
]
