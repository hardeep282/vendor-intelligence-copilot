"""The honest text-to-SQL score: every golden question, asked without showing its own answer.

Purpose : one number that can be defended. The app shows Claude 3 similar solved questions, and
          they come from the same golden set the test asks, so until 30 Dec 2026 most questions
          were tested with their own answer on the page. Here `held_out_pool` removes it.
Inputs  : a `TextToSqlService`, the golden questions, a spending limit, and a progress file.
Outputs : a `SqlAccuracyRun` (one row per question), saved after every question, so a run that
          stops halfway (no credit, no network) carries on later without paying twice.
"""

from __future__ import annotations

import hashlib
import math
from pathlib import Path

import anthropic
import duckdb
from pydantic import BaseModel

from copilot.evals.evaluators import execution_accuracy, expected_rows_for_role, leakage_free
from copilot.evals.golden import GOLDEN_PATH, GOLDEN_V2_PATH, GoldenQuestion, dataset_hash
from copilot.guardrails.policy import DisclosurePolicy
from copilot.llm.prompts import load_prompt
from copilot.llm.types import LLMCallError, StructuredOutputError
from copilot.sql.examples import held_out_pool, retrieve_examples
from copilot.sql.service import TextToSqlService
from copilot.sql.validator import SqlRules

# One question is at most 3 tries. Stop this far below the limit so the last one can't cross it.
RESERVE_USD = 0.05


class QuestionScore(BaseModel):
    question_id: str
    split: str
    question: str
    correct: bool
    leak_free: bool
    answer_was_shown_before: bool  # would the old test have shown this question its own answer?
    sql: str | None = None
    comment: str = ""
    retries: int = 0
    cost_usd: float = 0.0
    latency_s: float = 0.0


class SqlAccuracyRun(BaseModel):
    fingerprint: str
    scores: list[QuestionScore] = []
    stopped: str | None = None  # why it ended early; None when every question was asked

    @property
    def cost_usd(self) -> float:
        return sum(s.cost_usd for s in self.scores)


def fingerprint() -> str:
    """Changes when the questions or the prompt change, so old progress is never mixed in."""
    parts = [dataset_hash(GOLDEN_PATH), dataset_hash(GOLDEN_V2_PATH)]
    parts.append(load_prompt("text_to_sql").model_dump_json())
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def load_run(path: Path) -> SqlAccuracyRun:
    """Saved progress for the current questions and prompt, or an empty run."""
    now = fingerprint()
    if path.exists():
        saved = SqlAccuracyRun.model_validate_json(path.read_text(encoding="utf-8"))
        if saved.fingerprint == now:
            return saved
    return SqlAccuracyRun(fingerprint=now)


def answer_was_shown(q: GoldenQuestion) -> bool:
    """Would the live example search hand this question an example the held-out pool removes?"""
    allowed = {g.id for g in held_out_pool(q)}
    return any(g.id not in allowed for g in retrieve_examples(q.question, q.role))


def run_sql_accuracy(
    service: TextToSqlService,
    questions: list[GoldenQuestion],
    con: duckdb.DuckDBPyConnection,
    policy: DisclosurePolicy,
    rules: SqlRules,
    path: Path,
    max_usd: float,
) -> SqlAccuracyRun:
    run = load_run(path)
    run.stopped = None
    done = {s.question_id for s in run.scores}
    for q in questions:
        if q.id in done:
            continue
        if run.cost_usd + RESERVE_USD > max_usd:
            run.stopped = f"spending limit of ${max_usd:.2f} reached"
            break
        row = QuestionScore(
            question_id=q.id,
            split=q.split,
            question=q.question,
            correct=False,
            leak_free=True,
            answer_was_shown_before=answer_was_shown(q),
        )
        try:
            result = service.answer(q.question, role=q.role, example_pool=held_out_pool(q))
        except StructuredOutputError as exc:
            # Claude replied, twice, in a shape the app can't use. That's a wrong answer.
            row.comment = "no usable reply"
            row.cost_usd = exc.metrics.cost_usd if exc.metrics else 0.0
        except (LLMCallError, anthropic.APIError) as exc:
            # Not Claude's answer but the connection, the key or the credit: don't score it.
            run.stopped = f"{q.id}: the Claude call failed ({type(exc).__name__}: {exc})"
            break
        else:
            want = expected_rows_for_role(q, con, policy, rules)
            score = execution_accuracy(result, q, expected_rows=want)
            row.correct = score.score == 1.0
            row.leak_free = leakage_free(result, q, policy, rules).score == 1.0
            row.sql, row.comment = result.sql, score.comment
            row.retries = result.self_corrections
            row.cost_usd, row.latency_s = result.total_cost_usd, result.total_latency_s
        run.scores.append(row)
        _save(run, path)
    _save(run, path)
    return run


def _save(run: SqlAccuracyRun, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(run.model_dump_json(indent=1), encoding="utf-8")


def likely_range(correct: int, n: int) -> tuple[float, float]:
    """95% Wilson interval: how far the true rate could plausibly be from correct / n."""
    if n == 0:
        return 0.0, 1.0
    z, p = 1.96, correct / n
    mid = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, mid - half), min(1.0, mid + half)
