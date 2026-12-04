"""Resumable Ragas 0.4.4 scoring with explicit missing-data states."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
from importlib.metadata import distribution, version
import json
import math
import os
from pathlib import Path
import random
import statistics
import threading
from typing import Any

from .config import redact
from .storage import fingerprint, read_jsonl, write_json, write_jsonl

METRIC_NAMES = ("faithfulness", "factual_correctness", "context_precision", "context_recall")
METRIC_PARAMETERS = {
    "faithfulness": {"max_retries": 1},
    "factual_correctness": {"mode": "f1", "beta": 1.0, "atomicity": "low", "coverage": "low", "language": "english"},
    "context_precision": {"max_retries": 1},
    "context_recall": {"max_retries": 1},
}
METRIC_POLICY = {
    "faithfulness": "Claims supported by the contexts returned with the generated answer; excluded when only independent retrieval is available. Exact claim-free refusals ('I don't know', 'I do not know', 'En tiedä', with optional final punctuation) have no scientific claim denominator and are excluded irrespective of answerability or raw score. Original judge scores are retained as excluded_raw_score; answerable refusals remain failures in reference-based and system findings.",
    "factual_correctness": "Claim-level F1 against a source-grounded reference; answerable reference cases only; reference incompleteness can penalize valid elaboration.",
    "context_precision": "Reference-based average precision of the returned context ranking; measures this query's reference evidence, not collection-wide precision.",
    "context_recall": "Reference claims supported by returned contexts; not document-collection recall.",
    "excluded": "ResponseRelevancy and semantic AnswerCorrectness require embeddings; omitted to avoid unverified truncation under the supplied embedding model's 512-token limit. Tool, SQL, agent and summarization metrics do not match this single-turn RAG task.",
}


def _judge_configuration(settings: Any) -> dict:
    """Record requested settings; provider-side defaults remain unverified."""
    token_limit = getattr(settings, "judge_max_completion_tokens", 4096)
    if not isinstance(token_limit, int) or isinstance(token_limit, bool) or token_limit < 1:
        raise ValueError("Judge completion token budget must be a positive integer")
    return {
        "model": settings.judge_model, "temperature": 0,
        "max_completion_tokens": token_limit, "n": 1,
        "timeout_s": settings.judge_timeout, "client_max_retries": 1,
        "wrapper_bypass_temperature": True, "wrapper_bypass_n": False,
        "use_responses_api": False,
        "ragas_run_config": {"max_workers": 4, "timeout_s": settings.judge_timeout, "max_retries": 1},
        "metric_timeout_s": max(600, settings.judge_timeout * 4),
        "other_generation_parameters": "Not explicitly sent; provider defaults were not independently verified",
        "dependency_versions": {name: version(name) for name in (
            "ragas", "langchain-openai", "langchain-core", "openai")},
    }


def _metric_identity(name: str, ragas_version: str) -> dict:
    """Hash installed prompts and metric logic for new-run cache identities."""
    modules = {
        "faithfulness": ["_faithfulness.py"],
        "factual_correctness": ["_factual_correctness.py", "_faithfulness.py", "utils.py"],
        "context_precision": ["_context_precision.py"],
        "context_recall": ["_context_recall.py"],
    }
    package = distribution("ragas")
    paths = ["ragas/metrics/" + module for module in modules[name]]
    paths += ["ragas/metrics/base.py", "ragas/prompt/pydantic_prompt.py"]
    hashes = {path: hashlib.sha256(Path(package.locate_file(path)).read_bytes()).hexdigest()
              for path in paths}
    return {"metric": name, "ragas_version": ragas_version,
            "parameters": dict(METRIC_PARAMETERS[name]),
            "prompt_identity_method": "SHA-256 of installed metric/default-prompt source and prompt/base implementation",
            "source_sha256": hashes, "prompt_source_fingerprint": fingerprint(hashes)}


def _legacy_observation(row: dict) -> dict:
    """Preserve the old identity without authenticating old invocation settings."""
    result = dict(row)
    if result.get("score") is not None or result.get("excluded_raw_score") is not None:
        result.update(configuration_provenance="legacy_configuration_unverified",
                      requested_judge_configuration=None, metric_identity=None,
                      configuration_note=("Replayed by the original model/server/version/sample-bound policy-1 identity. "
                                          "Historical invocation settings were not logged; current settings do not verify them."))
    else:
        result["configuration_provenance"] = "not_judged"
    return result


def is_claim_free_refusal(response: str) -> bool:
    """Recognize only whole-response refusals, never explanatory assertions."""
    normalized = response.strip().replace("\u2019", "'").rstrip(".!?").strip().casefold()
    return normalized in {"i don't know", "i do not know", "en tiedä"}


def metric_eligibility(record: dict, name: str) -> tuple[bool, str | None]:
    """Keep inapplicable, failed and measured scores distinct."""
    if not record.get("response"):
        return False, "No successful generated answer"
    contexts = record.get("retrieved_contexts") or []
    if name == "faithfulness":
        if is_claim_free_refusal(record["response"]):
            return False, "Exact claim-free refusal has no scientific factual claims to ground; evaluate abstention and answerability separately"
        if record.get("context_provenance") != "generation_response":
            return False, "Actual generation contexts unavailable; independent retrieval is not evidence of grounding"
        if not contexts:
            return False, "No generation contexts returned"
    elif name in ("factual_correctness", "context_precision", "context_recall"):
        if not record.get("answerable", True) or not record.get("reference"):
            return False, "No applicable source-grounded reference (unanswerable or reference-free case)"
        if name.startswith("context_") and not contexts:
            return False, "No retrieved contexts returned"
    return True, None


def _metric_summary(rows: list[dict]) -> dict:
    values = [row["score"] for row in rows if row.get("status") == "ok"]
    excluded_raw = [row["excluded_raw_score"] for row in rows
                    if isinstance(row.get("excluded_raw_score"), (int, float))
                    and math.isfinite(row["excluded_raw_score"])]
    result = {
        "mean": statistics.mean(values) if values else None,
        "valid_count": len(values),
        "failed_count": sum(row.get("status") == "error" for row in rows),
        "skipped_count": sum(row.get("status") == "skipped" for row in rows),
        "undefined_count": sum(row.get("status") == "undefined" for row in rows),
        "total_count": len(rows),
    }
    if excluded_raw:
        result.update(excluded_raw_count=len(excluded_raw),
                      including_excluded_raw_mean=statistics.mean(values + excluded_raw),
                      including_excluded_raw_count=len(values) + len(excluded_raw))
    if values:
        result.update(min=min(values), max=max(values), median=statistics.median(values))
        # Descriptive intervals for this fixed set, not population confidence.
        rng = random.Random(2026)
        means = sorted(statistics.mean(rng.choices(values, k=len(values))) for _ in range(2000))
        result["bootstrap_mean_interval_95"] = [means[49], means[1949]]
    return result


def summarize_scores(rows: list[dict]) -> tuple[dict, dict]:
    metrics = {name: _metric_summary([row for row in rows if row["metric"] == name])
               for name in METRIC_NAMES}
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        groups[row["question_type"]].append(row)
    by_type = {group: {name: _metric_summary([row for row in items if row["metric"] == name])
                       for name in METRIC_NAMES}
               for group, items in sorted(groups.items())}
    return metrics, by_type


def _make_judge(settings: Any, cache_dir: Path, output_dir: Path):
    """Persist both LangChain generation cache and a readable judge audit trail."""
    from diskcache import Cache
    from langchain_core.caches import BaseCache
    from langchain_openai import ChatOpenAI
    from ragas.llms import LangchainLLMWrapper
    from ragas.run_config import RunConfig

    requested = _judge_configuration(settings)
    store = Cache(str(cache_dir))
    lock = threading.Lock()
    audit_path = output_dir / "judge_outputs.jsonl"
    secrets = settings.secret_values()
    judge_profile = fingerprint({"policy": 2, "judge_configuration": requested,
                                 "server": fingerprint(settings.judge_base_url)})

    def generation_key(prompt, llm_string):
        # Separate recorded-configuration entries from historical generations.
        return fingerprint({"policy": 2, "judge_profile": judge_profile,
                            "prompt": prompt, "model": llm_string})

    class PersistentJudgeCache(BaseCache):
        def lookup(self, prompt, llm_string):
            cached = store.get(generation_key(prompt, llm_string))
            if cached is None:
                return None
            unfinished = {"length", "max_tokens", "max_completion_tokens", "token_limit",
                          "content_filter", "safety", "recitation", "incomplete",
                          "failed", "error", "cancelled", "canceled"}
            for generation in cached:
                message = getattr(generation, "message", None)
                metadata = (getattr(generation, "generation_info", None),
                            getattr(message, "response_metadata", None))
                for values in metadata:
                    if not isinstance(values, dict):
                        continue
                    for field in ("finish_reason", "normalized_finish_reason", "stop_reason", "status"):
                        reason = values.get(field)
                        if isinstance(reason, str) and reason.casefold().replace("-", "_") in unfinished:
                            # Retry unfinished generations without deleting the raw attempt.
                            return None
            return cached

        def update(self, prompt, llm_string, return_val):
            key = generation_key(prompt, llm_string)
            store.set(key, return_val)
            row = {"cache_key": key, "model": settings.judge_model,
                   "recorded_at": datetime.now(timezone.utc).isoformat(),
                   "configuration_provenance": "requested_configuration_recorded",
                   "cache_policy": 2, "judge_profile_fingerprint": judge_profile,
                   "requested_judge_configuration": requested,
                   "prompt_fingerprint": fingerprint(prompt),
                   "prompt": prompt,
                   "generations": [generation.model_dump(mode="json") for generation in return_val]}
            encoded = json.dumps(redact(row, secrets), ensure_ascii=False, allow_nan=False) + "\n"
            with lock:
                with audit_path.open("a", encoding="utf-8") as stream:
                    stream.write(encoded)

        def clear(self, **kwargs):
            store.clear()

        async def alookup(self, prompt, llm_string):
            return self.lookup(prompt, llm_string)

        async def aupdate(self, prompt, llm_string, return_val):
            self.update(prompt, llm_string, return_val)

        async def aclear(self, **kwargs):
            self.clear(**kwargs)

    judge = ChatOpenAI(
        model=settings.judge_model, base_url=settings.judge_base_url,
        api_key=settings.judge_api_key, temperature=requested["temperature"],
        max_tokens=requested["max_completion_tokens"], n=requested["n"],
        use_responses_api=requested["use_responses_api"],
        timeout=requested["timeout_s"], max_retries=requested["client_max_retries"],
        cache=PersistentJudgeCache(),
    )
    # Prevent the legacy wrapper from overriding temperature with 0.01.
    wrapped = LangchainLLMWrapper(judge, bypass_temperature=requested["wrapper_bypass_temperature"],
                                 bypass_n=requested["wrapper_bypass_n"], run_config=RunConfig(
        max_workers=requested["ragas_run_config"]["max_workers"],
        timeout=requested["ragas_run_config"]["timeout_s"],
        max_retries=requested["ragas_run_config"]["max_retries"]))
    return wrapped, store


def evaluate_dataset(records: list[dict], output_dir: Path, settings: Any, *,
                     max_workers: int = 4, limit: int | None = None,
                     retry_failed: bool = False, reuse_legacy_cache: bool = True) -> dict:
    """Score eligible case/metric pairs and checkpoint each result.
    
    New cache identities bind the sample, judge settings and metric/prompt sources.
    Historical entries keep unverified settings; errors require ``retry_failed``.
    Completed cache hits avoid new judge calls."""
    if max_workers not in (1, 2, 3, 4):
        raise ValueError("Ragas parallelism must be between one and four")
    if limit is not None and limit < 1:
        raise ValueError("Evaluation limit must be positive")
    if not settings.judge_model:
        raise ValueError("Resolve a real Lehmus judge model ID before evaluating; run 'literature-eval models'")
    requested_configuration = _judge_configuration(settings)
    output_dir = Path(output_dir)
    from .models import LEGACY_JUDGE_NAMES, validate_judge_output
    validate_judge_output(output_dir, settings.judge_model)
    output_dir.mkdir(parents=True, exist_ok=True)
    selected = records[:limit] if limit else records
    os.environ.setdefault("RAGAS_DO_NOT_TRACK", "true")
    os.environ.setdefault("RAGAS_DEBUG", "false")
    ragas_version = version("ragas")
    model = settings.judge_model
    metric_identities = {name: _metric_identity(name, ragas_version) for name in METRIC_NAMES}
    server_id = fingerprint(settings.judge_base_url)
    checkpoint = output_dir / "metric_scores.jsonl"
    existing = {row["cache_key"]: row for row in read_jsonl(checkpoint)}
    current: list[dict] = []
    jobs: list[tuple[dict, dict]] = []
    for record in selected:
        for name in METRIC_NAMES:
            sample_identity = {k: record.get(k) for k in (
                "id", "user_input", "response", "retrieved_contexts", "reference",
                "answerable", "context_provenance")}
            common_identity = {"ragas": ragas_version, "model": model,
                               "server": server_id, "metric": name, "sample": sample_identity}
            legacy_key = fingerprint({"policy": 1, **common_identity})
            key = fingerprint({"policy": 2, **common_identity,
                               "judge_configuration": requested_configuration,
                               "metric_identity": metric_identities[name]})
            cached = existing.get(key)
            legacy_cached = existing.get(legacy_key) if reuse_legacy_cache else None
            base = {"id": record["id"], "question_type": record.get("question_type", "unspecified"),
                    "metric": name, "model": model, "ragas_version": ragas_version,
                    "cache_key": key, "score": None,
                    "cache_policy": 2,
                    "configuration_provenance": "requested_configuration_recorded",
                    "requested_judge_configuration": requested_configuration,
                    "metric_identity": metric_identities[name],
                    "context_provenance": record.get("context_provenance")}
            eligible, reason = metric_eligibility(record, name)
            if not eligible:
                base.update(status="skipped", reason=reason)
                cached_excluded = cached or existing.get(legacy_key, {})
                historical_raw = existing.get(legacy_key, {}).get("excluded_raw_score")
                if (legacy_cached or historical_raw is not None) and not cached:
                    # Preserve unverified legacy identities for historical refusal scores.
                    base.update(cache_key=legacy_key, cache_policy=1,
                                requested_judge_configuration=None, metric_identity=None)
                base["configuration_provenance"] = "not_judged"
                # Keep the original refusal score when reclassifying applicability.
                if name == "faithfulness" and is_claim_free_refusal(record.get("response", "")):
                    original_score = cached_excluded.get("excluded_raw_score", cached_excluded.get("score"))
                    if original_score is not None:
                        base.update(excluded_raw_score=original_score,
                                    excluded_raw_status=cached_excluded.get("excluded_raw_status", cached_excluded.get("status")),
                                    excluded_raw_recorded_at=cached_excluded.get("excluded_raw_recorded_at", cached_excluded.get("recorded_at")))
                        if cached_excluded.get("configuration_provenance") == "legacy_configuration_unverified" or cached_excluded.get("cache_policy", 1) == 1:
                            base["configuration_provenance"] = "legacy_configuration_unverified"
                current.append(base)
                continue
            if cached and (cached.get("status") == "ok" or not retry_failed):
                current.append(cached)
            elif legacy_cached and (legacy_cached.get("status") == "ok" or not retry_failed):
                historical = _legacy_observation(legacy_cached)
                historical["cache_policy"] = 1
                current.append(historical)
            else:
                jobs.append((record, base))

    def persist_progress():
        all_rows = dict(existing)
        all_rows.update({row["cache_key"]: row for row in current})
        write_jsonl(checkpoint, list(all_rows.values()))

    persist_progress()
    fatal_error = None
    if jobs:
        if not settings.judge_base_url or not settings.judge_api_key:
            fatal_error = "Set JUDGE_BASE_URL and JUDGE_API_KEY to run the selected Ragas metrics"
            for _, base in jobs:
                current.append(dict(base, status="error", error=fatal_error))
        else:
            judge, store = _make_judge(settings, output_dir.parent / ".cache" / "ragas_judge", output_dir)
            try:
                from ragas import SingleTurnSample
                from ragas.metrics import (Faithfulness, FactualCorrectness,
                                           LLMContextPrecisionWithReference, LLMContextRecall)
                constructors = {"faithfulness": Faithfulness,
                                "factual_correctness": FactualCorrectness,
                                "context_precision": LLMContextPrecisionWithReference,
                                "context_recall": LLMContextRecall}

                async def run_all():
                    semaphore = asyncio.Semaphore(max_workers)

                    async def one(record, base):
                        async with semaphore:
                            sample = SingleTurnSample(
                                user_input=record["user_input"], response=record["response"],
                                retrieved_contexts=record.get("retrieved_contexts") or [],
                                reference=record.get("reference"))
                            metric = constructors[base["metric"]](
                                llm=judge, **base["metric_identity"]["parameters"])
                            started = datetime.now(timezone.utc)
                            try:
                                score = float(await metric.single_turn_ascore(
                                    sample, timeout=requested_configuration["metric_timeout_s"]))
                                if math.isfinite(score):
                                    result = dict(base, status="ok", score=score)
                                else:
                                    result = dict(base, status="undefined", reason=(
                                        "Ragas returned a nonfinite value (for example, an empty claim denominator); no score was imputed"))
                            except Exception as exc:
                                result = dict(base, status="error", error=redact(
                                    f"{type(exc).__name__}: {exc}", settings.secret_values()))
                            result["recorded_at"] = datetime.now(timezone.utc).isoformat()
                            result["elapsed_s"] = (datetime.now(timezone.utc) - started).total_seconds()
                            current.append(result)
                            persist_progress()
                            print(f"Ragas {result['id']} {result['metric']}: {result['status']}"
                                  + (f" ({result['score']:.3f})" if result['status'] == 'ok' else ''), flush=True)

                    await asyncio.gather(*(one(record, base) for record, base in jobs))

                asyncio.run(run_all())
            finally:
                store.close()
    persist_progress()
    order = {record["id"]: index for index, record in enumerate(selected)}
    current.sort(key=lambda row: (order[row["id"]], METRIC_NAMES.index(row["metric"])))
    metrics, by_type = summarize_scores(current)
    measured = sum(row["status"] == "ok" for row in current)
    failed = sum(row["status"] == "error" for row in current)
    legacy_measured = sum(row["status"] == "ok" and row.get("configuration_provenance") == "legacy_configuration_unverified"
                          for row in current)
    legacy_excluded = sum(row.get("excluded_raw_score") is not None and row.get("configuration_provenance") == "legacy_configuration_unverified"
                          for row in current)
    verified_measured = sum(row["status"] == "ok" and row.get("configuration_provenance") == "requested_configuration_recorded"
                            for row in current)
    legacy_count = legacy_measured + legacy_excluded
    configuration_status = ("mixed_recorded_and_legacy_unverified" if legacy_count and verified_measured
                            else "legacy_configuration_unverified" if legacy_count
                            else "requested_configuration_recorded" if verified_measured
                            else "no_measured_observations")
    configuration_warnings = ([
        "Historical policy-1 measurements did not record invocation settings or prompt identities. "
        "Their scores and original cache identities are preserved, but temperature and token limits are unverified. "
        "Configured current settings must not be interpreted as settings proven for these historical measurements."
    ] if legacy_count else [])
    result = {
        "status": ("complete" if not failed and selected and len(selected) == len(records)
                   else "partial" if measured else "unavailable"),
        "ragas_version": ragas_version, "judge_model": model,
        "judge_model_name": (getattr(settings, "resolved_judge_model_name", None)
                             or LEGACY_JUDGE_NAMES.get(model, model)),
        "judge_temperature": None if legacy_count or not verified_measured else requested_configuration["temperature"],
        "judge_max_completion_tokens": None if legacy_count or not verified_measured else requested_configuration["max_completion_tokens"],
        "configured_judge_temperature": requested_configuration["temperature"],
        "configured_judge_max_completion_tokens": requested_configuration["max_completion_tokens"],
        "configured_judge_configuration": requested_configuration,
        "judge_configuration_status": configuration_status,
        "legacy_measured_metric_observations": legacy_measured,
        "legacy_excluded_raw_observations": legacy_excluded,
        "legacy_configuration_unverified_observations": legacy_count,
        "recorded_configuration_metric_observations": verified_measured,
        "reuse_legacy_cache": reuse_legacy_cache,
        "configuration_warnings": configuration_warnings,
        "max_workers": max_workers, "selected_cases": len(selected),
        "available_cases": len(records), "measured_metric_observations": measured,
        "failed_metric_observations": failed,
        "undefined_metric_observations": sum(row["status"] == "undefined" for row in current),
        "metrics": metrics, "by_type": by_type,
        "metric_policy": METRIC_POLICY,
        "errors": [fatal_error] if fatal_error else [],
        "scores": current,
        "limitations": [
            "A model judge can be wrong; scores are not human-validated and do not establish production safety.",
            "Reference answers are finite annotations, not exhaustive accounts of all valid responses.",
            "One judge model and one generated answer per question do not estimate judge or generation variance; historical invocation settings may be unverified.",
            "Fixed-seed bootstrap intervals describe the observed convenience sample; they are not population confidence intervals.",
            "Unanswerable and adversarial behavior is reported separately; reference-based metrics exclude unanswerable questions.",
            "An explicit post-collection applicability audit excludes exact claim-free refusals from faithfulness; any original raw scores remain in excluded_raw_score and answerable refusals still count in factual correctness.",
            "Context metrics use independently retrieved contexts only as labelled retrieval diagnostics when generation contexts are unavailable.",
        ],
    }
    write_json(output_dir / "evaluation.json", result)
    return result
