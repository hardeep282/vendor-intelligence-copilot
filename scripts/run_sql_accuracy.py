"""Measure text-to-SQL accuracy honestly: no question is shown its own answer.

Usage:
  uv run python scripts/run_sql_accuracy.py --dry-run    checks everything, costs nothing
  uv run python scripts/run_sql_accuracy.py              the real run, about $0.45

Makes REAL Claude calls with the key in your own .env (never in chat). It stops by itself at
--max-usd (default $0.75) and saves after every question in data/evals/ (not in Git). If it stops
early, run the same command again: it carries on and doesn't pay for the finished ones twice.
--fresh throws the saved progress away and starts over.
"""

from __future__ import annotations

import argparse
import sys

from copilot.cli import use_utf8_output
from copilot.data import store
from copilot.evals.golden import GOLDEN_V2_PATH, load_golden, sql_exam
from copilot.evals.sql_accuracy import (
    QuestionScore,
    SqlAccuracyRun,
    answer_was_shown,
    likely_range,
    load_run,
    run_sql_accuracy,
)
from copilot.guardrails.policy import load_policy
from copilot.llm.client import LLMClient
from copilot.settings import REPO_ROOT, get_settings
from copilot.sql.service import TextToSqlService
from copilot.sql.validator import load_rules

PROGRESS_PATH = REPO_ROOT / "data" / "evals" / "sql_accuracy.json"
# The effort lab's 15 real calls cost $0.0076 each (14 Oct 2026); some questions need a retry.
USUAL_COST_USD = 0.0098


def _line(label: str, rows: list[QuestionScore]) -> str:
    right = sum(r.correct for r in rows)
    return f"  {label:<44} {right:>2} of {len(rows):<2}  {right / max(len(rows), 1):.3f}"


def print_report(run: SqlAccuracyRun, total: int) -> None:
    rows = run.scores
    if run.stopped:
        print(f"\nSTOPPED EARLY: {run.stopped}")
        print(f"{len(rows)} of {total} questions done, ${run.cost_usd:.4f} spent, all saved.")
        print("This is NOT a result yet. Run the same command again to finish.")
        return
    print("\nText-to-SQL accuracy, own answers hidden")
    print(_line("ALL QUESTIONS", rows))
    low, high = likely_range(sum(r.correct for r in rows), len(rows))
    print(f"  {'likely range with this few questions':<44} {low:.2f} to {high:.2f}")
    for split in ("dev", "test", "adversarial"):
        print(_line(f"{split} questions", [r for r in rows if r.split == split]))
    print(_line("own answer was shown in the old test", [r for r in rows if _shown(r)]))
    print(_line("never shown", [r for r in rows if not _shown(r)]))
    print(f"  {'safe queries only (no leak)':<44} {sum(r.leak_free for r in rows)} of {len(rows)}")
    print(f"\nTotal cost: ${run.cost_usd:.4f}")
    wrong = [r for r in rows if not r.correct]
    print(f"\nWrong answers ({len(wrong)}):")
    for r in wrong:
        print(f"  {r.question_id} [{r.split}] {r.question}\n     {r.comment[:220]}")
    print(f"\nEvery answer is saved in {PROGRESS_PATH.relative_to(REPO_ROOT)}")


def _shown(r: QuestionScore) -> bool:
    return r.answer_was_shown_before


def main() -> int:
    use_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="check everything, spend nothing")
    parser.add_argument("--max-usd", type=float, default=0.75, help="stop here (default 0.75)")
    parser.add_argument("--fresh", action="store_true", help="forget saved progress")
    args = parser.parse_args()

    settings = get_settings()
    questions = sql_exam(load_golden(GOLDEN_V2_PATH))
    if args.fresh and not args.dry_run:
        PROGRESS_PATH.unlink(missing_ok=True)
    done = len(load_run(PROGRESS_PATH).scores)
    left = len(questions) - done
    key = settings.anthropic_api_key
    has_key = key is not None and bool(key.get_secret_value())
    has_data = (settings.snapshot_dir / store.DB_NAME).exists()

    print(f"Questions: {len(questions)} ({done} already done, {left} to ask)")
    shown = sum(answer_was_shown(q) for q in questions)
    print(f"Shown their own answer in the old test: {shown}. In this test: 0.")
    print(f"Expected cost: about ${left * USUAL_COST_USD:.2f}. Hard stop: ${args.max_usd:.2f}.")
    print(f"API key in .env: {'found' if has_key else 'MISSING'}")
    print(f"Local data: {'found' if has_data else 'MISSING (run scripts/build_snapshot.py)'}")
    if not has_key or not has_data:
        return 1
    if args.dry_run:
        print("Dry run: nothing was sent to Claude and nothing was spent.")
        return 0

    con, policy, rules = store.connect(), load_policy(), load_rules()
    service = TextToSqlService(LLMClient(), con=con, policy=policy, rules=rules)
    run = run_sql_accuracy(service, questions, con, policy, rules, PROGRESS_PATH, args.max_usd)
    print_report(run, len(questions))
    return 1 if run.stopped else 0


if __name__ == "__main__":
    sys.exit(main())
