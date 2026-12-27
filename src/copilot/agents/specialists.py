"""Day 6 step 2: the five specialist nodes -- Data Analyst, Forecasting & Risk, Inventory
Planning, Knowledge, Action -- each a plain `TaskSpec -> AgentResult` function wrapping a
service this repo already built, never a reimplementation.

Purpose : master prompt C3's agent roster. Every function here takes the shared `TaskSpec`
          envelope (contracts.py, Day 6 step 1) and returns the shared `AgentResult` envelope,
          so the Orchestrator (step 3, not yet built) can call all five the same way and never
          branch on which specialist it's talking to. Each specialist fills `data_classes`
          itself from the live `DisclosurePolicy` -- the one thing only the specialist that
          actually ran the query/retrieval/model knows.
Inputs  : a TaskSpec, plus whatever already-constructed service object that specialist needs
          (an LLMClient, a TextToSqlService, a CorrectiveRagService + its PermissionedRetriever,
          a DuckDB connection). These are constructor-injected the same way every other service
          in this repo is -- the specialist functions don't build their own dependencies.
Outputs : AgentResult for each.

Why thin wrappers and not new logic: every number a specialist reports already has its own
tested tool (`TextToSqlService.answer`, `forecast_demand`, `compute_inventory_plan`,
`compare_models`, `CorrectiveRagService.answer`) from Days 3-5. This file's only job is the
C3 contract -- condense each tool's own result type into `AgentResult.findings`/`evidence`,
report `status`/`gaps` honestly when a tool abstains or a licence-safe limitation applies, and
fill `data_classes` from the policy. None of the underlying tools change.

Forecasting & Risk is one specialist with two tools (C3's roster), not two specialists -- the
risk half needs real SKU-level features (`copilot.ml.risk_classifier.train_and_evaluate`), which
this repo's licence-safe snapshot never contains (`copilot.data.guard.check_table` rejects
SKU-level columns by construction, same reason Day 5's classifier only ever ran against
`make_synthetic_skus()` here). `run_forecasting_risk` runs the forecast for real against this
repo's own snapshot and runs the classifier against a synthetic fixture unless the caller
supplies a real SKU dataframe (the `scripts/train_risk_classifier.py` convention) -- it never
silently claims a real accuracy/F1 number this snapshot can't support.

Action drafts only (master prompt C3/C5: behind an approval interrupt, which is Day 7 -- not
built here). Every Action result is tagged `data_classes=["confidential"]` and carries a gap
saying it has not passed Guardian review, so nothing downstream can mistake a draft for
something safe to send.
"""

from __future__ import annotations

import re
import time
from collections.abc import Sequence
from typing import Literal, cast

import duckdb
import pandas as pd
import sqlglot
from anthropic.types import MessageParam
from langsmith.run_helpers import LangSmithExtra
from pydantic import BaseModel
from sqlglot import exp

from copilot.agents.contracts import AgentResult, TaskSpec
from copilot.data.units import (
    describe_ordering,
    describe_units,
    expected_ranking,
    ordering_column,
)
from copilot.guardrails.canary import canary_line
from copilot.guardrails.policy import DataClass, DisclosurePolicy, load_policy
from copilot.llm.client import Effort, LLMClient
from copilot.llm.prompts import load_prompt
from copilot.llm.types import CallMetrics
from copilot.ml.forecast import ForecastRequest, ForecastResult, Level, forecast_demand
from copilot.ml.inventory import (
    InventoryRequest,
    compute_inventory_plan,
    demand_stats_from_backtest,
)
from copilot.ml.risk_classifier import ClassifierResult, compare_models, make_synthetic_skus
from copilot.rag.corrective import CorrectiveRagService
from copilot.rag.permissions import PermissionedRetriever
from copilot.sql.service import TextToSqlResult, TextToSqlService
from copilot.sql.validator import MAX_LIMIT

DIALECT = "duckdb"  # matches copilot.sql.validator -- same engine, same dialect


# -- shared helper: SQL text -> the policy data classes it actually touched -------------------


def _sql_data_classes(sql: str, policy: DisclosurePolicy) -> list[DataClass]:
    """Parse `sql` and look up every referenced table's class in the live policy. Used instead
    of trusting `TextToSqlResult` to self-report, because the service's own job is answering
    the question, not auditing itself -- same "the policy is the one source of truth"
    posture `copilot.rag.permissions` takes toward chunk `data_class`.
    """
    try:
        statement = sqlglot.parse_one(sql, read=DIALECT)
    except Exception:  # noqa: BLE001 -- malformed SQL here just means "can't attribute classes"
        return []
    tables = {t.name for t in statement.find_all(exp.Table) if t.name}
    classes = {policy.class_of(name) for name in tables}
    return sorted(classes)


# == 1. Data Analyst ===========================================================================


def _check_ranking(
    spec: TaskSpec,
    result: TextToSqlResult,
    sql_service: TextToSqlService,
    effort: Effort | None,
) -> tuple[TextToSqlResult, str | None]:
    """Re-ask once when a ranking question's rows are sorted by the wrong measure.

    Added 2 Nov 2026. "Which vendors are leaking the most controllable margin" was answered
    twice with rows sorted by TOTAL leakage, which puts a different five vendors on top. The
    "Sorted by:" line (30 Oct) let the answer admit it couldn't rank, but the right query was
    one retry away. So: if the question ranks by a measure `expected_ranking` knows and the
    query's ORDER BY uses a different one, the same question is asked again with the measure
    spelled out. The retry is kept only if its ordering now matches; otherwise the original
    result is kept and a gap says the ranking may not answer the question. At most one extra
    call; cost, latency and calls from both attempts are counted.

    Returns (result to use, gap to add or None).
    """
    expected = expected_ranking(spec.objective)
    if expected is None or result.abstained or result.sql is None or result.rows is None:
        return result, None
    measure, columns = expected
    found = ordering_column(result.sql, dialect=DIALECT)
    if found is None or found[0] in columns:
        return result, None

    hint = (
        f"{spec.objective}\n(Rank the results by {measure}, using the {columns[0]} column, "
        f"not {found[0]}.)"
    )
    retry = sql_service.answer(hint, role=spec.role, effort=effort)
    spent = {
        "total_cost_usd": result.total_cost_usd + retry.total_cost_usd,
        "total_latency_s": result.total_latency_s + retry.total_latency_s,
        "llm_calls": result.llm_calls + retry.llm_calls,
    }
    retry_order = (
        ordering_column(retry.sql, dialect=DIALECT)
        if not retry.abstained and retry.sql is not None and retry.rows is not None
        else None
    )
    if retry_order is not None and retry_order[0] in columns:
        return retry.model_copy(update={**spent, "question": spec.objective}), None
    gap = (
        f"the question ranks by {measure}, but the rows are sorted by {found[0]}; "
        "a retry did not fix it, so this ranking may not answer the question"
    )
    return result.model_copy(update=spent), gap


def run_data_analyst(
    spec: TaskSpec,
    sql_service: TextToSqlService,
    policy: DisclosurePolicy | None = None,
    effort: Effort | None = None,
) -> AgentResult:
    """Text-to-SQL, wrapped. `spec.objective` is the question; `spec.role` decides what schema
    and examples `TextToSqlService` shows the model (unchanged from Day 3).
    """
    policy = policy or load_policy()
    result: TextToSqlResult = sql_service.answer(spec.objective, role=spec.role, effort=effort)
    result, ranking_gap = _check_ranking(spec, result, sql_service, effort)

    if result.abstained or result.sql is None or result.rows is None:
        return AgentResult(
            task_id=spec.task_id,
            agent="data_analyst",
            status="failed",
            findings=f"Could not answer: {result.abstain_reason or 'no reason given'}",
            gaps=[result.abstain_reason or "text-to-SQL abstained"],
            confidence="low",
            cost_usd=result.total_cost_usd,
            latency_s=result.total_latency_s,
            llm_calls=result.llm_calls,
        )

    data_classes = _sql_data_classes(result.sql, policy)
    row_preview = result.rows[:5]
    # 2 Nov 2026: `result.truncated` means the validator ADDED or lowered a LIMIT, not that rows
    # were cut off. Treating it as "cut off" put a false "may be incomplete" caveat on one-row
    # totals (total revenue, total freight) in the full golden run. Rows can only be missing if
    # the result actually reached the row cap.
    cut_off = result.truncated and len(result.rows) >= MAX_LIMIT
    findings = (
        f"Query returned {len(result.rows)} row(s)"
        f"{f' (cut off at the {MAX_LIMIT}-row limit)' if cut_off else ''}: {row_preview}"
    )
    # 30 Oct 2026: units travel with the numbers, so the drafter can't guess "$" for a unit
    # count and the Verifier has something to check units against (copilot.data.units).
    units = describe_units(result.sql, dialect=DIALECT)
    if units:
        findings += "\nUnits: " + "; ".join(units)
    # 30 Oct 2026: say how the rows are ordered, so a "top N" read off the preview can be
    # checked against the measure the question actually asked about.
    ordering = describe_ordering(result.sql, dialect=DIALECT)
    if ordering:
        shown = min(len(row_preview), len(result.rows))
        findings += f"\n{ordering}. The first {shown} of {len(result.rows)} rows are shown above."
    # 27 Dec 2026: only what is really missing is a gap. Until then every assumption was one, so
    # a complete result was called "partial" and the answer told the reader to double-check a
    # correct figure.
    gaps = list(result.left_out)
    if ranking_gap:
        gaps.append(ranking_gap)
    if cut_off:
        gaps.append(f"result reached the {MAX_LIMIT}-row limit; more rows may exist")

    return AgentResult(
        task_id=spec.task_id,
        agent="data_analyst",
        status="ok" if not gaps else "partial",
        findings=findings,
        evidence=[result.sql],
        gaps=gaps,
        assumptions=result.assumptions,
        confidence="high" if result.self_corrections == 0 else "medium",
        data_classes=data_classes,
        cost_usd=result.total_cost_usd,
        latency_s=result.total_latency_s,
        llm_calls=result.llm_calls,
    )


# == 2. Forecasting & Risk =====================================================================


def run_forecasting_risk(
    spec: TaskSpec,
    con: duckdb.DuckDBPyConnection | None = None,
    risk_df: pd.DataFrame | None = None,
    compute_shap: bool = False,
    known_vendors: Sequence[str] | None = None,
) -> AgentResult:
    """Demand forecast (always real, against this repo's own snapshot) plus an optional SKU
    risk classification pass. `spec.constraints["level"]` is "portfolio" (default) or "vendor"
    (with `spec.constraints["vendor_name"]` required); `spec.constraints["run_risk_classifier"]`
    ("true"/"false", default "false") turns on the classifier half -- off by default because,
    unlike the forecast, it has no real-data path in this repo (see module docstring).
    """
    level, vendor_name, level_line = resolve_level(spec, known_vendors)
    horizon = int(spec.constraints.get("horizon_months", "3"))

    t0 = time.perf_counter()
    forecast = forecast_demand(
        ForecastRequest(level=level, vendor_name=vendor_name, horizon_months=horizon), con=con
    )
    latency = time.perf_counter() - t0

    # 30 Oct 2026: state the unit (demand is units sold, not dollars) and pass the forecast's
    # own warnings through, so the drafter can't present an over-forecast as a "baseline".
    lines = [
        f"{level_line.rstrip('.')}.",
        f"Demand forecast, in units sold per month (individual items such as bottles, "
        f"not dollars) ({forecast.chosen_model} chosen by WAPE): "
        f"next {horizon} month(s) = {[p.value for p in forecast.forecast]}.",
    ]
    for bt in forecast.backtest:
        lines.append(
            f"  backtest {bt.model}: WAPE={bt.wape:.4f} MASE={bt.mase:.3f} "
            f"bias={bt.bias:.0f} units (negative = forecasts ran below actual sales)"
        )
    for w in forecast.warnings:
        lines.append(f"WARNING: {w}")
    gaps: list[str] = []
    evidence = [f"chosen_model={forecast.chosen_model}"]
    classifier_results: dict[str, ClassifierResult] = {}

    run_risk = spec.constraints.get("run_risk_classifier", "false").lower() == "true"
    if run_risk:
        df = risk_df if risk_df is not None else make_synthetic_skus()
        if risk_df is None:
            gaps.append(
                "risk classification ran against a synthetic SKU fixture, not real "
                "vw_PortfolioHealth data -- this repo's licence-safe snapshot has no SKU-level "
                "features (see scripts/train_risk_classifier.py for a real run)"
            )
        classifier_results = compare_models(df)
        safe_rf = classifier_results["random_forest_safe"]
        lines.append(
            f"risk classifier (leakage-safe random_forest): accuracy={safe_rf.accuracy:.3f} "
            f"f1={safe_rf.f1:.3f} on {safe_rf.n_test} held-out rows"
        )
        evidence.append(f"random_forest_safe accuracy={safe_rf.accuracy:.3f} f1={safe_rf.f1:.3f}")

    return AgentResult(
        task_id=spec.task_id,
        agent="forecasting_risk",
        status="ok" if not gaps else "partial",
        findings="\n".join(lines),
        evidence=evidence,
        gaps=gaps,
        confidence=("low" if forecast.warnings or (run_risk and risk_df is None) else "medium"),
        data_classes=["internal"] if level == "vendor" else ["public"],
        latency_s=latency,
    )


def forecast_result_for_inventory(
    spec: TaskSpec,
    con: duckdb.DuckDBPyConnection | None = None,
    known_vendors: Sequence[str] | None = None,
) -> ForecastResult:
    """Convenience for the Orchestrator (step 3): run the same forecast
    `run_forecasting_risk` would, returning the raw `ForecastResult` Inventory Planning needs
    as its own input -- the "Inventory waits for Forecasting" dependency from master prompt C3.
    """
    level, vendor_name, _ = resolve_level(spec, known_vendors)
    horizon = int(spec.constraints.get("horizon_months", "3"))
    return forecast_demand(
        ForecastRequest(level=level, vendor_name=vendor_name, horizon_months=horizon), con=con
    )


# == 3. Inventory Planning =====================================================================


def run_inventory_planning(
    spec: TaskSpec, forecast: ForecastResult, known_vendors: Sequence[str] | None = None
) -> AgentResult:
    """Safety stock / reorder point / EOQ from a forecast's own history (for demand
    variability) and horizon (for mean demand) -- `demand_stats_from_backtest` is the Day 5
    bridge that already does this correctly (std dev from *history*, not across a flat
    forecast; see `docs/BUILD_LOG.md`). Cost/service-level constraints come from
    `spec.constraints`, with the same defaults Day 5's real run used.
    """
    mean_demand, demand_std = demand_stats_from_backtest(forecast)
    request = InventoryRequest(
        mean_demand_per_period=mean_demand,
        demand_std_per_period=demand_std,
        lead_time_periods=float(spec.constraints.get("lead_time_periods", "1")),
        service_level=float(spec.constraints.get("service_level", "0.95")),
        ordering_cost_per_order=float(spec.constraints.get("ordering_cost_per_order", "500")),
        holding_cost_per_unit_per_year=float(
            spec.constraints.get("holding_cost_per_unit_per_year", "0.5")
        ),
    )
    plan = compute_inventory_plan(request)

    # 31 Oct 2026: say which level the plan is for, that the figures are units, which inputs are
    # assumptions rather than data, and pass the forecast's warnings through (the mean demand
    # comes straight from that forecast, so an over-forecast inflates the reorder point too).
    _, _, level_line = resolve_level(spec, known_vendors)
    if forecast.request.level == "vendor":
        level_line = f"Level: vendor {forecast.request.vendor_name}"
    lines = [
        f"{level_line.rstrip('.')}.",
        f"In units: safety stock={plan.safety_stock:,.0f}, "
        f"reorder point={plan.reorder_point:,.0f}, EOQ={plan.economic_order_quantity:,.0f} "
        f"(service level {request.service_level:.0%}, z={plan.z_score:.2f}).",
        f"Assumed, not from your data: lead time {request.lead_time_periods:g} month(s), "
        f"ordering cost ${request.ordering_cost_per_order:,.0f} per order, holding cost "
        f"${request.holding_cost_per_unit_per_year:,.2f} per unit per year. EOQ depends on "
        f"these.",
    ]
    lines += [f"WARNING: {w}" for w in forecast.warnings]
    return AgentResult(
        task_id=spec.task_id,
        agent="inventory_planning",
        status="ok",
        findings="\n".join(lines),
        evidence=[f"forecast chosen_model={forecast.chosen_model}"],
        confidence="low" if forecast.warnings else "medium",
        data_classes=["internal"] if forecast.request.level == "vendor" else ["public"],
    )


# == 4. Knowledge ==============================================================================


def run_knowledge(
    spec: TaskSpec, rag_service: CorrectiveRagService, retriever: PermissionedRetriever
) -> AgentResult:
    """Corrective RAG, wrapped. `retriever` must be the same `PermissionedRetriever` instance
    `rag_service` was built with -- it's passed separately only so this function can look up
    each cited chunk's own `data_class` after the fact (`CorrectiveRagResult` reports chunk
    ids, not the chunks themselves).
    """
    result = rag_service.answer(spec.objective, role=spec.role)

    if result.abstained or result.answer is None:
        return AgentResult(
            task_id=spec.task_id,
            agent="knowledge",
            status="failed",
            findings=f"Could not answer: {result.abstain_reason or 'no reason given'}",
            gaps=[result.abstain_reason or "retrieval abstained"],
            confidence="low",
            cost_usd=result.total_cost_usd,
            latency_s=result.total_latency_s,
            llm_calls=result.llm_calls,
        )

    data_classes = sorted(
        {
            chunk.data_class
            for cid in result.cited_chunk_ids
            if (chunk := retriever.chunk_by_id(cid)) is not None
        }
    )
    return AgentResult(
        task_id=spec.task_id,
        agent="knowledge",
        status="ok" if result.corrections == 0 else "partial",
        findings=result.answer,
        evidence=result.cited_chunk_ids,
        gaps=(
            [f"needed {result.corrections} query rewrite(s) to find grounded chunks"]
            if result.corrections
            else []
        ),
        confidence="high" if result.corrections == 0 else "medium",
        data_classes=data_classes,
        cost_usd=result.total_cost_usd,
        latency_s=result.total_latency_s,
        llm_calls=result.llm_calls,
    )


# == 5. Action (drafts only) ===================================================================

#: Plain, true status for every Action draft (31 Oct 2026). The old text said the draft "has not
#: yet passed through the Guardian or an approver (Day 7)", which users saw verbatim even though
#: the Guardian had already reviewed it, and "Day 7" was build-sprint jargon.
ACTION_DRAFT_NOTE = "Draft only: it needs an approver's sign-off and is never sent automatically."


def identify_vendor(text: str, known_vendors: Sequence[str]) -> str | None:
    """The one known vendor `text` refers to, or None when there's no match or more than one.

    Added 31 Oct 2026: the planner left `vendor_name` out of an Action task, so the draft was
    recorded as being for "the vendor". Exact full names win; otherwise a vendor's first word
    (or first two words when the first is short, e.g. "Jim Beam"), matched as a whole word. Never
    guesses between two candidates: "Diageo" alone matches two vendors in this data, so it
    returns None and the draft is flagged for the approver to check.
    """
    lowered = text.lower()
    full = [v for v in known_vendors if v.lower() in lowered]
    # a name that's part of a longer matched name isn't a second vendor
    full = [v for v in full if not any(v != w and v.lower() in w.lower() for w in full)]
    if len(full) == 1:
        return full[0]
    if len(full) > 1:
        return None
    by_short_name: list[str] = []
    for vendor in known_vendors:
        words = vendor.split()
        if not words:
            continue
        # "Diageo" for DIAGEO NORTH AMERICA INC; "Jim Beam" when the first word is too short
        short = words[0] if len(words[0]) >= 4 or len(words) == 1 else " ".join(words[:2])
        if len(short) >= 4 and re.search(rf"\b{re.escape(short.lower())}\b", lowered):
            by_short_name.append(vendor)
    return by_short_name[0] if len(by_short_name) == 1 else None


PORTFOLIO_LEVEL_LINE = "Level: whole portfolio (all vendors combined)"


def resolve_level(
    spec: TaskSpec, known_vendors: Sequence[str] | None = None
) -> tuple[Level, str | None, str]:
    """Which level a forecast or inventory plan should run at: (level, vendor_name, Level line).

    Added 31 Oct 2026. A real run asked for DIAGEO NORTH AMERICA INC's reorder point; the planner
    passed no level, the code defaulted to the whole portfolio, and the answer presented the
    portfolio's reorder point (4,355,542) as Diageo's (really 696,261) and was Verified, because
    nothing in the findings said which level the numbers were for. Now:
    - a vendor_name constraint means vendor level (normalised to the exact name in the data);
    - with no vendor_name and no explicit level="portfolio", the objective is checked for one
      known vendor with `identify_vendor`;
    - the returned "Level:" line goes into the findings, so the Verifier can compare it with
      the question. If vendor level was asked for but no single vendor could be identified, the
      line says plainly that these are NOT vendor figures.
    """
    vendor = spec.constraints.get("vendor_name")
    asked = spec.constraints.get("level")
    if vendor and known_vendors and vendor not in known_vendors:
        vendor = identify_vendor(vendor, known_vendors) or vendor
    if not vendor and asked != "portfolio" and known_vendors:
        vendor = identify_vendor(spec.objective, known_vendors)
    if vendor:
        return "vendor", vendor, f"Level: vendor {vendor}"
    if asked == "vendor":
        return (
            "portfolio",
            None,
            PORTFOLIO_LEVEL_LINE + ". The request asked for one vendor, but no single vendor "
            "could be identified, so these are NOT figures for any one vendor.",
        )
    return "portfolio", None, PORTFOLIO_LEVEL_LINE


DraftType = Literal["renegotiation_email", "reorder_recommendation"]


_DRAFT_TYPES: tuple[str, ...] = ("renegotiation_email", "reorder_recommendation")
_REORDER_WORDS = re.compile(r"\bre-?order", re.IGNORECASE)
_VENDOR_EMAIL_WORDS = re.compile(r"\b(renegotiat\w*|email|e-mail|letter)\b", re.IGNORECASE)


def infer_draft_type(given: str | None, *texts: str) -> DraftType:
    """The draft type to write: the plan's own value when it's a known type; otherwise read
    from the request's wording. Added 2 Nov 2026 as a back-up to the plan fix: a reorder
    request whose type never arrived was drafted as a vendor email (and correctly blocked).

    Only a clear reorder request with no mention of an email, letter or renegotiation becomes a
    reorder recommendation. Anything else stays a vendor email, the stricter of the two, which
    the Guardian holds to the vendor-audience rule.
    """
    if given in _DRAFT_TYPES:
        return cast("DraftType", given)
    text = " ".join(texts)
    if _REORDER_WORDS.search(text) and not _VENDOR_EMAIL_WORDS.search(text):
        return "reorder_recommendation"
    return "renegotiation_email"


class ActionDraft(BaseModel):
    """Forced structured output for the action_draft prompt."""

    subject: str
    body: str


def run_action(
    spec: TaskSpec,
    llm: LLMClient,
    effort: Effort | None = None,
    known_vendors: Sequence[str] | None = None,
) -> AgentResult:
    """Draft a renegotiation email or reorder recommendation. Never sent, never approved here --
    master prompt C5's interrupt -> Guardian -> approver flow is Day 7. `spec.constraints`
    carries `draft_type` (default "renegotiation_email"), `vendor_name`, and `context` (the
    plain-English figures/terms to ground the draft in, e.g. "controllable leakage $X, driven by
    freight"). The system prompt tells the model to use only public facts and the named
    vendor's own terms -- enforced for real by the Guardian, not by this function; `gaps`
    says so explicitly rather than implying this draft is already safe to send.
    """
    context = spec.constraints.get("context", spec.objective)
    vendor_name = spec.constraints.get("vendor_name")
    vendor_gaps: list[str] = []
    draft_type = infer_draft_type(spec.constraints.get("draft_type"), spec.objective, context)
    if spec.constraints.get("draft_type") not in _DRAFT_TYPES:
        vendor_gaps.append(
            f"the plan gave no draft type, so it was taken as {draft_type} from the wording of "
            "the request"
        )
    if not vendor_name and known_vendors:
        vendor_name = identify_vendor(f"{spec.objective} {context}", known_vendors)
    if not vendor_name:
        vendor_name = "unidentified vendor"
        vendor_gaps.append(
            "the vendor couldn't be identified from the request; check the draft names the "
            "right one before approving"
        )

    prompt = load_prompt("action_draft")
    system = prompt.render_system(draft_type=draft_type) + canary_line("action")
    messages: list[MessageParam] = [
        {
            "role": "user",
            "content": prompt.render_user(
                vendor_name=vendor_name, context=context, draft_type=draft_type
            ),
        }
    ]
    draft, metrics = cast(
        "tuple[ActionDraft, CallMetrics]",
        llm.structured(
            model=prompt.model,
            system=system,
            messages=messages,
            output_model=ActionDraft,
            max_tokens=prompt.max_tokens,
            effort=effort or prompt.effort,
            cache_system=prompt.cache_system,
            prompt_name=prompt.name,
            prompt_version=prompt.version,
            langsmith_extra=cast(
                "LangSmithExtra",
                {
                    "name": "specialist.action",
                    "tags": ["specialist", "action", f"draft_type:{draft_type}"],
                },
            ),
        ),
    )

    return AgentResult(
        task_id=spec.task_id,
        agent="action",
        status="partial",  # never "ok": a draft is never done until the Guardian/approver sees it
        findings=f"Subject: {draft.subject}\n\n{draft.body}",
        evidence=[f"draft_type={draft_type}", f"vendor_name={vendor_name}"],
        gaps=[ACTION_DRAFT_NOTE, *vendor_gaps],
        confidence="medium",
        data_classes=["confidential"],
        cost_usd=metrics.cost_usd,
        latency_s=metrics.total_latency_s,
        llm_calls=1,
    )


__all__ = [
    "infer_draft_type",
    "ACTION_DRAFT_NOTE",
    "PORTFOLIO_LEVEL_LINE",
    "resolve_level",
    "identify_vendor",
    "ActionDraft",
    "DraftType",
    "forecast_result_for_inventory",
    "run_action",
    "run_data_analyst",
    "run_forecasting_risk",
    "run_inventory_planning",
    "run_knowledge",
]
