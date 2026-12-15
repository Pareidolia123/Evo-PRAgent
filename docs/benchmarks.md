# Benchmarks

The numbers in this document come from `benchmarks/run_benchmarks.py` and are stored in `results/lite_benchmarks.json`. They are **offline, synthetic** measurements: the replay cases are generated in this repository, the default `RuleModel` is deterministic, and no real LLM or GitHub pull request is involved. They exercise the runtime, context accounting, tool grounding, and evolution gates; they are not production accuracy claims.

Reproduce with:

```bash
python3 benchmarks/run_benchmarks.py --out results/lite_benchmarks.json
```

The experiment uses Python 3.13 on a local SQLite database. Metric values are deterministic; only the stored wall-clock `one_round_seconds` field varies between runs.

## Dataset

`validation_cases()` and `holdout_cases()` provide 12 and 11 replay cases respectively. Each set contains one `bad_fix` case; excluding those leaves 21 review cases (missed findings, false positives, and clean cases) used by the recovery and collaboration benchmarks. Each case is a small unified diff with expected findings and a code version.

## Recovery

Method:

- 100 trials. Each trial picks one of the 21 review cases in rotation.
- A normal `ReviewPipeline` run establishes the reference report and model-call count.
- A second run uses a fault hook to simulate a process crash at a randomly chosen node/session persistence boundary.
- The crashed run is resumed with a new pipeline instance. Input tokens are estimated as `len(serialized context) // 4` and counted by a wrapper around the model.

| Metric | Result |
| --- | --- |
| Recovery success | 100 / 100 (1.0) |
| Average normal model calls | 5.75 |
| Average calls before simulated crash | 3.95 |
| Average final calls after resume | 5.75 |
| Average repeated model calls | 0.0 |
| Average normal-run input tokens | 3,522.72 |
| Average recovered-run input tokens | 3,522.72 |
| Average from-scratch tokens (crash prefix + full rerun) | 5,782.98 |
| Mean reduction vs from-scratch | 35.03% |
| Aggregate reduction vs from-scratch | 39.08% |

A success requires the resumed run to complete, produce the same findings as the uninterrupted run, and use the same number of model calls as the normal run. The result shows that completed node results and persisted tool/session state are reused rather than replayed. Token figures are an estimate of context payloads; they are not billing data from a model provider.

## Collaboration and evidence gate

Method: 21 review cases are scored with a single Worker baseline and with the full pipeline (Lead, two Workers, Critic, `FindingGate`). The noisy variants wrap the deterministic model so that each Worker final action injects one unsupported finding. Clean scores are included for reference.

| Variant | TP | FP | FN | Precision | Recall | F1 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Single Worker, clean model | 10 | 0 | 4 | 1.000 | 0.714 | 0.833 |
| Single Worker, noisy model | 10 | 21 | 4 | 0.323 | 0.714 | 0.444 |
| Full pipeline, noisy model | 10 | 0 | 4 | 1.000 | 0.714 | 0.833 |

The noisy single-worker run injected 21 unsupported candidates; the noisy full-pipeline run injected 42 (one per Worker final), and the gate rejected all 42. The clean single-worker F1 is already 0.833, equal to the full pipeline: with the same rule model and tools, the multi-agent structure does not raise raw recall. The benchmark measures the gate's ability to restore precision when model output contains unsupported findings.

A separate gate stress test feeds 100 valid and 100 invalid candidates:

- 100 / 100 valid candidates kept;
- 100 / 100 invalid candidates rejected;
- invalid categories: missing quote, path outside the batch, line outside the diff, confidence 0.5 below the 0.55 floor, and a quote absent from the cited observation.

## Layered context

Method: 8 synthetic diffs, each with 3 files and 80 added lines per file (240 added lines), containing a small number of risky lines. The same deterministic pipeline runs with a "full" configuration and a "compact" configuration:

| Setting | `context_chars` | `observation_window` | `max_batch_lines` |
| --- | ---: | ---: | ---: |
| Full | 200,000 | 100 | 2,000 |
| Compact | 6,000 | 2 | 2,000 |

| Metric | Full | Compact |
| --- | ---: | ---: |
| Average input tokens | 71,363.0 | 31,421.0 |
| Average model calls | 8.0 | 8.0 |
| Input-token reduction | — | 55.97% |
| Same findings | — | 8 / 8 (100%) |
| Context index round-trip | — | 8 / 8 |

The compact configuration still pins high/medium-risk code and key evidence, but summarizes early process and low-risk rows and uses an original-content index. The difference is a controlled budget effect under the deterministic model, not a general claim about LLM summarization quality.

## Evolution gates

The bundled replay sets contain 12 Validation cases and 11 Holdout cases, each with one bad-fix case.

| Candidate | Validation F1 (baseline → candidate) | Validation | Holdout F1 (baseline → candidate) | Holdout | Final status |
| --- | --- | --- | --- | --- | --- |
| Auto: add all missing rules | 0.875 → 0.947 | pass | 0.750 → 0.714 | fail | rejected |
| Narrowed: add only `SEC003` | 0.875 → 0.941 | pass | 0.750 → 1.000 | pass | validated |
| Prompt: suppress rules | 0.875 → 0.875 | fail | not evaluated | — | rejected |
| Skill: adds bad-fix verification | 0.875 → 0.875 | pass | 0.750 → 0.750 | pass | validated |

The auto candidate demonstrates why a separate Holdout is required: a broad rule addition improves Validation F1 but reduces Holdout F1. The narrowed candidate passes both gates and is released, then rolled back, in the CLI demonstration. The Skill candidate is validated with equal F1 and 1 / 1 bad-fix rejection: `compile:python` passes and `rescan:enabled` reports the remaining `COR001@loader.py:4`.

The gates are deterministic policy checks on synthetic cases. They demonstrate the mechanics of evidence-backed promotion and rollback, not evidence that the rule set is correct for real repositories.

## Limitations

- No real model or real pull request results are reported here.
- Input tokens are estimated from serialized context lengths, not provider usage.
- Recovery uses simulated fault injection in a single process; it does not test machine-level failure, concurrent writers, or distributed coordination.
- The recovery token saving compares against rerunning the entire review after a crash; it excludes any work done before the crash that was not persisted.
- Collaboration and context benchmarks use small synthetic datasets and one deterministic model. Re-run any experiment before drawing conclusions about another model, repository, language, or budget.
