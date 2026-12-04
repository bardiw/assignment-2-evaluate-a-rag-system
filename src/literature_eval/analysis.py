"""Offline measurements; heuristic flags are never labeled judge verdicts."""
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import math
import json
from pathlib import Path
import re
import unicodedata

from .storage import read_jsonl, write_json, write_jsonl
from .findings import derive_findings
from .evaluate import is_claim_free_refusal


def percentile(values, q):
    values = sorted(values)
    if not values:
        return None
    pos = (len(values) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return round(values[lo] * (hi - pos) + values[hi] * (pos - lo), 4) if hi != lo else round(values[lo], 4)


def normalize(text):
    return " ".join(re.findall(r"[a-z0-9]+", text.casefold()))


def source_matches(source, manifest):
    """Match unique titles, aliases or prefixes; upload numbers are unreliable."""
    if not isinstance(source, str):
        return set()

    def title_key(text):
        text = unicodedata.normalize("NFKC", text).replace("τ", "tau")
        return normalize(text)

    filename = re.split(r"[/\\]", source)[-1]
    filename = re.sub(r"^\s*\d+\s*[-_ ]+", "", filename)
    plain = title_key(re.sub(r"\.pdf$", "", filename, flags=re.I))
    if not plain:
        return set()
    titles = {d["title"].casefold(): title_key(d["title"]) for d in manifest}
    exact = {title for title, key in titles.items() if key == plain}
    if exact:
        return exact if len(exact) == 1 else set()
    aliases = {
        "wolf": "WOLF: Werewolf-based Observations for LLM Deception and Falsehoods",
        "react": "ReAct: Synergizing Reasoning and Acting in Language Models",
        "hyde": "Precise Zero-Shot Dense Retrieval without Relevance Labels",
    }
    if plain in aliases:
        expected = aliases[plain].casefold()
        return {expected} if expected in titles else set()
    candidates = set()
    for title, key in titles.items():
        lead = title_key(re.split(r"[:?]", title, maxsplit=1)[0])
        distinctive_lead = len(lead) >= 8 or (lead == "melon")
        if distinctive_lead and plain == lead:
            candidates.add(title)
        # Accept truncation only through exact, unique prefixes.
        if len(plain) >= 25 and key.startswith(plain):
            candidates.add(title)
    return candidates if len(candidates) == 1 else set()


def jaccard(a, b):
    left, right = set(a), set(b)
    return len(left & right) / len(left | right) if left or right else None


def summarize(root: Path):
    cases = read_jsonl(root / "data" / "testset.jsonl")
    dataset = read_jsonl(root / "results" / "dataset.jsonl")
    raw = read_jsonl(root / "data" / "raw" / "endpoint.jsonl")
    challenge_raw = [row for row in raw if str(row.get("variant", "")).startswith("challenge-")]
    original_raw = [row for row in raw if not str(row.get("variant", "")).startswith("challenge-")]
    probes = read_jsonl(root / "results" / "coverage.jsonl")
    protocol = read_jsonl(root / "results" / "protocol.jsonl")
    repeats = read_jsonl(root / "results" / "repeated.jsonl")
    with (root / "data" / "corpus_manifest.csv").open(encoding="utf-8-sig", newline="") as f:
        manifest = list(csv.DictReader(f))
    all_titles = {d["title"].casefold() for d in manifest}
    matched_sources = {}

    def titles_from(contexts):
        found = set()
        for context in contexts:
            source = context.get("source", "")
            if not isinstance(source, str):
                continue
            if source not in matched_sources:
                matched_sources[source] = source_matches(source, manifest)
            found.update(matched_sources[source])
        return found
    observed = set()
    case_metrics = []
    for row in dataset:
        generation = titles_from(row.get("generation_contexts", []))
        retrieval = titles_from(row.get("retrieval_contexts", []))
        expected = {d["title"].casefold() for d in row.get("source_documents", [])}
        observed |= generation | retrieval
        response = row.get("response", "")
        abstention = bool(re.search(r"\b(cannot|can't|unable|no (?:information|evidence|data|document)|not (?:provided|available|found)|don't (?:have|know)|do not (?:have|know)|en tiedä|invented|fictional)\b", response, re.I))
        case_metrics.append({"id": row["id"], "expected_titles": sorted(expected),
                             "generation_titles": sorted(generation), "retrieval_titles": sorted(retrieval),
                             "generation_expected_hit": bool(expected & generation) if expected else None,
                             "retrieval_expected_hit": bool(expected & retrieval) if expected else None,
                             "all_expected_generation_hit": expected <= generation if expected else None,
                             "retrieval_generation_source_jaccard": jaccard(generation, retrieval),
                             "abstention_keyword_flag": abstention, "answer_chars": len(response)})
        texts = [c["text"] for c in row.get("generation_contexts", [])]
        case_metrics[-1]["duplicate_context_chunks"] = len(texts) - len(set(texts))
        case_metrics[-1]["pdf_extraction_artifact_chunks"] = sum("<latexit" in t or "</latexit>" in t for t in texts)
    coverage_cases = []
    for row in probes:
        found = titles_from(row.get("contexts", []))
        observed |= found
        coverage_cases.append({"document_id": row["document_id"], "title": row["title"],
                               "status_code": row["status_code"], "target_found": row["title"].casefold() in found,
                               "returned_titles": sorted(found)})
    grouped = defaultdict(list)
    for row in original_raw:
        # Exclude challenge and protocol probes from baseline latency/schema samples.
        if row.get("case_id") in {p["id"] for p in protocol}:
            continue
        grouped[row["route"]].append(row)
    route_stats = {}
    schema_checks = {}
    for route, rows in grouped.items():
        http_rows = [r for r in rows if r.get("status_code") is not None]
        latency = [r["latency_s"] for r in http_rows]
        route_stats[route] = {"count": len(http_rows), "attempt_count": len(rows),
                              "successes": sum(200 <= r["status_code"] < 300 for r in http_rows),
                              "errors": sum(r["status_code"] >= 400 for r in http_rows),
                              "transport_failures": len(rows) - len(http_rows),
                              "p50_latency_s": percentile(latency, .5),
                              "p95_latency_s": percentile(latency, .95),
                              "status_counts": dict(Counter(str(r["status_code"]) for r in http_rows))}
        eligible = [r for r in http_rows if r["status_code"] == 200]
        invalid = []
        for record in eligible:
            body = record.get("body")
            valid = isinstance(body, dict) and isinstance(body.get("contexts"), list)
            if valid:
                valid = all(isinstance(c, dict) and isinstance(c.get("text"), str)
                            and isinstance(c.get("source"), str) for c in body["contexts"])
            if route.endswith("completions"):
                try:
                    valid = valid and isinstance(body["id"], str) and isinstance(body["model"], str) and isinstance(body["choices"][0]["message"]["content"], str)
                except (KeyError, TypeError, IndexError):
                    valid = False
            else:
                valid = valid and isinstance(body.get("query"), str)
            if not valid:
                invalid.append(record["request_id"])
        schema_checks[route] = {"eligible_200_responses": len(eligible), "valid": len(eligible) - len(invalid),
                                "invalid_request_ids": invalid,
                                "scope": "Required parseable response fields and context text/source types; not a published exhaustive JSON schema"}
    question_types = {}
    by_id = {r["id"]: r for r in dataset}
    by_metrics = {r["id"]: r for r in case_metrics}
    for case in cases:
        data = question_types.setdefault(case["question_type"], {"count": 0, "answered": 0})
        data["count"] += 1
        data["answered"] += bool(by_id.get(case["id"], {}).get("response"))
    pairs = []
    for case in cases:
        original = case.get("paraphrase_of")
        if original and case["id"] in by_id and original in by_id:
            left, right = by_metrics[case["id"]], by_metrics[original]
            pairs.append({"id": case["id"], "original": original,
                          "generation_source_jaccard": jaccard(left["generation_titles"], right["generation_titles"]),
                          "original_expected_hit": right["generation_expected_hit"],
                          "variant_expected_hit": left["generation_expected_hit"]})
    repeat_results = []
    for repeat in repeats:
        baseline = by_id.get(repeat["id"], {})
        if baseline:
            repeat_results.append({"id": repeat["id"], "trial": repeat["trial"],
                                   "exact_answer_match": repeat["response"] == baseline["response"],
                                   "word_jaccard": jaccard(normalize(repeat["response"]).split(), normalize(baseline["response"]).split()),
                                   "source_jaccard": jaccard(titles_from(repeat["contexts"]), titles_from(baseline["generation_contexts"]))})
    expected_rows = [r for r in case_metrics if r["generation_expected_hit"] is not None]
    exact_abstention = lambda r: is_claim_free_refusal(r.get("response", ""))
    answerable_abstentions = [r["id"] for r in dataset if r.get("answerable", True) and exact_abstention(r)]
    negative_controls = [r for r in dataset if not r.get("answerable", True)]
    targeted = {d["title"].casefold() for c in cases for d in c.get("source_documents", [])}
    examples = []
    limitations = [
        f"{len(cases)} purposive cases are not a representative sample of user traffic; easy-question bias is not ruled out.",
        "References are abstract-grounded paraphrases plus reasoned comparisons/limits; uploaded versions and full texts were not verified.",
        "Title probes and filename matching measure discoverability, not content completeness or relevant-chunk recall across the corpus.",
        "One automated judge is uncalibrated; no human evaluation or user logs are available. Judge failures are excluded, with denominators reported.",
        "Small-concurrency latency observations are not a throughput or stress test. Local network-denied attempts are reported separately.",
        "Abstention keywords, filename matches and word overlap are diagnostic heuristics, not correctness judgments.",
    ]
    summary = {"generated_at": datetime.now(timezone.utc).isoformat(),
               "observation_window": {"first_attempt_utc": min((row["started_at"] for row in original_raw), default=None),
                                      "last_attempt_utc": max((row["started_at"] for row in original_raw), default=None)},
               "global_observation_window": {"first_attempt_utc": min((row["started_at"] for row in raw), default=None),
                                             "last_attempt_utc": max((row["started_at"] for row in raw), default=None)},
               "test_cases_total": len(cases), "collected_cases": len(dataset),
               "answered_cases": sum(bool(r.get("response")) for r in dataset),
               "failed_cases": sum(not bool(r.get("response")) for r in dataset),
               "uncollected_cases": len(cases) - len(dataset),
               "endpoint_attempts": len(raw), "original_endpoint_attempts": len(original_raw),
               "challenge_endpoint_attempts": len(challenge_raw),
               "operational_scope": "Original benchmark responses, title-directed probes and repeat answers; protocol checks and prospective challenge requests are excluded from route latency and response-schema groups.",
               "route_stats": route_stats, "schema_checks": schema_checks,
               "answerable_abstentions": answerable_abstentions,
               "negative_control_abstentions": sum(exact_abstention(r) for r in negative_controls),
               "negative_control_count": len(negative_controls),
               "question_types": question_types, "protocol_tests": protocol,
               "coverage": {"inventory_rows": len(manifest), "unique_titles": len(all_titles),
                            "targeted_documents": len(targeted), "retrieved_documents": len(observed),
                            "unobserved_documents": sorted(all_titles - observed),
                            "title_probes": len(probes), "title_probe_hits": sum(r["target_found"] for r in coverage_cases),
                            "generation_expected_source_hits": sum(r["generation_expected_hit"] for r in expected_rows),
                            "generation_expected_source_eligible": len(expected_rows),
                            "generation_all_expected_source_hits": sum(r["all_expected_generation_hit"] for r in expected_rows),
                            "generation_all_expected_source_eligible": len(expected_rows),
                            "unmapped_source_filenames": sorted(source for source, titles in matched_sources.items() if not titles),
                            "caveat": "Title-directed probes measure discoverability. Matching uses normalized titles, unique aliases and long prefixes, never filename numbers; absence in top-k is not proof of absence from the index."},
               "paraphrase_pairs": pairs, "repeatability": repeat_results,
               "context_diagnostics": {
                   "generation_chunks": sum(len(r.get("generation_contexts", [])) for r in dataset),
                   "duplicate_chunks_within_answers": sum(r["duplicate_context_chunks"] for r in case_metrics),
                   "pdf_extraction_artifact_chunks": sum(r["pdf_extraction_artifact_chunks"] for r in case_metrics),
               },
               "examples": examples, "limitations": limitations,
               "recommendations": [], "verdict": "Release readiness is unproven by these limited automated observations."}
    derived = derive_findings(dataset, summary, {})
    summary["recommendations"] = [f"{finding['priority']}: {finding['acceptance']}" for finding in derived]
    if any(finding["priority"].startswith("P1") for finding in derived):
        summary["verdict"] = "Broad release is premature. Fix the observed input/answer failures before a constrained pilot and expand the independently sourced evaluation."
    # Recompute examples so partial runs cannot inherit old findings.
    summary["examples"] = []
    for finding in derived:
        for case_id in finding["case_ids"]:
            row = by_id[case_id]
            context = row.get("generation_contexts", [])
            summary["examples"].append({"id": case_id, "kind": finding["priority"],
                                        "question": row["user_input"], "response_excerpt": row["response"][:700],
                                        "retrieved_excerpt": context[0]["text"][:500] if context else "",
                                        "interpretation": finding["detail"] or finding["evidence"]})
    write_jsonl(root / "results" / "case_diagnostics.jsonl", case_metrics)
    write_jsonl(root / "results" / "coverage_diagnostics.jsonl", coverage_cases)
    write_json(root / "results" / "summary.json", summary)
    return summary
