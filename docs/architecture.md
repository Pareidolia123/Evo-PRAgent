# Architecture

EvoAgent-Lite is a small, self-contained multi-agent pull-request review system. Its purpose is to make the mechanics of a dependable review agent explicit and testable: where state lives, how a run is resumed, how a finding is grounded, what reaches the model context, and how a proposed change to review policy is gated before release.

The implementation has no third-party dependencies. SQLite is the only persistence layer, and the default model is deterministic.

## Component map

| Layer | Location | Responsibility |
| --- | --- | --- |
| Domain | `evoagent_lite/domain/` | Unified-diff parsing, lossless batching, deterministic rules, finding normalization, report assembly, versioned policy/Prompt/Skill documents |
| Runtime | `evoagent_lite/runtime/` | Node and session checkpoints, model-call charging, tool-result index, crash/resume primitives |
| Context | `evoagent_lite/context/` | Layered diff views, observation compaction, original-content index and `read_ref` lookup |
| Agents | `evoagent_lite/agents/` | Lead planning, bounded Worker loop, independent Critic, active Prompt/Skill loading |
| Review | `evoagent_lite/review/` | End-to-end review pipeline, tool registry, evidence gate, isolated memory |
| Evolution | `evoagent_lite/evolution/` | Replay cases, deterministic evaluator, proposal generation, validation/holdout gates, release and rollback |
| Infrastructure | `evoagent_lite/infrastructure/` | SQLite store, `RuleModel`/OpenAI-compatible model client, repository-version snapshots |
| Interfaces | `evoagent_lite/interfaces/` | CLI, local JSON HTTP API, static HTML console |

## Review pipeline

The `ReviewPipeline` creates a durable run, then executes named nodes through the runtime. A typical run has these node groups:

1. `plan` — the Lead reads the batch plan, enabled policy, and objective, then delegates file subsets to the Security and Correctness Workers.
2. `batches` — persists the parsed, lossless batch layout.
3. `<batch>:security` and `<batch>:correctness` — bounded Worker sessions for each batch. A Worker can call tools, observe results, and finish with candidate findings.
4. `<batch>:critic` — the Critic independently keeps or drops each candidate and records a reason.
5. `<batch>:gate` — the deterministic `FindingGate` validates each kept candidate against policy, diff positions, and actual tool observations.
6. `merge` — combines accepted findings across batches, deduplicates by `(rule, path, line)`, and assembles the report with rejected candidates and stage labels.
7. `memory` — stores episodic findings for the tenant/repository scope when memory is enabled.

The two Workers run serially in the current implementation so replays are deterministic. The node format does not depend on that choice; a concurrent scheduler would need to coordinate SQLite writes and shared run state.

### Run inputs and frozen context

At run creation, the pipeline captures a repository version, the active review policy, and the active Prompt/Skill artifacts in the run's `meta` row. Resuming uses those frozen values rather than the current active versions, so an evolution release cannot silently change an in-progress review.

A repository snapshot is one of:

- a diff hash when only a diff is available;
- a Git `HEAD` plus dirty marker and digests of the diffed files;
- filesystem digests for the diffed files when `repo_root` is not a Git checkout.

The snapshot's `digest` is compared before every resume. A mismatch raises `RepoVersionConflict`.

## Durable runtime and recovery

`Runtime` wraps a `Store` row and exposes the primitives the pipeline and Worker loop use. Persisted state is split across several tables so each kind of state has an explicit owner:

| State | Storage | Written when |
| --- | --- | --- |
| Run metadata, frozen inputs, budget and status | `runs` | Run creation, budget changes, status transitions, completion |
| Node result | `nodes` | A node starts (`running`) and finishes (`done`) |
| Worker/role conversation checkpoint | `sessions` | After each tool observation or final action |
| Tool observation | `tool_results` | Immediately after a tool invocation |
| Original content for later lookup | `context_entries` | When diff rows or observations enter the context index |
| Tenant/repo memory | `memories` | After a completed review or feedback update |
| Version bodies, gate evidence, activation history | `versions`, `activations` | Proposal, evaluation, release, rollback |

### Pause and resume contract

- Every model decision is charged before the call with `Runtime.charge(1)`. If the call would exceed the budget, the store is marked `paused_budget` and `BudgetPaused` propagates to the caller/CLI.
- `resume(run_id, extra_budget)` adds budget when requested and re-enters the pipeline. A completed run returns its stored report without re-executing.
- A node whose stored status is `done` returns its stored output and is not invoked again.
- For unfinished nodes, the role restores its session checkpoint. The session history retains each observation's reference and digest, while full tool results live in the append-only tool index under `(run_id, session, index)`.
- Tool observations referenced by a restored session are not executed again. An in-flight model action that failed before the session checkpoint was persisted may be attempted again; the checkpoint boundary is therefore "after a persisted node result, after a persisted tool observation/session, or after a persisted budget charge."
- A process crash leaves the run row in `running`. A later `resume` re-enters unfinished nodes; the web console treats `running` as resumable as well.
- `RunConflict` is raised for a duplicate run ID or a resume with a different model than the run was created with.

### Error and cancellation model

This project models pause, crash recovery, and explicit retry; it does not implement a distributed lease or cooperative cancellation protocol. The local console serializes reviews and resumes with an in-process lock, which is sufficient for a single process. The CLI does not coordinate concurrent writers beyond SQLite's transaction and locking behavior.

## Role handoffs and evidence gate

### Workers and tools

Each Worker session is a bounded loop (`max_steps=4` by default):

1. Build a context view from the current batch, observations, memories, policy, and tool catalog.
2. Charge a model call and ask for a `tool` or `final` action.
3. On `tool`, invoke a registered tool, append the observation to the session, persist the tool result, and continue.
4. On `final`, normalize candidate findings and stop.

Registered tools are:

- `scan_patterns(domain)` — deterministic rule scan over added lines in the batch.
- `read_context(path, line, radius)` — surrounding lines from `repo_root` when available, otherwise diff context.
- `read_diff(path, start, end)` — added lines in a specific range.
- `list_files()` — batch file metadata.
- `read_ref(ref)` — original text or tool result by index reference.

### FindingGate

The gate is the boundary between untrusted model output and the report. A candidate is rejected when any of these checks fails:

- its confidence is below the active policy's `min_confidence` (default `0.55`);
- its severity is unknown;
- its path is not in the batch or its line is not an added line in that batch;
- its evidence quote is missing;
- it does not name both a tool and an observation index;
- the source session has no such observation, or the cited tool does not match the observation;
- the quote is not a substring of the cited observation's result data;
- a `high` severity finding cites a tool outside `scan_patterns` / `read_context`.

Passing findings are deduplicated by `(rule, path, line)`, keeping the higher-confidence version. Rejections carry a stage (`critic`, `gate`, or `merge`) and a reason in the report.

## Layered context

`ContextManager` builds two related views.

### Diff view

The diff view keeps whole source text in the `context_entries` index, then selects rows for the prompt. When the selected text would exceed its character budget:

- rows are ranked by rule severity and confidence;
- high/medium-risk rows are pinned first;
- omitted line ranges are annotated with a hint to use `read_diff` or `read_ref`;
- the full text remains retrievable by `diff:<path>:<line>`.

### Layered worker view

`layered_view` produces `pinned_code`, `key_evidence`, `recent_tool_results`, `early_process_summary`, and `low_risk_diff_summary`:

- high/medium-risk code is pinned up to the budget;
- only a short recent preview of low-risk code is included, with the rest represented by a count and reference pattern;
- only the latest `observation_window` observations are shown in full; earlier observations are reduced to tool-specific summaries while keeping their references.

The compaction is deterministic, not an LLM summary. Tool summaries keep fields such as the domain, scanned file count, hit count, matched rules, and path/line metadata. `read_ref` resolves `tool:<session>:<index>` and `diff:<path>:<line>` back to the stored original content; tool references are loaded from the full `tool_results` index rather than from the summarized prompt view.

Estimated token counts use `len(serialized text) // 4` and are used for benchmark comparisons only; the runtime budget itself counts model calls.

## Isolated memory

`MemoryManager` has two persisted scopes, keyed by `(tenant, repo, scope, key)`:

- `episodic` — one record per completed finding, keyed by `finding:<rule>:<path>:<line>`;
- `procedural` — aggregate accept/reject feedback counters per rule, keyed by `feedback:<rule>`.

Recall scores entries by keyword overlap with the query string, then by recency, and limits results. It is not vector search. Working memory — the bounded observation window — lives in the Worker session checkpoint and is not a third persisted memory scope. All reads and writes include the tenant and repository, so two tenants or repositories cannot see each other's entries.

## Policy, Prompt, and Skill evolution

### Replay cases

`ReplayCase` is the unit of evidence:

```text
id, kind, diff, expected findings, code_version,
verification_steps, fix_diff, description
```

`kind` is `missed`, `false_positive`, `clean`, or `bad_fix`. The case records the code version it was captured against and the verification steps needed to judge a proposed fix. Cases are serialized canonically for dataset hashing.

### Proposals

`ProposalGenerator` maps failure modes to artifacts:

- missed finding → Skill candidate with `add_rules` for the missing rule(s);
- false positive → Prompt candidate with `suppress_rules` for the extra rule(s);
- bad fix → Skill candidate that enables verification and records the case's steps.

Every candidate is stored as a new `versions` row with its body, reason, source case IDs, and a candidate status. A policy-engine path can also add all missing rules from Validation automatically. Reasons include the replay case ID and code version.

### Gates

The policy gate compares a candidate with the active baseline:

- Validation must strictly improve F1;
- Holdout is evaluated only if Validation passes, and must not reduce F1.

Prompt/Skill gates additionally count rejected bad fixes:

- Validation passes when F1 improves, or when F1 is equal and more bad fixes are rejected;
- Holdout must not regress F1 or bad-fix rejection count.

The evidence attached to a version includes the candidate and baseline metrics, dataset hashes, case counts, the gate rule, and the decision. A candidate may be released only after a `validated` decision. `release` activates the version; `rollback` restores the previous activation and records `rolled_back`/`active`/`retired` states as appropriate.

### Fix verification

The lite evaluator supports portable steps such as `compile:python` (parse added lines with `compile`) and `rescan:enabled` (re-scan the fixed diff for still-enabled rules). These are lightweight simulations; no external compiler, test runner, or arbitrary code execution is performed.

## Design boundaries

- Workers execute serially; concurrency is intentionally left to a future scheduler.
- Memory matching is lexical, not semantic.
- The budget is measured in model calls.
- The dataset and benchmark models are synthetic and deterministic.
- The local HTML console has no authentication and should listen on loopback only.
- No GitHub App, webhook receiver, Redis queue, PostgreSQL, or OpenTelemetry deployment is included.
