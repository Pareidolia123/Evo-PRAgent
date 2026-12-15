# EvoAgent-Lite

**A compact, checkpointed multi-agent PR review runtime built with Python's standard library and SQLite.**

EvoAgent-Lite keeps the interesting parts of an agent system — durable execution, role-separated tool use, evidence-gated findings, layered context, isolated memory, and replay-based policy evolution — and removes the infrastructure. The default model is deterministic and offline: demos, tests, and benchmarks run without an API key or external services.

## At a glance

- **Durable runtime** — node and Agent-session checkpoints, a tool-result index, a budget ledger, and repository version checks let a run pause or crash and resume at the right boundary.
- **Role-separated review** — Lead delegation, Security and Correctness Workers with bounded tool loops, an independent Critic, and a deterministic `FindingGate`.
- **Context without truncating source text** — risk-first layered views summarize early process state while retaining original-index references for on-demand reads via `read_ref`.
- **Scoped memory** — episodic findings and aggregated feedback are isolated by tenant and repository.
- **Replay-driven evolution** — missed findings, false positives, and bad fixes become replay cases; Prompt/Skill candidates are versioned, gated on Validation/Holdout, released, and rolled back.
- **One dependency-free interface for every workflow** — CLI, local JSON API, and a single-page HTML console; an OpenAI-compatible client is optional.

## Architecture

```text
Unified diff
    │
    ▼
parse diff ──> lossless batches
    │
    ▼
Lead: plan + delegate
    │
    ├── Security worker:      scan_patterns / read_context / read_diff / read_ref
    └── Correctness worker:   same bounded tool loop
    │
    ▼
Critic (independent keep/drop)
    │
    ▼
FindingGate: confidence + diff position + observation citation + tool evidence
    │
    ▼
merge → report → tenant/repository-scoped memory

Cross-cutting runtime: node checkpoints, session checkpoints, tool-result index,
                       context index, budget ledger, repository snapshot

Offline evolution: ReplayCases (Validation) → candidate freeze → Holdout → release / rollback
```

The five core mechanisms are described in [Architecture](docs/architecture.md). The CLI, HTTP API, model providers, and storage tables are documented in [Interfaces](docs/interfaces.md). Benchmark setup and exact numbers are in [Benchmarks](docs/benchmarks.md).

## Repository layout

```text
EvoAgent-Lite/
├── evoagent_lite/
│   ├── domain/          diff parsing, rules, findings, reports, versioned strategy documents
│   ├── runtime/         checkpointed runtime engine and tool-result index
│   ├── context/         layered context views and the original-content index
│   ├── agents/          Lead, bounded Worker, Critic, strategy loading
│   ├── review/          pipeline, tools, evidence gate, isolated memory
│   ├── evolution/       replay cases, evaluator, proposals, version gates
│   ├── infrastructure/  SQLite store, RuleModel/OpenAI client, repository snapshot
│   └── interfaces/      CLI, local HTTP server, static console
├── benchmarks/          reproducible offline benchmarks
├── examples/            demo unified diff
├── results/             generated benchmark results
├── tests/               unittest suite
└── docs/                architecture, interfaces, benchmarks
```

## Quick start

Requires Python 3.10+. There is nothing to install for the offline path.

```bash
cd EvoAgent-Lite

# End-to-end demo: paused review → resume → report → policy evolution
python3 -m evoagent_lite demo

# Review, pause on a small budget, and continue from the checkpoint
python3 -m evoagent_lite review --diff examples/demo.diff --db runs.db --budget 3 --run-id demo-run
python3 -m evoagent_lite resume demo-run --db runs.db --extra-budget 20
python3 -m evoagent_lite report demo-run --db runs.db

# Inspect version gates and roll back the active version
python3 -m evoagent_lite evolve --db runs.db
python3 -m evoagent_lite versions --db runs.db
python3 -m evoagent_lite rollback --db runs.db --kind policy

# Local HTML console: http://127.0.0.1:8765/
python3 -m evoagent_lite web --db runs.db

# Tests and benchmarks
python3 -m unittest discover -s tests -v
python3 benchmarks/run_benchmarks.py
```

`pip install -e .` installs the `evoagent-lite` command, which is equivalent to `python3 -m evoagent_lite`.

## Real-model mode

`RuleModel` is the default: the same orchestration, evidence, and evolution logic, with deterministic matching instead of model inference. To use an OpenAI-compatible chat endpoint:

```bash
export DEEPSEEK_API_KEY=...
python3 -m evoagent_lite review \
  --diff examples/demo.diff --db runs.db \
  --llm-base-url https://api.deepseek.com \
  --llm-model deepseek-chat --llm-key-env DEEPSEEK_API_KEY
```

The local console reads `DEEPSEEK_API_KEY` (or `OPENAI_API_KEY`) from the process environment when DeepSeek is selected. The key is never written to the page, SQLite, or API responses. `RuleModel` and all tests run without a key.

No controlled real-model evaluation is shipped; this repository makes no accuracy or cost claims for real models or GitHub pull requests.

## Reproducible benchmarks

`python3 benchmarks/run_benchmarks.py` writes `results/lite_benchmarks.json`. The results below come from the repository's synthetic replay cases and deterministic `RuleModel`, not from a real LLM or real pull requests.

| Benchmark | Setup | Result |
| --- | --- | --- |
| Crash recovery | 21 review cases, 100 random node/session-boundary interruptions | 100/100 recovered with identical reports; 0 repeated model calls; 39.1% fewer aggregate estimated input tokens than a from-scratch rerun (35.0% mean per trial) |
| Multi-agent gate | 21 cases; noisy single-worker baseline vs multi-agent + `FindingGate` | F1 0.444 → 0.833; 42/42 injected unsupported findings rejected; gate stress 100/100 valid kept and 100/100 invalid rejected |
| Layered context | 8 cases with 3 files × 80 added lines; full view vs compact view | 71,363 → 31,421 estimated input tokens (−56.0%); 8/8 same findings; 8/8 index round-trips |
| Evolution gate | 12 Validation + 11 Holdout cases, each with one bad fix | auto candidate 0.875 → 0.947 Validation but 0.750 → 0.714 Holdout (rejected); narrowed candidate 0.941 / 1.000 (validated); bad-fix Skill check rejected 1/1 |

> The clean single-worker baseline also scores 0.833 F1. The multi-agent result isolates robustness to unsupported findings through the evidence gate, not better recall. Input tokens are estimated as context characters / 4. See [Benchmarks](docs/benchmarks.md) for methodology and limitations.

## Design boundaries

- The two Workers currently run serially for deterministic replay; the node structure is ready for concurrency, but concurrent SQLite writes would need coordination.
- Memory retrieval is keyword overlap, not vector search.
- The runtime budget counts model calls, not tokens, which keeps the pause/resume mechanics explicit.
- The replay evaluator's compile/rescan verification is a lightweight simulation; it does not run a real compiler or test suite.
- The project focuses on review orchestration and the evolution loop. It does not include a GitHub App, webhooks, a Redis queue, or PostgreSQL/OpenTelemetry deployment.

## Documentation

- [Architecture](docs/architecture.md) — recovery model, role handoffs, evidence gate, context layering, memory scopes, and version gates
- [Interfaces](docs/interfaces.md) — CLI commands, HTTP endpoints, model providers, and SQLite schema
- [Benchmarks](docs/benchmarks.md) — reproducible setups, results, and interpretation limits

## License

MIT — see [LICENSE](LICENSE).
