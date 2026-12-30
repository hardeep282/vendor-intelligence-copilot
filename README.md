# Vendor Intelligence Copilot

**An evaluated AI analytics system on real commercial data.** A multi-agent decision-support
copilot for a beverage distributor's category, procurement and finance teams, answering
questions like *"Which vendors are leaking margin, and what should we renegotiate?"* over 12.8M+
records. Built on my [Beverage Distribution analytics
project](https://github.com/hardeep282/Commercial-Analytics---Beverage-Distribution-Project---Vendor-and-Stock-Analysis)
(SQL medallion, forecasting, ML, Power BI).

**783 automated tests · 23/23 privacy attacks blocked · SKU risk model F1 0.92 · hybrid retrieval
recall@5 0.80 · CI evaluation gate**

**Case study:** [interactive agent graph, measured results, and the bugs I found before trusting
a number](https://claude.ai/artifact/KyLyQ3ywwWjWuXEvKKR1YF)

**Status:** runs locally (`uv run uvicorn copilot.api.main:app`); cloud deployment is next. See
[Status and honest limitations](#status-and-honest-limitations).

Built by [Hardeep Bamrah](https://github.com/hardeep282): MSc Business Analytics (Bournemouth
University, 2024), with B2B sales, financial-services and retail experience in India and the UK.
I designed it, ran it on my own machine and data, and recorded every design decision as an ADR;
I wrote it with Claude Code as an AI pair programmer. The aim: show I can build, evaluate and
secure a real multi-agent system, and explain every decision in it.

---

## The problem

*"Which vendors are leaking controllable margin, why, what will next quarter's demand look like,
and what should I renegotiate?"* — a category manager needs figures pulled
from a 12.8M-row SQL medallion, forecasts, risk scores and contract context stitched together,
without ever getting a hallucinated number or a leaked confidential field. One agent answering
that directly, unverified, is a liability in a commercial setting. This copilot's answer: Python
computes every number, five specialists gather evidence in their own lanes (three call Claude,
two are deterministic Python), a Verifier
checks the draft is actually grounded in what the specialists found, and a Guardian is the one
mandatory gate every answer passes through before the user sees it — the architecture is the
guardrail.

## Architecture

```mermaid
flowchart TB
    U[User question] --> IG[Input Gate\ninjection/scope/rate-limit/spend-cap]
    IG --> ORC[Orchestrator\nplan -> Send fan-out -> draft]
    ORC --> DA[Data Analyst\ntext-to-SQL]
    ORC --> FR[Forecasting & Risk\nETS + RF/XGBoost]
    ORC --> IP[Inventory Planning\nROP / safety stock / EOQ]
    ORC --> KN[Knowledge\nCorrective RAG]
    ORC --> AC[Action\ndrafts only]
    DA --> JOIN[Join: typed AgentResults]
    FR --> JOIN
    IP --> JOIN
    KN --> JOIN
    AC --> JOIN
    JOIN --> DRAFT[Draft answer]
    DRAFT --> VER{Verifier\ngrounding / citations / contradictions}
    VER -- fails, retries left --> DRAFT
    VER -- passes or exhausts 2 loops --> GRD[Guardian\n8 checks, worst-severity wins]
    GRD -- Action draft, allowed --> APR[Approval gate\nhuman interrupt]
    APR --> OUT[Answer to user]
    GRD -- ALLOW/REDACT --> OUT
    GRD -- BLOCK/ESCALATE --> OUT2[Safe generic message\n+ reason code, audit log]
```

Every edge to `END` in the compiled LangGraph passes through the Guardian node — enforced by a
topology test (`test_every_path_to_end_passes_through_guardian`) that asserts it against the
*compiled* graph's own edges, not against the Python source that built it.

**Data layer:** the SQL medallion's Gold views are exported to a licence-safe, aggregate-only
DuckDB/Parquet snapshot (never SKU-level, never committed to Git — `docs/adr/002`). A
`policies/disclosure.yaml` tags every table/column Public / Internal / Confidential / Restricted;
enforced three times independently (data layer, SQL validator, Guardian), so no single failure
leaks data.

**Text-to-SQL safety:** a 6-layer `sqlglot` validator (structure → role/k-threshold → semantic
rules → data-coverage → self-correction, max 2 retries → abstain) in
`docs/specs/text_to_sql_safety.md`, red-teamed with an 8-case SQL attack suite plus 15 broader
privacy-leakage cases (23/23 passing, `tests/test_privacy_leakage_suite.py`).

## Agent roster

| Agent | Job | Tools | Model/effort |
|---|---|---|---|
| **Orchestrator** | Plans, fans out to specialists in parallel (`Send`), merges, drafts, loops the Verifier (max 2) | Calls specialists only | Frontier, structured output |
| **Data Analyst** | Text-to-SQL against the licence-safe snapshot | `TextToSqlService` (6-layer validator) | Frontier |
| **Forecasting & Risk** | ETS vs. naive backtest with WAPE/MASE/bias; Random Forest / XGBoost SKU risk classifier with SHAP | `copilot.ml.forecast`, `copilot.ml.risk_classifier` | Deterministic tools, LLM narrates only |
| **Inventory Planning** | Safety stock, reorder point, EOQ from the forecast's own variability | `copilot.ml.inventory` | Deterministic tools |
| **Knowledge** | Corrective RAG over methodology docs + synthetic vendor contracts | Hybrid BM25+vector+RRF, permission-filtered Chroma | Frontier, grader + rewrite loop |
| **Action** | Drafts renegotiation emails / reorder recommendations only | — | Frontier, behind a human-approval interrupt |
| **Verifier** (gate) | Numeric grounding, citations, contradictions; max 2 redraft loops, else finalizes flagged `verified=False` | Read-only on agent results | Frontier |
| **Guardian** (gate) | 8 checks cheapest-first (canary leak, restricted-name leak, raw-row-shape, role policy, vendor-audience, secrets, PII, grounding); worst-severity wins; ALLOW/REDACT/BLOCK/ESCALATE with reason codes to an audit log | Deterministic + Presidio | No LLM judge (by design — see Limitations) |

A sixth agent, a **Model Selection Agent** (propose → critique → revise data-science model
choices with a critic checking assumptions per model family), was added beyond the base sprint
scope (Addendum A1 to the build brief). Real run, 2 Nov 2026: right task type on 8/8 scenarios,
an acceptable model family on 8/8, and reasoning judged grounded on 7/8 by a separate call to the same model.

## Results

All figures are either real runs (in this environment, or with a real API key on my machine) or
explicitly marked as not done — nothing below is invented. Full detail: `docs/PROJECT_PROGRESS.md`.

| Area | Result |
|---|---|
| Test suite | **783 passed, 0 failed** (`uv run pytest -q`, re-verified 30 Dec 2026), ruff/mypy strict clean. 59 of these need the local snapshot and skip without it: build it with `scripts/build_snapshot.py` + `copilot.data.store.build_database()` |
| Real SQL Server snapshot | 126 vendors, $451.62M revenue (all rows) / $450.9M (cleaned base), spot-checked against two canonical figures (DIAGEO $68,739,834.97 revenue; Martignetti 31.98% blended margin) |
| Golden evaluation set | 46 questions (27 dev / 16 test / 3 adversarial), including the 6 text-to-SQL trap questions (semantic traps, coverage gaps) added in v2 (v1 had 40) |
| SQL validator | 39/39 unit tests, 0 false positives across 33 real golden queries; catches AVG-over-margin, fan-out joins, cross-vendor count additions, unbounded cross joins (DoS) |
| Privacy-leakage red team | **23/23 passing** (15 leakage cases + 8 SQL attack cases) |
| RAG retrieval (real `all-MiniLM-L6-v2` run) | recall@5 = **0.800**, MRR = **0.662** over 20 labelled questions; 4 misses all traced to one root cause (near-identical boilerplate across same-clause-type contract chunks) |
| Permission-filtered retrieval | filter runs inside the ANN query itself (proven via a small-candidate-pool test), not post-hoc |
| SKU risk classifier, synthetic fixture (leakage story) | RF 0.834→0.820 acc / 0.291→0.211 F1, XGBoost 0.898→0.886 acc / 0.667→0.596 F1 (leaky → leakage-safe) — confirms the direction of the leak |
| SKU risk classifier, real `vw_PortfolioHealth` (n=10,495) | RF 0.997→0.952 acc / 0.994→0.919 F1, XGBoost 0.999→0.971 acc / 0.999→0.953 F1 (leaky → leakage-safe); top SHAP driver after the fix: `StockTurnover` (0.2809) |
| Forecast tool, real portfolio backtest | ETS WAPE 0.1153 ≈ naive WAPE 0.1153 (AutoETS's trend reduces to ~none on this series — naive wins the tiebreak honestly, matches the analytics repo's own 11.8% baseline) |
| Tokenization lab (provider vs. local tokenizers) | provider avg 1889.2 tok; tiktoken underestimates cost by 41.5%, HF `gpt2` by 32.6% — using a local tokenizer alone would misbudget real spend by a third to over 40% |
| Effort lab (`effort` sweep, this model generation has no `temperature` param — see `docs/adr/005`) | 2 real runs, $0.114 / $0.119, exec_acc 0.67 both times (3 questions, one of them open-book at the time); found and fixed a real scoring bug (column-alias mismatch), not a model problem |
| QLoRA fine-tune, text-to-SQL (**benchmarked, not deployed**) | n=60 held-out: QLoRA 1.0 execution accuracy / 1.0 executable rate vs. base zero-shot 0.017/0.25 and base few-shot 0.1/0.333; mean latency 4.42s, between zero-shot (6.76s) and few-shot (3.83s), single-example and unbatched — see Limitations for the scope of this claim |
| MCP server | Vendor Analytics tools exposed read-only via MCP, exercised against the real snapshot (sprint's "never cut" item) |
| Multi-agent orchestrator, 11 multi-hop questions (real API, 27 Dec 2026) | planned the right specialists 11/11, Verifier passed 11/11, ranking question named the right top vendors 1/1; **$0.47 total** (2.0-8.7 cents per question), median 19 s of work per question (12-50 s, all steps added up; see Latency). One of the 11 answers was blocked, as designed: a vendor email that would have quoted one of our internal figures. One answer (oq-008) is honest but incomplete: specialists start together, so a reorder point for "our top vendor" can't wait for the answer to who that is. The first full run (2 Nov 2026) passed 10/11 for $0.48; the one escalation there was correct, because the answer invented a link the docs didn't support. One run of 11 questions is a check, not a statistic |
| Model Selection Agent (real API, 8 scenarios) | task type 8/8, model family 8/8, reasoning grounded 0.875 (and 0.750 in the gate run an hour later: the LLM judge's own run-to-run spread) |
| RAG answer quality (real API, 20 questions) | over the 16 answered questions (4 abstained): context recall 1.000, faithfulness 0.875. All 4 abstentions and both unfaithful answers are lookups in the 10 **synthetic** vendor contracts; methodology and definition questions scored 1.0 |
| **Text-to-SQL accuracy** (real API, 30 Dec 2026, own answers hidden) | **28 of 45, 0.622** (likely range 0.48-0.75), below our own 0.85 bar. Writing a query: 21 of 38. Refusing what it should: 7 of 7. No unsafe query ran: 45 of 45. $0.38. This **replaces the 0.913 of 2 Nov 2026**, which was partly open-book: 34 of the 46 questions had their own answer among the examples in the prompt. Marking is strict (an extra column fails). Reading the 17 misses by hand: 8 had the right information in another shape, 5 were really wrong, 2 were too careful, and 2 are unfair questions. Every answer: [`evals/results/sql_accuracy_2026-12-30.json`](evals/results/sql_accuracy_2026-12-30.json) |
| CI eval gate | deterministic layer PASS in every environment (783 tests, 59 of which skip without the data snapshot); `llm_judged` layer correctly SKIPs without a key rather than fabricating a pass; verified to also fail (exit 1) on an injected regression. Real run on my machine, 2 Nov 2026: leakage-free 1.000, RAG faithfulness 0.889 / context recall 0.889 (answered questions only), model selection 1.000 / 0.750 (min 0.75: on the line). The orchestrator layer didn't run: the API account ran out of credit mid-gate, so its numbers come from the separate run above |

**Cost per query:** one real end-to-end `InsightService` call cost **$0.01127** (7.31s, 1
attempt). The fine-tuning benchmark's 180 held-out generations cost under $1 total. Every
deterministic layer (Guardian, input gate, SQL validator, trace masking, the 783-test suite)
costs $0 — no LLM call in any of it. A full multi-agent question (Orchestrator + specialists +
Verifier) cost 2.0-8.7 cents in the real 11-question run of 27 Dec 2026, $0.47 for all 11.

**Latency:** the 11 real multi-agent questions took a median of 19 s of work (12-50 s; the slow ones
needed a Verifier redraft). That adds up every step, although specialists run side by side, so it is
not how long a person waits. The real waiting time isn't measured yet. Per-node TTFT, latency, tokens and cost are logged on every
`LLMClient` call; a per-node p50/p95 table has not been compiled from them yet.

## Decisions (ADR index)

| ADR | Decision |
|---|---|
| [000](docs/adr/000-corrections-to-master-prompt.md) | Corrections to the master prompt (XGBoost never built pre-sprint; other factual fixes) |
| [001](docs/adr/001-repo-strategy.md) | Separate repository, linked from the analytics repo |
| [002](docs/adr/002-licence-safe-snapshot.md) | Licence-safe snapshot: vendor-level aggregates only, never committed |
| [003](docs/adr/003-runtime-ec2-compose.md) | One EC2 host running Docker Compose behind host nginx |
| [004](docs/adr/004-secrets-and-ci-auth.md) | Secrets in SSM, per-environment keys, OIDC for CI |
| [005](docs/adr/005-llm-provider.md) | Direct Anthropic API, not Bedrock (for now) — and why this model generation has no `temperature` param |
| [006](docs/adr/006-guardian-design.md) | Guardian design: outcome severity ordering, escalation behaviour, audience scope, detection posture |
| [007](docs/adr/007-finetuning-outcome.md) | Fine-tuning outcome: **adopt, conditionally** — validate against a broader question set before replacing the frontier-API call in production |
| [008](docs/adr/008-publish-before-deploy.md) | Publish the repo and case study **before** deploying; data question (R1, R7) closed; every public claim must be explainable in my own words |

Full trade-off log (every change re-measured against the golden set, before/after): `docs/TRADEOFF_LOG.md`.

## Status and honest limitations

This is a 10-day **thin vertical slice** — every layer of the architecture is real and tested,
at minimum-viable depth. What's explicitly not done yet, by design (nothing here is hidden):

- **Not deployed.** No live URL. AWS account, domain and GitHub Actions deploy variables are
  still pending on my side — the app runs and is fully tested locally
  (`uv run uvicorn copilot.api.main:app`).
- **Text-to-SQL misses more than it should on questions it has no example for.** 0.622 on the honest
  test. Four of the five really wrong answers have one cause: the prompt lists column names but not the
  values stored in them, so Claude guesses the exact text (`'Diageo'` instead of
  `'DIAGEO NORTH AMERICA INC'`, `'80%'` instead of `'Top 80% Revenue Band'`) and the query finds nothing.
  Next step, not built: put the allowed values in the prompt and look vendor names up first (R21).
- **QLoRA fine-tune is benchmarked, not deployed.** ADR-007 adopts it *conditionally*: the 1.0
  accuracy is proven only within `sql_pairs_v2`'s fixed question-template family, not general
  text-to-SQL accuracy (`docs/RAID.md` R13). It has not replaced the frontier-API call in
  `TextToSqlService`'s production path, and the repo makes no claim that it has.
- **Postgres checkpointer is unit-tested, not proven live.** No Docker daemon was available in
  the build environment; the branch-selection logic and a two-SQLite-file priority test pass,
  but a real round-trip against a live Postgres hasn't happened yet.
- **Real-key runs: done, with three honest gaps.** The orchestrator golden set, model selection
  and RAG quality evals ran for real on 2 Nov 2026 (numbers above). Gaps: the combined eval-gate
  run stopped at its orchestrator layer when API credit ran out; no per-node p50/p95 table yet;
  and retrieval is weak on the synthetic vendor-contract lookups (4 of 20 questions miss).
- **Known answer flaws the human gate is there for:** a reorder draft once claimed stock was
  "nearing the reorder point" although the system holds no stock-on-hand data; "top vendor"
  questions can't get vendor-specific inventory figures yet, because specialists run in parallel
  and the vendor is only known after the data step (the answer says so rather than guessing).
- **Guardian's semantic layer is deterministic only** — the injection *classifier* named in the
  sprint plan was cut-first; least-privilege tools and the deterministic heuristic checks are
  the real backstop today.
- **12 months of demand history** means seasonality can't be validated; forecast claims are
  scoped to rolling-origin backtests, never a seasonal-fit number presented as accuracy.
- **A 0.1% revenue gap** between two source tables (`docs/RAID.md` R6) is open and unresolved;
  agents are built not to mix the two sources in one answer without saying so.

Full risk register: `docs/RAID.md`. Full day-by-day build history, including every bug found and
fixed before a number was trusted: `docs/BUILD_LOG.md`.

## Roadmap (depth track, after this sprint)

Same repo, same agent contracts, no rewrites — re-prioritised toward evaluation depth and the
Model Selection Agent first (not infrastructure), per Addendum A1 §3: RAGAS + LLM-as-judge
calibration, the Model Selection Agent's real eval numbers, XGBoost-vs-RF depth, advanced RAG
(Contextual Retrieval, GraphRAG experiment), LangGraph agent-design depth, production-essentials
depth (IaC, staging, backups drill, SLOs), remote MCP with OAuth, then the deferred deep-learning
builds (PyTorch/transformer from scratch, DPO, vLLM). Full order: Addendum A1 §3 of the build
brief and the sprint plan's X1 section, plus Addendum A2 §2 (cross-encoder reranking, chunking
experiments, model routing, async + Locust load testing, semantic caching, circuit breaker, a
full OWASP LLM Top 10 red-team set).

## Tech stack

Python 3.12, `uv`, FastAPI, LangGraph 1.2, Anthropic API, LangSmith, DuckDB/Parquet,
Chroma + `sentence-transformers` (hybrid BM25+vector+RRF retrieval), scikit-learn + XGBoost +
SHAP, statsforecast, Presidio, `sqlglot`, Docker/EC2/Nginx/Certbot (target runtime), GitHub
Actions, Model Context Protocol. Full map of every file: `docs/CODE_MAP.md`.
