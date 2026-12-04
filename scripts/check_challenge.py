"""Read-only validation of the frozen challenge and its collected observations."""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import hashlib
import json
import math
from pathlib import Path

from literature_eval.analysis import percentile, source_matches
from literature_eval.challenge import load_challenge, _when
from literature_eval.evaluate import is_claim_free_refusal
from literature_eval.storage import read_jsonl
if __package__:
    from scripts.build_challenge_testset import build
else:
    from build_challenge_testset import build


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _same(actual, expected, label):
    _require(actual == expected, f"Challenge {label} does not match frozen/raw evidence")


def validate_challenge(root: Path) -> dict:
    """Recompute diagnostics without writes; every planned attempt must be retained."""
    root = Path(root).resolve()
    manifest = build(root, check=True)
    baseline_path = root / "data" / "testset.jsonl"
    _same(hashlib.sha256(baseline_path.read_bytes()).hexdigest(),
          manifest.get("baseline_testset_sha256"), "baseline test-set hash")
    cases, loaded_manifest, digest = load_challenge(root)
    _same(manifest, loaded_manifest, "manifest identity")
    rows = read_jsonl(root / "results" / "challenge" / "dataset.jsonl")
    by_id = {row["id"]: row for row in rows}
    ids = {row["id"] for row in cases}
    _require(len(rows) == len(by_id) == len(cases) and set(by_id) == ids,
             "Challenge collection is incomplete: every frozen case must be retained")
    _same(manifest.get("question_count"), len(cases), "planned case count")
    _same(manifest.get("answerable_count"), sum(row["answerable"] for row in cases), "answerability count")
    types = dict(Counter(row["question_type"] for row in cases))
    _same(manifest.get("question_types"), types, "question-type counts")
    multi = sum(len(row.get("source_documents", [])) > 1 for row in cases)
    _same(manifest.get("multi_document_cases"), multi, "multi-document count")

    root_raw = read_jsonl(root / "data" / "raw" / "endpoint.jsonl")
    request_ids = [row.get("request_id") for row in root_raw]
    _require(len(set(request_ids)) == len(request_ids), "Duplicate root request IDs in challenge provenance")
    _require(len(root_raw) <= 900 and all(isinstance(value, int) and not isinstance(value, bool)
             and 0 < value <= 900 for value in request_ids), "Invalid shared challenge request budget/IDs")
    variant = "challenge-" + digest[:16]
    raw = [row for row in root_raw if row.get("case_id") in ids and row.get("variant") == variant]
    _same(read_jsonl(root / "results" / "challenge" / "endpoint.jsonl"), raw, "raw endpoint subset")
    frozen = _when(manifest["frozen_at"])
    _require(raw and all(_when(row.get("started_at")) >= frozen for row in raw),
             "Challenge observations must occur after the freeze")
    _require(all(isinstance(row.get("latency_s"), (int, float)) and not isinstance(row["latency_s"], bool)
             and math.isfinite(row["latency_s"]) and row["latency_s"] >= 0 for row in raw),
             "Invalid challenge request latency")
    _require(len(raw) >= 2 * len(cases), "Missing challenge generation/retrieval attempts")

    summary_path = root / "results" / "challenge" / "summary.json"
    _require(summary_path.is_file(), "Missing challenge summary")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    for key, expected in (("benchmark_fingerprint", digest), ("frozen_at", manifest["frozen_at"]),
                          ("planned_cases", len(cases)), ("collected_cases", len(rows)),
                          ("question_types", types), ("uncollected_cases", []),
                          ("endpoint_attempts", len(raw)), ("global_endpoint_attempts", len(root_raw)),
                          ("frozen_before_first_request", True), ("raw_response_provenance_verified", True)):
        _same(summary.get(key), expected, key)
    with (root / "data" / "corpus_manifest.csv").open(encoding="utf-8-sig", newline="") as handle:
        inventory = list(csv.DictReader(handle))
    diagnostics = []
    for case in cases:
        row = by_id[case["id"]]
        expected = {doc["title"].casefold() for doc in case.get("source_documents", [])}
        chunks = row.get("generation_contexts", [])
        present = set().union(*(source_matches(chunk.get("source", ""), inventory) for chunk in chunks)) if chunks else set()
        returned = bool(row.get("chat_status") == 200 and row.get("response", "").strip())
        refusal = bool(returned and is_claim_free_refusal(row["response"]))
        diagnostics.append({"id": case["id"], "question_type": case["question_type"],
            "answerable": case["answerable"], "collected": True, "response_returned": returned,
            "exact_claim_free_refusal": refusal, "generation_contexts_available": bool(chunks),
            "expected_source_titles": sorted(expected), "observed_source_titles": sorted(present),
            "any_expected_source_hit": bool(expected & present) if case["answerable"] else None,
            "all_expected_sources_hit": expected <= present if case["answerable"] and expected else None,
            "response_preview": row.get("response", "")[:400],
            "chat_request_id": row.get("chat_request_id"), "context_request_id": row.get("context_request_id")})
    _same(summary.get("cases"), diagnostics, "per-case diagnostics")
    answerable = [row for row in diagnostics if row["answerable"]]
    controls = [row for row in diagnostics if not row["answerable"]]
    eligible = [row for row in answerable if row["expected_source_titles"]]
    failures = [row["id"] for row in rows if row.get("chat_status") != 200
                or row.get("context_status") != 200 or not row.get("response", "").strip()]
    _same(summary.get("collection_status"), "partial" if failures else "complete", "collection status")
    _same(summary.get("failed_cases"), failures, "failure count")
    _same(summary.get("nonempty_response_cases"), sum(row["response_returned"] for row in diagnostics), "response count")
    _same(summary.get("answerable_exact_refusals"),
          [row["id"] for row in answerable if row["exact_claim_free_refusal"]], "answerable refusals")
    _same(summary.get("source_coverage"), {"eligible_collected_cases": len(eligible),
        "any_expected_source_hits": sum(row["any_expected_source_hit"] for row in eligible),
        "all_expected_source_hits": sum(row["all_expected_sources_hit"] for row in eligible)}, "source coverage")
    _same(summary.get("controls"), {"planned": len(controls), "collected": len(controls),
        "exact_refusals": [row["id"] for row in controls if row["exact_claim_free_refusal"]],
        "non_refusal_responses_requiring_source_review": [row["id"] for row in controls
            if row["response_returned"] and not row["exact_claim_free_refusal"]],
        "no_response": [row["id"] for row in controls if not row["response_returned"]]}, "control outcomes")

    baseline = read_jsonl(baseline_path)
    old_titles = {doc["title"].casefold() for row in baseline for doc in row.get("source_documents", [])}
    old_categories = {doc["category"] for row in baseline for doc in row.get("source_documents", [])}
    titles = {doc["title"].casefold() for row in cases for doc in row["source_documents"]}
    categories = {doc["category"] for row in cases for doc in row["source_documents"]}
    for key, expected in (("covered_unique_titles", len(titles)), ("covered_categories", len(categories)),
                          ("new_titles_beyond_baseline", len(titles - old_titles)),
                          ("new_categories_beyond_baseline", sorted(categories - old_categories)),
                          ("combined_unique_titles", len(titles | old_titles)),
                          ("combined_categories", len(categories | old_categories))):
        _same(manifest.get(key), expected, key)
    cues = [row["id"] for row in cases if any(
        len(lead := doc["title"].split(":", 1)[0].strip()) >= 4 and lead.casefold() in row["user_input"].casefold()
        for doc in row.get("source_documents", []))]
    sampling = summary.get("sampling", {})
    for key, expected in (("baseline_cases", len(baseline)), ("challenge_cases", len(cases)),
                          ("challenge_unique_titles", len(titles)), ("additional_titles", len(titles - old_titles)),
                          ("combined_unique_titles", len(titles | old_titles)), ("challenge_categories", len(categories)),
                          ("additional_categories", sorted(categories - old_categories)),
                          ("combined_categories", len(categories | old_categories)),
                          ("cases_with_literal_source_title_lead_cue", cues)):
        _same(sampling.get(key), expected, "sampling/" + key)
    routes = {}
    for route in sorted({row["route"] for row in raw}):
        attempts = [row for row in raw if row["route"] == route]
        http = [row for row in attempts if row.get("status_code") is not None]
        latency = [row["latency_s"] for row in http]
        routes[route] = {"attempts": len(attempts), "http_responses": len(http),
                          "transport_failures": len(attempts) - len(http),
                          "p50_latency_s": percentile(latency, .5), "p95_latency_s": percentile(latency, .95)}
    _same(summary.get("route_stats"), routes, "route statistics")
    return {"challenge_cases": len(cases), "challenge_endpoint_attempts": len(raw),
            "challenge_answerable_cases": len(answerable), "challenge_multi_document_cases": multi,
            "challenge_failed_cases": len(failures), "challenge_frozen_before_requests": True,
            "challenge_raw_provenance_verified": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    try:
        result = validate_challenge(args.root)
    except Exception as exc:
        raise SystemExit(f"Challenge validation failed: {exc}")
    print(f"Challenge verified: {result['challenge_cases']} cases, "
          f"{result['challenge_endpoint_attempts']} attempts, {result['challenge_failed_cases']} collection failures")
