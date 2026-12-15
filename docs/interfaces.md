# Interfaces

EvoAgent-Lite exposes a command-line interface, a local HTTP console, and a small Python API. All three use the same SQLite store and the same review/evolution implementations.

## Installation and entry points

From the project root:

```bash
python3 -m unittest discover -s tests -v
python3 -m evoagent_lite demo
python3 -m evoagent_lite web
```

Installing the project (`pip install -e .`) exposes the `evoagent-lite` console script, which points at `evoagent_lite.interfaces.cli:main`. The package requires Python 3.10 or newer and has no third-party runtime dependencies.

The default database is `.evoagent-lite.db` in the current directory for every command except `evolve` and `demo`, which use a temporary database unless `--db` is supplied.

## CLI

```text
evoagent-lite review --diff FILE [options]
evoagent-lite resume RUN_ID [options]
evoagent-lite runs [--db PATH] [--limit N]
evoagent-lite report RUN_ID [--db PATH] [--json]
evoagent-lite versions [--kind policy|prompt|skill] [--name NAME]
evoagent-lite rollback [--kind policy|prompt|skill] [--name NAME]
evoagent-lite evolve [--db PATH]
evoagent-lite web [--host 127.0.0.1] [--port 8765]
evoagent-lite demo [--diff FILE] [--budget 3]
```

### `review`

| Option | Default | Meaning |
| --- | --- | --- |
| `--diff` | required | Path to a unified diff |
| `--db` | `.evoagent-lite.db` | SQLite database path |
| `--budget` | `30` | Maximum model calls |
| `--tenant` | `default` | Memory isolation namespace |
| `--repo` | `local` | Memory isolation namespace |
| `--run-id` | generated | Caller-supplied run ID |
| `--repo-root` | none | Checkout used for `read_context` and the repository snapshot |
| `--no-memory` | off | Disable episodic/procedural memory for this pipeline |
| `--json` | off | Print the report as JSON instead of Markdown |
| `--llm-base-url` | none | Enable an OpenAI-compatible endpoint |
| `--llm-model` | none | Required when `--llm-base-url` is set |
| `--llm-key-env` | `OPENAI_API_KEY` | Name of the environment variable holding the key |

With no `--llm-base-url`, the deterministic `RuleModel` is used. If the budget is exhausted, the run is checkpointed and the command exits with status `2`; error messages go to stderr. A successful review exits `0`; input, storage, resume-conflict, or model errors exit `1`.

### `resume`

| Option | Default | Meaning |
| --- | --- | --- |
| `run_id` | required | Positional run ID |
| `--db` | `.evoagent-lite.db` | SQLite database path |
| `--extra-budget` | `10` | Additional model calls |
| `--json` | off | Print the report as JSON |
| model options | — | Same flags as `review` |

The CLI constructs the resume model from the current command-line options. To resume a run created with an external model, repeat `--llm-base-url`, `--llm-model`, and (if needed) `--llm-key-env`. A different model name than the one recorded in the run's metadata raises `RunConflict`.

### Other commands

- `runs` prints `id`, `status`, `used/budget`, `tenant/repo`, and `created_at` for recent runs.
- `report` prints the stored report of a completed run; for a paused or running run it prints the status and a resume hint.
- `versions` lists policy, Prompt, and Skill versions with status, reason, and recorded Validation/Holdout evidence. `--kind` and `--name` filter the listing.
- `rollback` restores the previous activation for a kind/name track. Policy uses the name `review`; Prompt defaults to `worker`; Skill defaults to `core-review` when `--name` is omitted.
- `evolve` runs the built-in gate demonstration: baseline, automatic broad candidate (passes Validation, fails Holdout), narrowed candidate (passes both, release and rollback), then Prompt and Skill candidates. Its output includes the decision and evidence values shown on the console.
- `demo` runs a small review with a budget that pauses, resumes it with extra budget, prints the report, and runs the evolution demonstration.
- `web` starts the local console described below.

### External model configuration

The CLI and web console share the OpenAI-compatible client (`evoagent_lite.infrastructure.models.OpenAICompatibleModel`). The client sends `POST {base_url}/chat/completions` with `temperature: 0`, a JSON system/user message pair, and a `Bearer` API key read from an environment variable. It parses one JSON action from the assistant content. Network, non-JSON, and malformed-response errors raise `ModelError`.

DeepSeek example:

```bash
export DEEPSEEK_API_KEY=...
evoagent-lite review \
  --diff examples/demo.diff \
  --db .evoagent-lite.db \
  --llm-base-url https://api.deepseek.com \
  --llm-model deepseek-chat \
  --llm-key-env DEEPSEEK_API_KEY
```

For resuming that run, pass the same model flags. API keys are never written to the database, reports, or console responses.

## Local HTML console

`evoagent-lite web` starts a dependency-free `ThreadingHTTPServer` on `127.0.0.1:8765` and serves `evoagent_lite/interfaces/static/index.html` at `/`. The page can edit a unified diff, choose `rule` or `deepseek`, set a budget and tenant/repo, run a review, and resume a paused result.

The web layer resolves the DeepSeek configuration from the process environment:

| Variable | Default | Purpose |
| --- | --- | --- |
| `DEEPSEEK_API_KEY` or `OPENAI_API_KEY` | none | API key; checked at request time |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | OpenAI-compatible endpoint |
| `DEEPSEEK_MODEL` | `deepseek-chat` | Model name sent in the request |

The health endpoint reports only whether a key is configured; the key itself is never returned. When resuming a run, the web layer reconstructs the model recorded in the run metadata (`rule` or `openai:<model>`). A missing key gives a `400` response.

### HTTP endpoints

| Method and path | Input | Response |
| --- | --- | --- |
| `GET /` or `/index.html` | — | Static console page |
| `GET /api/health` | — | `{"ok": true, "models": ["rule", "deepseek"], "deepseek_configured": bool, "db": "..."}` |
| `GET /api/demo` | — | `{"filename": "...", "diff": "..."}` |
| `GET /api/runs?limit=N` | `limit` clamped to 1–100, default 20 | `{"runs": [...]}` |
| `GET /api/run/{run_id}` | path ID | `{"run_id", "status", "used", "budget", "report", "model"}` |
| `POST /api/review` | JSON body | Same run payload |
| `POST /api/resume` | JSON body | Same run payload |

`POST /api/review` accepts:

- `diff` (required, non-empty string);
- `model`: `rule` (default) or `deepseek`;
- `budget`: default `100`, integer `0`–`100000`;
- `tenant`: default `default`;
- `repo`: default `local`.

`POST /api/resume` accepts:

- `run_id` (required);
- `extra_budget`: default `0`, integer `0`–`100000`.

Request bodies must be JSON objects of at most 8 MiB. A budget pause is returned as a normal run payload with status `paused_budget`, not as an HTTP error. Error responses use `{"error": "..."}` with status:

- `400` for invalid input, unknown model names, or a missing API key;
- `404` for an unknown run;
- `409` for a model/run conflict;
- `502` for an external-model failure;
- `500` for a SQLite or otherwise unexpected server error.

Reviews and resumes are serialized by an in-process lock. The server has no authentication and is intended for loopback use.

## Python API

```python
from evoagent_lite import (
    PolicyEvolutionEngine,
    ReviewPipeline,
    RuleModel,
    Store,
    holdout_cases,
    validation_cases,
)
from evoagent_lite.infrastructure import OpenAICompatibleModel

store = Store("review.db")
pipeline = ReviewPipeline(store, model=RuleModel(), memory=True)
report = pipeline.run(
    diff_text,
    budget=30,
    tenant="acme",
    repo="payments",
    repo_root="/path/to/checkout",
)
```

`ReviewPipeline(config=ReviewConfig(...))` accepts:

| Field | Default | Effect |
| --- | --- | --- |
| `max_batch_lines` | `120` | Maximum changed lines per batch |
| `context_chars` | `6000` | Diff/layered-context character budget before compaction |
| `observation_window` | `2` | Number of full recent observations kept in a Worker view |
| `max_steps` | `4` | Worker loop bound (tool calls plus final action) |

`run(...)` raises `BudgetPaused` when a model call cannot be charged; the error carries `run_id`, `used`, and `budget`. `resume(run_id, extra_budget=0)` continues an existing run. Errors include `RunConflict`, `RepoVersionConflict`, `ModelError`, and `ValueError`.

To use an external model in Python:

```python
model = OpenAICompatibleModel(
    base_url="https://api.deepseek.com",
    model="deepseek-chat",
    api_key=os.environ["DEEPSEEK_API_KEY"],
)
pipeline = ReviewPipeline(Store("review.db"), model=model)
```

Evolution usage:

```python
engine = PolicyEvolutionEngine(store)
engine.ensure_baseline()
candidate = engine.propose(add_rules=["SEC003"], reason="from replay case v11")
result = engine.evaluate(candidate["id"], validation_cases(), holdout_cases())
if result["version"]["status"] == "validated":
    engine.release(candidate["id"])
engine.rollback()
```

`evaluate_policy(policy, cases)` returns true/false positives and negatives, precision, recall, F1, and the missed/extra finding lists. `evaluate_strategy(policy, prompt, skills, cases)` returns the same review metrics plus a `bad_fix` summary and per-case verification results. `ReplayCase` instances can be built in Python or loaded from the bundled datasets.

## Storage and JSON report

The SQLite schema is described in [architecture.md](architecture.md#durable-runtime-and-recovery). Reports returned by the pipeline and stored in `runs.report_json` contain:

- a `summary` object with total finding count and severity counts;
- accepted `findings` with rule, path, line, severity, message, confidence, and evidence;
- `batches` describing the lossless batch plan;
- `rejections`, each with stage, batch, finding, and reason;
- the effective `policy`, active `artifacts` summary, `repo_version`, and model name;
- a Markdown rendering under `markdown`.

The report is JSON-serializable and safe to print with `--json`; it does not contain API keys. Budget usage (`used`/`budget`) and status live on the run row and are exposed by the `runs` command and the web API.
