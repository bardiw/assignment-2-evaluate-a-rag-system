"""Read-only validation of the automated source-based challenge review."""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path


REVIEW_TYPE = "AUTOMATED source-based review"
VERDICTS = {
    "supported_complete", "partially_supported", "unsupported_or_wrong",
    "answerable_refusal", "appropriate_abstention", "insufficient_evidence_to_assess",
}
CLAIM_STATUSES = {"met", "partial", "missed"}
BINDING_PATHS = (
    "data/challenge/manifest.json", "data/challenge/design.json",
    "data/challenge/testset.jsonl", "data/challenge/source_evidence.json",
    "results/challenge/dataset.jsonl", "results/challenge/endpoint.jsonl",
)
CSV_FIELDS = (
    "id", "answerable", "verdict", "chat_request_id", "response_sha256",
    "required_claims_met", "required_claims_partial", "required_claims_missed", "assessment",
)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _text_sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _read_jsonl(path: Path) -> list[dict]:
    # str.splitlines() splits U+2028 inside valid JSON strings in these responses.
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def csv_row(case: dict) -> dict:
    counts = Counter(claim["status"] for claim in case["required_claims"])
    return {
        "id": case["id"], "answerable": str(case["answerable"]).lower(),
        "verdict": case["verdict"], "chat_request_id": str(case["chat_request_id"]),
        "response_sha256": case["response_sha256"],
        "required_claims_met": str(counts["met"]),
        "required_claims_partial": str(counts["partial"]),
        "required_claims_missed": str(counts["missed"]),
        "assessment": case["assessment"],
    }


def validate_challenge_review(root: Path) -> dict:
    """Check review integrity and provenance without certifying semantic correctness."""
    root = Path(root).resolve()
    review_path = root / "results/challenge/answer_review.json"
    review = json.loads(review_path.read_text(encoding="utf-8"))
    _require(review.get("review_type") == REVIEW_TYPE and review.get("human_review") is False,
             "Review must be labeled automated/source-based, not human")
    bindings = review.get("bindings", {})
    _require(set(bindings) == set(BINDING_PATHS), "Review input bindings are incomplete")
    for relative in BINDING_PATHS:
        _require(bindings[relative] == _sha(root / relative), f"Stale binding: {relative}")
    manifest = json.loads((root / "data/challenge/manifest.json").read_text(encoding="utf-8"))
    frozen_bindings = review.get("frozen_benchmark", {})
    for key in ("benchmark", "frozen_at", "testset_sha256", "design_sha256", "source_evidence_sha256"):
        _require(frozen_bindings.get(key) == manifest.get(key), f"Frozen manifest mismatch: {key}")
    for key, relative in (
        ("testset_sha256", "data/challenge/testset.jsonl"),
        ("design_sha256", "data/challenge/design.json"),
        ("source_evidence_sha256", "data/challenge/source_evidence.json"),
    ):
        _require(manifest[key] == bindings[relative], f"Frozen evidence drift: {relative}")

    frozen = _read_jsonl(root / "data/challenge/testset.jsonl")
    dataset = _read_jsonl(root / "results/challenge/dataset.jsonl")
    raw = _read_jsonl(root / "results/challenge/endpoint.jsonl")
    expected_ids = [f"C{i:02}" for i in range(1, 33)]
    cases = review.get("cases", [])
    _require([case.get("id") for case in cases] == expected_ids,
             "Review must contain each of the 32 cases exactly once, in C01-C32 order")
    for label, rows in (("testset", frozen), ("dataset", dataset)):
        _require(len(rows) == 32 and {row["id"] for row in rows} == set(expected_ids),
                 f"Incomplete or duplicate {label} cases")
    frozen_by_id = {row["id"]: row for row in frozen}
    dataset_by_id = {row["id"]: row for row in dataset}
    raw_by_id = {row["request_id"]: row for row in raw}
    _require(len(raw_by_id) == len(raw), "Duplicate raw request IDs")
    for case in cases:
        case_id = case["id"]
        row, planned = dataset_by_id[case_id], frozen_by_id[case_id]
        _require(all(row.get(key) == value for key, value in planned.items()),
                 f"Frozen reference/input mismatch: {case_id}")
        _require(case.get("answerable") is planned["answerable"], f"Answerability mismatch: {case_id}")
        _require(case.get("verdict") in VERDICTS, f"Invalid verdict: {case_id}")
        _require(case.get("verdict") != "answerable_refusal" or case["answerable"],
                 f"Answerable-refusal label on unanswerable control: {case_id}")
        _require(case.get("verdict") != "appropriate_abstention" or not case["answerable"],
                 f"Control abstention label on answerable case: {case_id}")
        _require(case.get("assessment") and case.get("limitations"), f"Missing assessment/limits: {case_id}")
        response = row.get("response", "")
        _require(case.get("response_sha256") == _text_sha(response), f"Response hash mismatch: {case_id}")
        _require(case.get("chat_request_id") == row.get("chat_request_id"), f"Chat request mismatch: {case_id}")
        observation = raw_by_id.get(case["chat_request_id"], {})
        _require(observation.get("case_id") == case_id and observation.get("route") == "/v1/chat/completions",
                 f"Missing raw chat provenance: {case_id}")
        choices = observation.get("body", {}).get("choices", [])
        raw_response = choices[0].get("message", {}).get("content") if choices else None
        _require(raw_response == response, f"Raw response mismatch: {case_id}")
        contexts = row.get("generation_contexts", [])
        expected_contexts = [
            {"index_zero_based": i, "source": context.get("source"), "page": context.get("page"),
             "text_sha256": _text_sha(context.get("text", ""))}
            for i, context in enumerate(contexts)
        ]
        _require(case.get("context_bindings") == expected_contexts, f"Generation context mismatch: {case_id}")
        claims = case.get("required_claims", [])
        _require(claims and all(claim.get("claim") and claim.get("status") in CLAIM_STATUSES for claim in claims),
                 f"Invalid required-claim status/content: {case_id}")
        quotations = claims + case.get("response_citations", [])
        for citation in quotations:
            quote = citation.get("response_quote", "")
            _require(isinstance(quote, str) and (not quote or quote in response),
                     f"Response quote is not exact: {case_id}")
            for index in citation.get("generation_context_indices_zero_based", []):
                _require(type(index) is int and 0 <= index < len(contexts),
                         f"Invalid context citation index: {case_id}")
        _require(case.get("response_citations") and any(
            citation.get("response_quote") for citation in case["response_citations"]),
            f"Missing response quotation: {case_id}")
        evidence = case.get("evidence_citations", [])
        _require(evidence and all(citation.get("source_body_location") for citation in evidence),
                 f"Missing source body citation: {case_id}")
        for citation in evidence:
            url = citation.get("source_url")
            _require(url is None or url.startswith("https://"), f"Invalid primary source URL: {case_id}")
            for index in citation.get("generation_context_indices_zero_based", []):
                _require(type(index) is int and 0 <= index < len(contexts),
                         f"Invalid evidence context index: {case_id}")
        _require("generation_contexts_reviewed" not in case and "generation_contexts" not in case,
                 f"Review duplicates raw generation contexts: {case_id}")
    expected_counts = dict(Counter(case["verdict"] for case in cases))
    _require(review.get("verdict_counts") == expected_counts, "Review verdict counts mismatch")
    scoring = review.get("model_scoring", {})
    _require(scoring.get("performed_by_this_review") is False
             and scoring.get("judge_calls_made_by_this_review") == 0,
             "This qualitative review must not claim its own model-judge calls")
    _require(review.get("source_verification_limits"), "Missing source-verification limits")
    with (root / "results/challenge/answer_review.csv").open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        _require(reader.fieldnames == list(CSV_FIELDS), "Review CSV schema mismatch")
        _require(list(reader) == [csv_row(case) for case in cases], "Review CSV differs from JSON")
    markdown = (root / "results/challenge/Answer-review.md").read_text(encoding="utf-8")
    _require(REVIEW_TYPE in markdown and all(f"### {case_id}:" in markdown for case_id in expected_ids),
             "Review Markdown is incomplete or unlabeled")
    return {"review_cases": len(cases), "verdict_counts": expected_counts,
            "frozen_bindings_verified": True, "raw_response_provenance_verified": True,
            "response_quotes_verified": True, "review_type": REVIEW_TYPE}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    try:
        result = validate_challenge_review(args.root)
    except Exception as exc:
        raise SystemExit(f"Challenge review validation failed: {exc}")
    print(f"Challenge review verified: {result['review_cases']} automated/source-based cases; "
          "frozen bindings, raw responses and exact quotations checked")
