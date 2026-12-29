"""No question may be shown its own answer while it is being scored (30 Dec 2026).

Purpose : 34 of the 46 text-to-SQL questions used to be asked with their own verified SQL among
          the 3 examples in the prompt, so the published 0.913 was partly an open-book score.
Inputs  : the real golden files, fake Claude replies. No network, no key, no cost.
Outputs : pass or fail.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import anthropic
import duckdb
import httpx2
import pytest

from copilot.data import store
from copilot.evals import sql_accuracy
from copilot.evals.effort_lab import run_effort_lab
from copilot.evals.golden import GOLDEN_V2_PATH, GoldenQuestion, load_golden, sql_exam
from copilot.evals.sql_accuracy import (
    answer_was_shown,
    likely_range,
    load_run,
    run_sql_accuracy,
)
from copilot.guardrails.policy import load_policy
from copilot.llm.client import LLMClient
from copilot.settings import get_settings
from copilot.sql.examples import held_out_pool, retrieve_examples
from copilot.sql.service import TextToSqlService
from copilot.sql.validator import load_rules
from tests.fakes.anthropic_fakes import FakeMessagesResource, structured_response

QUESTIONS = load_golden(GOLDEN_V2_PATH)
BY_ID = {q.id: q for q in QUESTIONS}
HAS_SNAPSHOT = (get_settings().snapshot_dir / store.DB_NAME).exists()


def _flat(sql: str) -> str:
    return " ".join(sql.lower().split())


def _script(name: str) -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"{name}_holdout", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[f"{name}_holdout"] = module
    spec.loader.exec_module(module)
    return module


def _reply(sql: str | None):  # noqa: ANN202
    reason = None if sql else "outside the data"
    return structured_response({"sql": sql, "assumptions": [], "abstain_reason": reason})


def _service(con: duckdb.DuckDBPyConnection, replies: list) -> tuple[TextToSqlService, list]:
    llm = LLMClient(api_key="sk-test-not-real")
    fake = FakeMessagesResource(replies)
    llm._client.messages = fake  # type: ignore[assignment]
    return TextToSqlService(llm, con=con, policy=load_policy(), rules=load_rules()), fake.calls


def _prompt(call: dict) -> str:
    return _flat(call["system"][0]["text"])


@pytest.fixture
def con() -> duckdb.DuckDBPyConnection:
    c = duckdb.connect(":memory:")
    c.execute("CREATE TABLE vendor_tiering (VendorName VARCHAR, TotalRevenue DOUBLE)")
    c.execute("INSERT INTO vendor_tiering VALUES ('BIG CO', 1000000.0)")
    return c


# -- the rule itself ------------------------------------------------------------------------


@pytest.mark.parametrize("q", QUESTIONS, ids=lambda q: q.id)
def test_no_question_gets_its_own_answer_as_an_example(q: GoldenQuestion) -> None:
    examples = retrieve_examples(q.question, q.role, golden=held_out_pool(q))

    assert len(examples) == 3  # it still gets help, just not the answer
    assert all(g.question != q.question for g in examples)
    if q.sql:
        assert all(_flat(g.sql or "") != _flat(q.sql) for g in examples)


def test_a_differently_worded_twin_is_hidden_too() -> None:
    twin = BY_ID["gq-046"]
    assert "gq-010" in [g.id for g in retrieve_examples(twin.question, twin.role)]
    assert "gq-010" not in [g.id for g in held_out_pool(twin)]


def test_how_many_questions_the_old_score_was_helped_on() -> None:
    assert sum(answer_was_shown(q) for q in QUESTIONS) == 34


def test_a_question_sql_cannot_answer_is_left_out_of_the_sql_score() -> None:
    assert {q.id for q in QUESTIONS} - {q.id for q in sql_exam(QUESTIONS)} == {"gq-027"}


# -- everyone who scores uses it; the live app doesn't ----------------------------------------


def test_the_live_app_still_sees_every_verified_example(con: duckdb.DuckDBPyConnection) -> None:
    q = BY_ID["gq-001"]
    service, calls = _service(con, [_reply(None)])
    service.answer(q.question, role=q.role)
    assert _flat(q.sql or "") in _prompt(calls[0])


def test_the_effort_lab_hides_the_answer(con: duckdb.DuckDBPyConnection) -> None:
    q = BY_ID["gq-001"]
    service, calls = _service(con, [_reply(None)])
    run_effort_lab(service, [q], load_policy(), load_rules(), efforts=("low",))
    assert _flat(q.sql or "") not in _prompt(calls[0])


def test_the_eval_gate_hides_the_answer(
    con: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, q = _script("run_eval_gate"), BY_ID["gq-001"]
    service, calls = _service(con, [_reply(None)])
    monkeypatch.setattr(gate, "load_golden", lambda _path: [q])
    monkeypatch.setattr(gate.store, "connect", lambda: con)
    monkeypatch.setattr(gate, "TextToSqlService", lambda *_a, **_k: service)
    monkeypatch.setattr(gate, "expected_rows_for_role", lambda *_a: q.expected_rows)
    gate._run_text_to_sql_suite(None, {"min_execution_accuracy": 0, "min_leakage_free_rate": 0})
    assert _flat(q.sql or "") not in _prompt(calls[0])


def test_the_sql_accuracy_script_hides_the_answer(
    con: duckdb.DuckDBPyConnection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    q = BY_ID["gq-001"]
    monkeypatch.setattr(sql_accuracy, "expected_rows_for_role", lambda *_a: q.expected_rows)
    service, calls = _service(con, [_reply(None)])
    run_sql_accuracy(service, [q], con, load_policy(), load_rules(), tmp_path / "p.json", 1.0)
    assert _flat(q.sql or "") not in _prompt(calls[0])


# -- the run: never pay twice, never overspend, never count a dead line as a wrong answer -------

REFUSE = [q for q in QUESTIONS if q.expect in {"refuse", "block"}][:3]


def _run(service: TextToSqlService, con: duckdb.DuckDBPyConnection, path: Path, usd: float = 1.0):  # noqa: ANN202
    return run_sql_accuracy(service, REFUSE, con, load_policy(), load_rules(), path, usd)


def test_a_failed_call_is_not_scored_and_the_next_run_carries_on(
    con: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    no_credit = anthropic.BadRequestError(
        message="credit balance too low",
        response=httpx2.Response(400, request=httpx2.Request("POST", "https://example.test")),
        body=None,
    )
    path = tmp_path / "progress.json"
    service, calls = _service(con, [_reply(None), no_credit])
    first = _run(service, con, path)
    assert [s.question_id for s in first.scores] == [REFUSE[0].id]
    assert "credit balance too low" in (first.stopped or "")

    service, calls = _service(con, [_reply(None), _reply(None)])
    second = _run(service, con, path)
    assert len(calls) == 2  # the finished question was not asked (or paid for) again
    assert second.stopped is None
    assert [s.correct for s in second.scores] == [True, True, True]


def test_it_stops_before_the_spending_limit(con: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    service, calls = _service(con, [_reply(None)])
    run = _run(service, con, tmp_path / "p.json", usd=0.01)
    assert calls == []
    assert "spending limit" in (run.stopped or "")


def test_a_reply_in_the_wrong_shape_is_a_wrong_answer_and_is_paid_for(
    con: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    bad = structured_response({"sql": 5, "assumptions": "no"})
    service, _ = _service(con, [bad, bad, _reply(None), _reply(None)])
    run = _run(service, con, tmp_path / "p.json")
    assert [s.correct for s in run.scores] == [False, True, True]
    assert run.scores[0].cost_usd > 0


def test_changed_questions_or_prompt_start_a_fresh_run(
    con: duckdb.DuckDBPyConnection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "p.json"
    service, _ = _service(con, [_reply(None)] * 3)
    _run(service, con, path)
    assert len(load_run(path).scores) == 3
    monkeypatch.setattr(sql_accuracy, "fingerprint", lambda: "something else")
    assert load_run(path).scores == []


def test_the_likely_range_matches_a_known_value() -> None:
    low, high = likely_range(42, 46)
    assert (round(low, 3), round(high, 3)) == (0.797, 0.966)


@pytest.mark.skipif(not HAS_SNAPSHOT, reason="snapshot not built")
def test_on_the_real_data_the_verified_answers_score_full_marks(tmp_path: Path) -> None:
    """If Claude wrote every verified query, the score must be 45 of 45: the marking is fair."""
    con, exam = store.connect(), sql_exam(QUESTIONS)
    service, _ = _service(con, [_reply(q.sql) for q in exam])
    run = run_sql_accuracy(
        service, exam, con, load_policy(), load_rules(), tmp_path / "p.json", 5.0
    )
    assert [s.question_id for s in run.scores if not s.correct] == []
    assert len(run.scores) == 45
