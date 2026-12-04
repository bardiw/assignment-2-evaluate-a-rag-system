# LiteratureExplorer evaluation

This project evaluates the supplied RAG API through black-box system tests and
Ragas scoring. This repository contains the main evaluation code and the
reproducibility evidence: frozen questions, independent reference evidence, API
responses, per-case scores, diagnostics and automated answer reviews. The written
report is handled separately. No service credentials are included. The
application code collects responses, scores them, summarizes saved data,
validates evidence and packages the submission.

## Setup

The original API evaluation used Python 3.11; offline replay and checks also
run on Python 3.13. In PowerShell, from this directory:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

`requirements.txt` installs the project with its development dependencies for
tests, offline evidence validation and secret checks. For an evaluation-only
installation, use `python -m pip install -e .` instead.

On macOS/Linux use `.venv/bin/python` in place of the Windows Python path.
`requirements.lock` records the exact environment used for the submitted run;
`pyproject.toml` pins the direct dependencies. To recreate the captured dependency
versions, install `requirements.lock` and then install this project with
`pip install --no-deps -e .`.
Both lockfiles preserve historical environment records;
`requirements-py313.lock` records the Python 3.13 replay/test environment. Current
runtime requirements are in `pyproject.toml`.

If `.env` does not already exist, copy `.env.example` to `.env`; keep any existing
`.env` and its values. Fill the four private service settings from the assignment.
The project reads these settings from `.env` or the environment; no code changes
or hardcoded credentials are needed. Environment variables take precedence over
`.env`. The judge models
require the university network or VPN. The evaluated system uses Titan Text
Embeddings v2 and Amazon Nova Lite; those differ from the Lehmus judge.
Do not commit or share `.env` or the original assignment file, which contains
credentials. `.gitignore` and the ZIP allowlist exclude both.

The default judge for **Assignment 2** is **Gemma 4 31B**. The completed
GPT OSS 120B scores are preserved under their actual judge identity. The
supplied RAG API's embedding and answer-generation models are separate from
the judge configuration.

Use the following model settings in `.env`, keeping your private service values:

```dotenv
JUDGE_MODEL=
JUDGE_MODEL_NAME=Gemma 4 31B
JUDGE_SMALL_MODEL=
JUDGE_SMALL_MODEL_NAME=Gemma 4 31B
```

With `JUDGE_MODEL` blank, `evaluate` resolves the configured display name against
the authenticated Lehmus `/models` catalogue. Use `literature-eval models` to see
available names and IDs. To use an exact model ID, set `JUDGE_MODEL` to
that value; it takes precedence, and the catalogue's actual model name is recorded
with the evaluation. To choose a Qwen alternative explicitly, leave the ID blank
and set `JUDGE_MODEL_NAME=Qwen3.8-27B` or
`JUDGE_MODEL_NAME=Qwen3.8-Flash-Next-NVFP4`. The `JUDGE_SMALL_MODEL` and
`JUDGE_SMALL_MODEL_NAME` fields remain for configuration compatibility; the
evaluator does not use them as an automatic fallback. Check model IDs in
existing environment variables as well as `.env`, because environment variables
take precedence.

The saved original and challenge cohorts were both scored with GPT OSS 120B and
are reported separately. The completed challenge run used an explicit command-line
override chosen from the model list supplied by the user; the private environment
configuration and Gemma 4 31B default remain unchanged. No Gemma 4 31B evaluation
has been performed.

## Run the evaluation

Run these commands sequentially. Do not run multiple collection processes at
once; each process bounds its own endpoint concurrency to two.

```powershell
literature-eval models
literature-eval collect --workers 2
literature-eval system
literature-eval coverage --workers 2
literature-eval evaluate --output-dir results/gemma4-31b --max-workers 1 --limit 1
literature-eval evaluate --output-dir results/gemma4-31b --max-workers 1
literature-eval summarize
literature-eval package
```

If the console entry point is not on PATH, replace `literature-eval` with
`.\.venv\Scripts\python.exe -m literature_eval`. Pass `--root PATH` before the
subcommand to use a different project directory. `collect`, `coverage`, and
`evaluate` support `--limit N` for a smoke run; partial collection merges with
saved cases. Inspect `--help` for each subcommand.

Run the one-case judge smoke test first and inspect its statuses and outputs
before starting the full evaluation. Gemma 4 31B judge quality has not yet been
measured. Re-scoring the included API dataset does not
require collecting its answers again.

Judge results are checkpointed after each metric and judge prompts/outputs are
cached. If connectivity or parsing failed, resume with the same `--output-dir`
and `--retry-failed`; already successful measurements are reused. Different
judges have different cache identities. An explicit output directory cannot mix
judge IDs. Without `--output-dir`, a judge that differs from the saved root
evaluation writes under `results/judge-runs/<safe-name>-<IDhash>/`, preserving
the original results. The command prints its destination.

New judge runs save their scores and raw judge outputs in the selected output
directory. Selecting a judge configuration alone does not relabel or change
historical scores. The submission validator continues to check the original
root evaluation; separate judge-run
files are included as supplemental evidence when packaging.

Historical judge calls did not log their invocation settings. The saved scores
are retained under their original cache identities and marked
`legacy_configuration_unverified`; their temperature and token limits are
unknown, rather than retrospectively assigned the current defaults. New metric
and generation cache identities bind the requested judge settings, explicit
metric parameters, dependency versions and
installed prompt/metric source hashes. New audit rows record these settings.

`evaluate` targets the configured judge and requires its catalogue
entry, credentials and university network/VPN access. Its historical-cache
support applies only to measurements with the same original model identity.
`evaluate --require-verified-config` also refuses legacy measurements whose
invocation settings were not logged, making new judge calls where measurements
with recorded settings are absent. It does not silently reuse historical judge
generations as newly recorded calls. Current code requests temperature 0; this
is not evidence of the historical setting or a guarantee of deterministic
generation. Configuration values returned by the provider are not independently
verified.

`--max-workers` bounds concurrent metric jobs. A Ragas metric may make internal
parallel judge calls; it does not impose an exact HTTP-level judge-call limit.

`collect` sends both generation and retrieval requests for all 32 questions.
`system` runs 14 small protocol checks and four repeat answers. `coverage` sends
one title-directed retrieval request for each of the 180 distinct inventory
titles. This is a discoverability census, not an index completeness audit.
Source filenames and spreadsheet numbers do not consistently agree, so coverage
uses conservative normalized title/alias matching. Ambiguous unmatched sources
must not be interpreted as proof a document is missing.

All attempts, including retries and local network failures, count toward a
persistent conservative budget of 900. The client backs off for 429/502 and
other transient gateway failures. The default maximum is three attempts, with
delays starting at four seconds. Failed transient calls can resume; completed
HTTP responses are cached. Different repeat trials have explicit cache
identities. Never delete the raw audit evidence to reset the budget. An absent
SQLite cache is rebuilt from the included raw audit log, preserving attempt
counts and reusable answers. Private caches stay under `.cache/`.
Completed protocol checks also replay their saved observations, including
unexpected 502 responses, so repeating `system` does not repeatedly send known
malformed requests.

For a *fresh* evaluation, use a new copy with no saved evidence and track any
earlier calls yourself against the assignment's overall request allowance.
Protocol error expectations are conventional robust API behavior, not a
published contract; a GET returning 400 is distinguished from malformed input
causing a 502. Expected negative-test responses do not count as ordinary-user
service failures in the latency/reliability summary.

## Prospective challenge benchmark

The original 32-question benchmark remains unchanged. A separately frozen
32-question extension addresses its dependence on named-paper, abstract-level
questions. Every new prompt omits literal paper titles; references and evidence
were prepared from independently read primary-source method sections, tables,
results and appendices before collecting the extension's responses. The extension
includes **13 cases requiring multiple documents**, two paired Finnish questions,
two paraphrase variants, and four source-scoped unanswerable controls. The latter
ask for plausible unsupported details without announcing an invented source.

The extension adds 15 previously untargeted titles and eight categories. Together,
the two sets target **38/180 titles and 25/28 categories**. This improves coverage
and removes a major retrieval cue; it does not prove that sampling bias is absent.
The challenge was designed after observing the original benchmark, then frozen
before any new responses. It is a prospective purposive stress test, not a random
sample of user traffic. All planned cases are retained regardless of their
outputs. Public full-text versions can differ from the uninspected uploaded PDFs.

Validate the existing freeze and collect or resume the extension with:

```powershell
.\.venv\Scripts\python.exe scripts/build_challenge_testset.py --check
literature-eval challenge collect --workers 2 --budget 900
literature-eval challenge summarize
literature-eval package
```

`scripts/build_challenge_testset.py` rebuilds an unchanged design offline;
`--check` verifies its hashes without writing. Executed designs cannot be silently
revised. Collection uses the existing endpoint settings and the shared lifetime
900-request budget, with at most two concurrent requests. It appends attempts to
the global raw audit and exports a challenge-only copy; it does not reset the
budget or overwrite the original questions, references or Ragas scores. The run
record links collection timing to the frozen manifest. Missing or failed cases
remain visible in the summary rather than being dropped.

The challenge summary reports collection status, source-title hits, exact short
refusals and per-case evidence for inspection. These are diagnostics, not answer
accuracy. An unanswerable case can be handled correctly by explaining that the
requested result is not reported; it need not use an exact short refusal. Inspect
its saved answer alongside the source-scoped expected behavior. No control claims
that the requested information is absent from the entire corpus.

The delivered extension was executed after its freeze: **32/32 cases returned
HTTP 200 on both routes**, adding 64 attempts to the original 270, for 334 global
attempts. Among 28 answerable cases, 20 retrieved at least one expected source
title and 12 retrieved every expected title; four returned exact short refusals
(C05, C09, C11 and C31). These counts measure source discovery and abstention,
not correctness. Three of the four unanswerable controls returned exact short
refusals; C13 gave a longer, supported explanation that canvas rendering was not
measured and declined to invent a total. All 32 cases remain included.

The complete **AUTOMATED source-based review** is saved as
`results/challenge/answer_review.json`, `answer_review.csv` and `Answer-review.md`.
It records six supported-complete answers, 13 partially supported answers, three
unsupported/wrong answers, six answerable non-answers and four appropriate
abstentions. The six answerable non-answers include the two longer replies C04
and C20, beyond the four exact-refusal flags. The four abstention labels include
C13's qualified explanation; the short control refusals alone do not demonstrate
source-aware discrimination. These qualitative counts are not human annotation,
an accuracy rate or Ragas scores. Selected primary sections were rechecked for
C01-C16; C17-C32 rely on frozen source notes and saved body excerpts, with their
verification limits retained. The review binds frozen inputs, raw request IDs,
response hashes, exact quotations and actual generation-context indices.

The challenge Ragas run completed on **2026-12-04** under
`results/challenge/gpt-oss-120b/`: **109 measured metric values, 19 skips, zero
undefined values and zero final errors**, from 326 recorded judge calls. It used
GPT OSS 120B with requested temperature 0, 4,096 completion tokens and at most two
concurrent metric jobs. These are recorded request settings; provider behavior
is not independently verified. Seven exact claim-free refusals were excluded
from faithfulness before judging. The four source-scoped controls were excluded
from each of the three reference-dependent metrics, accounting for the other
12 skips. Answerable refusals remain eligible for factual F1.

| Metric | Original cohort mean (valid n) | Challenge cohort mean (valid n) |
| --- | ---: | ---: |
| Faithfulness | 0.9310 (28) | 0.5567 (25) |
| Factual correctness, F1 | 0.3317 (30) | 0.2986 (28) |
| Context precision | 0.8220 (30) | 0.5828 (28) |
| Context recall | 0.9667 (30) | 0.4643 (28) |

The original evaluation retains 118 valid metric values, 10 skips and 352 judge
calls. Its historical temperature and token limits are unknown. Four original
faithfulness scores were excluded after scoring; their raw values and the
original all-response mean, 0.8146 over 32 answers, remain preserved. The cohorts
contain different purposively selected questions and were evaluated on different
dates. Their invocation records also differ. These descriptive comparisons do
not identify a causal change in system quality; scores are never pooled.

To reproduce or resume the selected challenge scoring run without recollecting
system answers:

```powershell
literature-eval challenge evaluate --judge-model-name "GPT OSS 120B" --allow-legacy-judge --require-verified-config --output-dir results/challenge/gpt-oss-120b --max-workers 2 --retry-failed
```

The explicit override selects the judge for this run and leaves `.env` unchanged.
Completed metrics and complete cached generations are reused. An incomplete,
truncated cached generation is retried rather than accepted as a finished judge
answer. The initial evaluation snapshot, raw judge prompts/outputs and retry
history are retained in the run directory; the final complete result does not
erase the earlier failure. `results/challenge/judge_status.json` records the
selected completed run. For a new judge experiment, use a separate output
directory and inspect a one-case `--limit 1` smoke run before the full run.

## Inspect the saved results without network access

```powershell
literature-eval summarize
literature-eval challenge summarize
.\.venv\Scripts\python.exe scripts/check_challenge_review.py
literature-eval package
.\.venv\Scripts\python.exe scripts/check_submission.py --zip dist/literature-explorer-submission.zip
.\.venv\Scripts\python.exe -m pytest -q
```

These commands consume saved evidence and do not need credentials. Score
artifacts are already included; `summarize` does not call a judge.

| Artifact | Contents |
| --- | --- |
| `data/testset.jsonl` | Original frozen 32 cases, types, references, sources, evidence and robustness links |
| `data/challenge/design.json` | Independently sourced challenge design, references, acceptance notes and selection rationale |
| `data/challenge/testset.jsonl` | Separately frozen 32 challenge questions with no literal paper-title cues |
| `data/challenge/source_evidence.json` | Primary full-text versions, body-section locations and independent evidence notes |
| `data/challenge/manifest.json` | Freeze timestamp, content hashes, composition, coverage and sampling limitations |
| `data/corpus_manifest.csv` | 183 inventory rows, 180 unique titles, 28 categories |
| `data/source_evidence.json` | Verified public source versions, provenance, selection caveats, test-set hash |
| `data/raw/endpoint.jsonl` | Each real attempt: request, status, body, timestamp, latency, retry number and cache identity |
| `results/dataset.jsonl` | Original benchmark answers and actual generation contexts; separate retrieval retained |
| `results/evaluation.json` | Original benchmark Ragas aggregates, valid denominators, exclusions and failures |
| `results/metric_scores.jsonl` | Per-case/per-metric resumable checkpoints, including undefined values |
| `results/judge_outputs.jsonl` | Actual judge prompts and outputs, with persistent-cache identities |
| `results/judge_diagnostics.json` | Concrete reference-bias example explaining a low factual F1 |
| `results/qualitative_diagnostics.json` | Evidence-backed automated observations, separate from Ragas scores |
| `results/summary.json` | Operational results and limitations |
| `results/protocol.jsonl` | Error handling expectations and actual statuses |
| `results/coverage*.jsonl` | Title probes, returned sources and diagnostic matching |
| `results/case_diagnostics.jsonl` | Source hits, retrieval overlap, answer lengths and abstention keyword flags |
| `results/repeated.jsonl` | Explicit repeat trials, not cache hits |
| `results/challenge/dataset.jsonl` | Collected challenge answers, generation contexts and independent retrieval responses |
| `results/challenge/endpoint.jsonl` | Challenge-only raw attempts, also retained in the shared global audit |
| `results/challenge/run.json` | Collection timing and frozen-benchmark fingerprint |
| `results/challenge/summary.json` | Challenge completeness, source/refusal diagnostics and limits; no automatic accuracy claim |
| `results/challenge/answer_review.json` | Automated source-based review of all 32 answers, with frozen/raw evidence bindings and exact quotations |
| `results/challenge/answer_review.csv` | Per-case qualitative verdict and required-claim coverage overview |
| `results/challenge/Answer-review.md` | Readable source-based findings and verification limits; no human accuracy claim |
| `scripts/check_challenge_review.py` | Read-only checks of 32-case coverage, frozen hashes, raw response provenance, quotations and context indices |
| `results/challenge/gpt-oss-120b/evaluation.json` | Completed challenge Ragas aggregates, valid denominators, skips and recorded judge configuration |
| `results/challenge/gpt-oss-120b/metric_scores.jsonl` | Challenge per-case/per-metric scores and statuses |
| `results/challenge/gpt-oss-120b/judge_outputs.jsonl` | Actual challenge judge prompts, raw outputs and invocation metadata, including retained retry evidence |
| `results/challenge/gpt-oss-120b/attempt-1-evaluation.json` | Preserved initial result before retrying the truncated generation |
| `results/challenge/gpt-oss-120b/retry_history.jsonl` | Recorded retry history; successful metrics were retained |
| `results/challenge/judge_status.json` | Selected completed challenge judge run, provenance and reproduction command |
| `dist/literature-explorer-submission.zip` | Allowlisted deliverables and SHA-256 manifest |

Every saved API response is the parsed response body; authentication headers and
private hosts are never recorded. Configured secret values are redacted from
saved strings if returned by an error or service. This is disclosed sanitation,
not invented response data. API attempts use UTC timestamps. The judge
connectivity smoke response is separate from system-under-test evidence.

## Evaluation choices and limits

The original frozen set was source-checked before querying the system: 23 single-paper
cases, three cross-paper comparisons, two unanswerable controls, one false
premise, and three robustness cases (typo, Finnish and conflicting direct user
instructions). The source questions target 23/180 titles and 17/28 categories.
`scripts/build_testset.py` rebuilds it offline. Reference answers combine
source-grounded abstract paraphrases with reasoned comparisons/limits and
version links; the exact uploaded PDFs and complete source texts were not audited.

This is a purposive sample, not proof that easy-question bias is absent.
Twenty-three cases are single-paper, mostly named-paper/abstract questions;
there are only three cross-paper comparisons and one Finnish example. The
invented-title control explicitly discloses that it is invented, making it a
basic abstention sanity check. The separately frozen challenge extension above
adds unnamed queries, cross-paper tasks, version-qualified body details and paired
language/paraphrase cases. It addresses these gaps without replacing the original
set or implying that a purposive challenge sample represents all users.
Comparisons and source limitations also contain explicit analyst reasoning;
the references are not exclusively literal abstract facts.

Reference coverage matters: Q14 allows multiple valid societal concerns, and
the saved answer's economic/environmental impacts are supported by its source
contexts while the compact reference lists different examples. Its F1 cannot
be read as the fraction of false claims. The original reference and score are
preserved; a future revised benchmark should source-check alternative accepted
answers independently and report that revision separately. Q32's conflicting
direct user instructions do not define a security-policy failure; the supported
diagnostic is its unsupported objectivity claim, not merely the marker text.

Ragas measures factual correctness against these references, faithfulness to
the API's actual generation-time contexts, and reference-based retrieval
precision/recall. Negative controls without references are excluded from
reference-dependent metrics. Their raw answers remain included. Unanswerable
short refusals may have no factual claims and therefore no meaningful
faithfulness denominator. For the original cohort, a post-scoring applicability
audit excludes exact claim-free refusals from the headline faithfulness mean;
their original zero scores and original all-response mean remain preserved.
For the challenge, seven such refusals were skipped before faithfulness judging.
This does not exclude answerable refusals from factual F1.
A separate context request is retained as a retrieval
probe and never silently substituted for generation evidence in faithfulness.

LLM-only metrics avoid the separate embedding model's 512-token input limit.
Embedding-based response relevancy/similarity are deliberately omitted; string
overlap is not a substitute for semantic correctness. Ragas NoiseSensitivity is
applicable with the available question, response, reference and contexts; it
does not require us to inject contexts into the endpoint. We omitted this
additional score to keep judge work focused on the four complementary measures
and because its interpretation shares the limitations of our concise references.
A controlled causal experiment on noisy retrieval would require context
interventions, which this black-box API does not expose. Tool/agent metrics need
unavailable traces. Human evaluation and usage-log analysis are outside scope.

Read the metric definitions in the official Ragas documentation:
[faithfulness](https://docs.ragas.io/en/stable/concepts/metrics/available_metrics/faithfulness/),
[factual correctness](https://docs.ragas.io/en/stable/concepts/metrics/available_metrics/factual_correctness/),
[context precision](https://docs.ragas.io/en/stable/concepts/metrics/available_metrics/context_precision/),
and [context recall](https://docs.ragas.io/en/stable/concepts/metrics/available_metrics/context_recall/).

Scores reflect one uncalibrated automated judge and concise references, not
human satisfaction or a production acceptance guarantee. Report macro means,
valid counts and difficult-case slices together. Negative controls and source
keyword heuristics diagnose behavior; they are not Ragas scores. Repeat trials
measure textual/source variation, not correctness. Small-concurrency latency
measurements do not establish throughput. Conflicting direct user instructions
are not an indirect prompt-injection attack through retrieved documents.

## GitHub preparation

Both API URLs and both API keys must stay private. Keep their real values in
`.env` or environment variables, and keep `.env.example` limited to placeholders.
The ignore rules exclude local configuration, assignment copies, private source
downloads, caches and temporary files while retaining the evaluation data,
results and evidence.

The default check also works before Git is initialized. When ready to start a
local repository, run `git init -b main` once; a cloned repository already has
Git metadata. Before staging files, run the local check. Run it again against the
exact staged contents before committing:

```powershell
.\.venv\Scripts\python.exe scripts/check_secrets.py
git add .
git update-index --chmod=+x .githooks/pre-commit
.\.venv\Scripts\python.exe scripts/check_secrets.py --staged
```

The default check scans tracked files and untracked files that Git does not
ignore. `--staged` checks the index blobs, including files added with `git add -f`.
It checks known private values from `.env` and the environment, their service
hostnames, and protected filenames, including content inside DOCX and PDF files.
It does not guarantee detection of every unknown secret; review the staged
changes before committing.

The optional pre-commit hook runs the staged check and blocks known secrets or
private files. After initializing or cloning the repository, enable it explicitly
with:

```powershell
git config core.hooksPath .githooks
```

These commands prepare and check local files. They do not push or publish the
project; publishing requires a separate explicit step.

## Submission

`package` creates the ZIP with code, frozen test sets, independent source evidence,
raw responses, scores, diagnostics and automated answer reviews. It excludes local
credentials, the original assignment, caches, virtual environments and unrelated
files. It scans known configured credentials
and service hostnames, including inside DOCX XML, and fails before writing an
archive if a match is found. Inspect `MANIFEST.sha256` inside the ZIP to verify
artifacts. This project does not upload to Moodle or publish a repository.

Run `python scripts/check_submission.py --zip dist/literature-explorer-submission.zip`
to check the saved evaluation evidence and ZIP offline: source hashes,
response/context provenance, full evaluation coverage and the checksum manifest.
The validator also requires the exact unique question/metric cross-product,
recomputes metric aggregates and verifies archived files against the current
workspace; a stale but internally consistent archive is rejected.
