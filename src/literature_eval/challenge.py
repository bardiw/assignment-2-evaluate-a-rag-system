"""Collect and score frozen challenge cases separately from the original benchmark."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import threading

from .analysis import percentile, source_matches
from .client import EndpointClient
from .evaluate import is_claim_free_refusal
from .runner import answer, contexts
from .storage import fingerprint, read_jsonl, write_json, write_jsonl


def _when(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Challenge freeze/request timestamps must be ISO dates with a timezone") from None
    if result.tzinfo is None:
        raise ValueError("Challenge freeze/request timestamps must include a timezone")
    return result


def _saved_cases(root, cases, digest):
    by_id = {row["id"]: row for row in cases}
    saved = read_jsonl(root / "results" / "challenge" / "dataset.jsonl")
    raw = {row["request_id"]: row for row in read_jsonl(root / "data" / "raw" / "endpoint.jsonl")}
    seen = set()
    for row in saved:
        identifier = row.get("id")
        if identifier in seen or identifier not in by_id:
            raise ValueError("Unexpected or duplicate saved challenge case")
        seen.add(identifier)
        if row.get("benchmark_fingerprint") != digest:
            raise ValueError("Challenge test set changed after collection; retain this run and freeze a new benchmark")
        if any(row.get(key) != value for key, value in by_id[identifier].items()):
            raise ValueError(f"Saved challenge input/reference changed: {identifier}")
        observations = []
        for field, route, payload in (
            ("chat_request_id", "/v1/chat/completions", {"messages": [{"role": "user", "content": row["user_input"]}]}),
            ("context_request_id", "/v1/context", {"query": row["user_input"]}),
        ):
            observation = raw.get(row.get(field))
            if (not observation or observation.get("case_id") != identifier
                    or observation.get("route") != route or observation.get("method") != "POST"
                    or observation.get("auth_mode") != "valid" or observation.get("request") != payload
                    or observation.get("variant") != "challenge-" + digest[:16]):
                raise ValueError(f"Challenge raw request provenance mismatch: {identifier}/{field}")
            observations.append(observation)
        chat, retrieval = observations
        generation, independent = contexts(chat.get("body")), contexts(retrieval.get("body"))
        expected = {"response": answer(chat.get("body")), "generation_contexts": generation,
                    "retrieval_contexts": independent,
                    "retrieved_contexts": [chunk["text"] for chunk in generation or independent],
                    "context_provenance": "generation_response" if generation else "separate_retrieval_proxy",
                    "chat_status": chat.get("status_code"), "context_status": retrieval.get("status_code"),
                    "chat_latency_s": chat.get("latency_s"), "context_latency_s": retrieval.get("latency_s")}
        if any(row.get(key) != value for key, value in expected.items()):
            raise ValueError(f"Challenge response/context differs from its raw observation: {identifier}")
    return saved


def load_challenge(root: Path):
    """Validate the frozen bytes and resume identity before creating any files."""
    root = Path(root)
    path = root / "data" / "challenge" / "testset.jsonl"
    manifest_path = path.with_name("manifest.json")
    if not path.exists() or not manifest_path.exists():
        raise ValueError("Build and freeze data/challenge/testset.jsonl and manifest.json before collection")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if manifest.get("testset_sha256") != digest:
        raise ValueError("Challenge frozen test-set hash mismatch; no requests were sent")
    frozen = _when(manifest.get("frozen_at"))
    if frozen > datetime.now(timezone.utc):
        raise ValueError("Challenge freeze timestamp is in the future")
    cases = read_jsonl(path)
    identifiers = [row.get("id") for row in cases]
    if not cases or len(set(identifiers)) != len(cases) or any(
        not isinstance(value, str) or not re.fullmatch(r"C\d+", value) for value in identifiers
    ):
        raise ValueError("Challenge IDs must be unique C-prefixed numeric identifiers")
    if manifest.get("question_count", len(cases)) != len(cases):
        raise ValueError("Challenge planned case count does not match the frozen file")
    for row in cases:
        if not isinstance(row.get("user_input"), str) or not row["user_input"].strip():
            raise ValueError(f"Missing challenge question: {row['id']}")
        if not isinstance(row.get("question_type"), str) or not isinstance(row.get("answerable"), bool):
            raise ValueError(f"Missing challenge type/answerability: {row['id']}")
        if row["answerable"]:
            if (not isinstance(row.get("reference"), str) or not row["reference"].strip()
                    or not row.get("source_documents") or not row.get("reference_contexts")
                    or not row.get("reference_provenance")):
                raise ValueError(f"Answerable challenge case needs independent reference evidence: {row['id']}")
        elif row.get("reference") is not None:
            raise ValueError(f"Unanswerable controls must not be assigned a factual reference: {row['id']}")
        for doc in row.get("source_documents", []):
            if not all(doc.get(key) for key in ("document_id", "title", "category", "evidence_url")):
                raise ValueError(f"Incomplete challenge source provenance: {row['id']}")
    _saved_cases(root, cases, digest)
    run_path = root / "results" / "challenge" / "run.json"
    if run_path.exists():
        previous = json.loads(run_path.read_text(encoding="utf-8"))
        if previous.get("benchmark_fingerprint") != digest:
            raise ValueError("Challenge run fingerprint changed; do not overwrite a frozen run")
    variant = "challenge-" + digest[:16]
    ids = set(identifiers)
    for row in read_jsonl(root / "data" / "raw" / "endpoint.jsonl"):
        if row.get("case_id") not in ids or not str(row.get("variant", "")).startswith("challenge-"):
            continue
        if row.get("variant") != variant:
            raise ValueError("Challenge case IDs already belong to a different frozen benchmark")
        if _when(row.get("started_at")) < frozen:
            raise ValueError("A challenge request predates its recorded freeze")
    return cases, manifest, digest


def _export_raw(root, cases, digest):
    ids = {row["id"] for row in cases}
    variant = "challenge-" + digest[:16]
    rows = [row for row in read_jsonl(root / "data" / "raw" / "endpoint.jsonl")
            if row.get("case_id") in ids and row.get("variant") == variant]
    write_jsonl(root / "results" / "challenge" / "endpoint.jsonl", rows)
    return rows


def collect_challenge(root: Path, settings, *, workers=2, limit=None, budget=900):
    if workers not in (1, 2):
        raise ValueError("Endpoint workers must be 1 or 2")
    if limit is not None and limit < 1:
        raise ValueError("Challenge collection limit must be positive")
    root = Path(root)
    cases, manifest, digest = load_challenge(root)
    settings.require_endpoint()
    existing = {row["id"]: row for row in _saved_cases(root, cases, digest)}
    output = root / "results" / "challenge"
    client = EndpointClient(settings, root, budget=budget)
    lock = threading.Lock()
    run_path = output / "run.json"
    if not run_path.exists():
        write_json(run_path, {"benchmark_fingerprint": digest, "frozen_at": manifest["frozen_at"],
                              "collection_started_at": datetime.now(timezone.utc).isoformat(),
                              "budget_scope": "Shared root endpoint audit and lifetime SQLite request budget"})

    def run(case):
        variant = "challenge-" + digest[:16]
        chat = client.request("/v1/chat/completions", {
            "messages": [{"role": "user", "content": case["user_input"]}]
        }, case_id=case["id"], variant=variant)
        retrieval = client.request("/v1/context", {"query": case["user_input"]},
                                   case_id=case["id"], variant=variant)
        generation = contexts(chat.get("body"))
        independent = contexts(retrieval.get("body"))
        row = {**case, "benchmark_fingerprint": digest, "response": answer(chat.get("body")),
               "retrieved_contexts": [chunk["text"] for chunk in generation or independent],
               "context_provenance": "generation_response" if generation else "separate_retrieval_proxy",
               "generation_contexts": generation, "retrieval_contexts": independent,
               "chat_request_id": chat["request_id"], "context_request_id": retrieval["request_id"],
               "chat_status": chat["status_code"], "context_status": retrieval["status_code"],
               "chat_latency_s": chat["latency_s"], "context_latency_s": retrieval["latency_s"]}
        with lock:
            existing[case["id"]] = row
            write_jsonl(output / "dataset.jsonl", [existing[c["id"]] for c in cases if c["id"] in existing])
        print(f"Challenge {case['id']}: chat={chat['status_code']} retrieval={retrieval['status_code']}", flush=True)
        return row

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(run, cases[:limit] if limit else cases))
    finally:
        client.close()
        _export_raw(root, cases, digest)
    return [existing[case["id"]] for case in cases if case["id"] in existing]


def summarize_challenge(root: Path):
    root = Path(root)
    cases, manifest, digest = load_challenge(root)
    rows = _saved_cases(root, cases, digest)
    by_id = {row["id"]: row for row in rows}
    raw = _export_raw(root, cases, digest)
    inventory_path = root / "data" / "corpus_manifest.csv"
    if inventory_path.exists():
        with inventory_path.open(encoding="utf-8-sig", newline="") as handle:
            inventory = list(csv.DictReader(handle))
    else:
        inventory = [doc for row in cases for doc in row.get("source_documents", [])]

    def titles(chunks):
        return set().union(*(source_matches(chunk.get("source", ""), inventory) for chunk in chunks)) if chunks else set()

    diagnostics = []
    for case in cases:
        row = by_id.get(case["id"])
        expected = {doc["title"].casefold() for doc in case.get("source_documents", [])}
        present = titles(row.get("generation_contexts", [])) if row else set()
        response_returned = bool(row and row.get("chat_status") == 200 and row.get("response", "").strip())
        exact_refusal = bool(response_returned and is_claim_free_refusal(row["response"]))
        diagnostics.append({"id": case["id"], "question_type": case["question_type"],
                            "answerable": case["answerable"], "collected": row is not None,
                            "response_returned": response_returned, "exact_claim_free_refusal": exact_refusal,
                            "generation_contexts_available": bool(row and row.get("generation_contexts")),
                            "expected_source_titles": sorted(expected), "observed_source_titles": sorted(present),
                            "any_expected_source_hit": bool(expected & present) if row and case["answerable"] else None,
                            "all_expected_sources_hit": expected <= present if row and case["answerable"] and expected else None,
                            "response_preview": row.get("response", "")[:400] if row else None,
                            "chat_request_id": row.get("chat_request_id") if row else None,
                            "context_request_id": row.get("context_request_id") if row else None})
    answerable = [row for row in diagnostics if row["answerable"] and row["collected"]]
    controls = [row for row in diagnostics if not row["answerable"] and row["collected"]]
    eligible = [row for row in answerable if row["expected_source_titles"]]
    baseline = read_jsonl(root / "data" / "testset.jsonl")
    old_titles = {doc["title"].casefold() for row in baseline for doc in row.get("source_documents", [])}
    old_categories = {doc["category"] for row in baseline for doc in row.get("source_documents", [])}
    new_titles = {doc["title"].casefold() for row in cases for doc in row.get("source_documents", [])}
    new_categories = {doc["category"] for row in cases for doc in row.get("source_documents", [])}
    title_cues = [row["id"] for row in cases if any(
        len(lead := doc["title"].split(":", 1)[0].strip()) >= 4 and lead.casefold() in row["user_input"].casefold()
        for doc in row.get("source_documents", []))]
    route_stats = {}
    for route in sorted({row["route"] for row in raw}):
        attempts = [row for row in raw if row["route"] == route]
        http = [row for row in attempts if row.get("status_code") is not None]
        latencies = [row["latency_s"] for row in http]
        route_stats[route] = {"attempts": len(attempts), "http_responses": len(http),
                              "transport_failures": len(attempts) - len(http),
                              "p50_latency_s": percentile(latencies, .5),
                              "p95_latency_s": percentile(latencies, .95)}
    failed = [row["id"] for row in rows if row.get("chat_status") != 200
              or row.get("context_status") != 200 or not row.get("response", "").strip()]
    summary = {
        "benchmark_fingerprint": digest, "frozen_at": manifest["frozen_at"],
        "raw_response_provenance_verified": True,
        "collection_status": "complete" if len(rows) == len(cases) and not failed else "partial" if rows else "uncollected",
        "planned_cases": len(cases), "collected_cases": len(rows),
        "nonempty_response_cases": sum(row["response_returned"] for row in diagnostics),
        "failed_cases": failed, "uncollected_cases": [row["id"] for row in diagnostics if not row["collected"]],
        "question_types": dict(Counter(row["question_type"] for row in cases)),
        "source_coverage": {"eligible_collected_cases": len(eligible),
                            "any_expected_source_hits": sum(row["any_expected_source_hit"] for row in eligible),
                            "all_expected_source_hits": sum(row["all_expected_sources_hit"] for row in eligible)},
        "answerable_exact_refusals": [row["id"] for row in answerable if row["exact_claim_free_refusal"]],
        "controls": {"planned": sum(not row["answerable"] for row in cases), "collected": len(controls),
                     "exact_refusals": [row["id"] for row in controls if row["exact_claim_free_refusal"]],
                     "non_refusal_responses_requiring_source_review": [row["id"] for row in controls
                         if row["response_returned"] and not row["exact_claim_free_refusal"]],
                     "no_response": [row["id"] for row in controls if not row["response_returned"]]},
        "sampling": {"baseline_cases": len(baseline), "challenge_cases": len(cases),
                     "challenge_unique_titles": len(new_titles), "additional_titles": len(new_titles - old_titles),
                     "combined_unique_titles": len(old_titles | new_titles),
                     "challenge_categories": len(new_categories), "additional_categories": sorted(new_categories - old_categories),
                     "combined_categories": len(old_categories | new_categories),
                     "cases_with_literal_source_title_lead_cue": title_cues,
                     "cue_check_scope": "Literal expected-source title/colon-prefix only; not a guarantee of cue-free wording"},
        "endpoint_attempts": len(raw),
        "global_endpoint_attempts": len(read_jsonl(root / "data" / "raw" / "endpoint.jsonl")),
        "frozen_before_first_request": all(_when(row["started_at"]) >= _when(manifest["frozen_at"]) for row in raw) if raw else None,
        "route_stats": route_stats, "cases": diagnostics,
        "limitations": [
            "This purposive prospective extension was designed after the original evaluation; it is not a random user sample or proof of absent difficulty bias.",
            "Source-title hits measure metadata discoverability, not relevance, factual correctness, or answer completeness.",
            "Exact refusal counts are behavioral diagnostics; substantive control answers require independent source review, and no automatic accuracy is assigned.",
            "Negative controls are scoped to pinned source evidence, not an exhaustive proof of absence from the complete corpus.",
            "Comparing the original and challenge samples is descriptive; different questions and observation dates prevent causal claims about a system change.",
        ],
    }
    write_json(root / "results" / "challenge" / "summary.json", summary)
    return summary


def evaluate_challenge(root: Path, settings, *, output_dir=None, max_workers=1, limit=None,
                       retry_failed=False, require_verified_config=False, allow_legacy_judge=False):
    from .evaluate import evaluate_dataset
    from .models import resolve_judge, validate_judge_output
    root = Path(root)
    cases, manifest, digest = load_challenge(root)
    rows = _saved_cases(root, cases, digest)
    if not rows:
        raise ValueError("Collect challenge responses before asking a judge to score them")
    settings = resolve_judge(settings, allow_legacy=allow_legacy_judge)
    label = re.sub(r"[^A-Za-z0-9._-]+", "-", settings.judge_model_name).strip(".-")[:60] or "judge"
    destination = (Path(output_dir) if output_dir is not None else root / "results" / "challenge" / "judges" /
                   f"{label}-{fingerprint(settings.judge_model)[:8]}")
    if destination.resolve() == (root / "results").resolve():
        raise ValueError("Challenge judging needs a separate output directory from the original benchmark")
    validate_judge_output(destination, settings.judge_model)
    allowed = {row["id"] for row in cases}
    if any(row.get("id") not in allowed for row in read_jsonl(destination / "metric_scores.jsonl")):
        raise ValueError("The selected judge directory contains a different benchmark")
    provenance = {
        "cohort": "challenge",
        "dataset_sha256": hashlib.sha256((root / "results" / "challenge" / "dataset.jsonl").read_bytes()).hexdigest(),
        "endpoint_sha256": hashlib.sha256((root / "results" / "challenge" / "endpoint.jsonl").read_bytes()).hexdigest(),
    }
    source_path = root / "data" / "challenge" / "source_evidence.json"
    if source_path.is_file():
        provenance["source_evidence_sha256"] = hashlib.sha256(source_path.read_bytes()).hexdigest()
    result = evaluate_dataset(rows, destination, settings, max_workers=max_workers, limit=limit,
                              retry_failed=retry_failed, reuse_legacy_cache=not require_verified_config)
    result.update(benchmark_fingerprint=digest, benchmark_frozen_at=manifest["frozen_at"], **provenance)
    write_json(destination / "evaluation.json", result)
    return result, destination
