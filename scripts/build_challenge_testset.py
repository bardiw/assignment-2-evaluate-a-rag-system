"""Freeze independently sourced questions before querying the endpoint.

Unchanged rebuilds preserve freeze time; executed designs are immutable.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

from literature_eval.storage import read_jsonl, write_json, write_jsonl


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_design(root: Path, design: dict) -> list[dict]:
    cases = design.get("cases", [])
    if not cases or len({row.get("id") for row in cases}) != len(cases):
        raise ValueError("Challenge questions must be nonempty and have unique IDs")
    with (root / "data" / "corpus_manifest.csv").open(encoding="utf-8-sig", newline="") as handle:
        inventory = {row["document_id"]: row for row in csv.DictReader(handle)}
    for row in cases:
        label = row.get("id", "missing ID")
        if not re.fullmatch(r"C\d{2,3}", label):
            raise ValueError(f"Invalid challenge ID: {label}")
        if not row.get("user_input") or not row.get("question_type") or not isinstance(row.get("answerable"), bool):
            raise ValueError(f"Missing question/type/answerability: {label}")
        sources = row.get("source_documents", [])
        if not sources or len({source.get("document_id") for source in sources}) != len(sources):
            raise ValueError(f"Source-scoped challenge needs unique source documents: {label}")
        locations = row.get("evidence", [])
        located = {item.get("document_id") for item in locations
                   if item.get("location") and item.get("note") and item.get("evidence_url", "").startswith("https://")
                   and not item["location"].strip().casefold().startswith("abstract")}
        for source in sources:
            identifier = source.get("document_id")
            expected = inventory.get(identifier)
            if not expected or any(source.get(key) != expected[key] for key in ("title", "url", "category")):
                raise ValueError(f"Source differs from inventory: {label}/{identifier}")
            if identifier not in located:
                raise ValueError(f"Missing independent body-section evidence: {label}/{identifier}")
            if source["title"].casefold() in row["user_input"].casefold():
                raise ValueError(f"Question gives away the paper title: {label}")
        if row["answerable"]:
            if not row.get("reference") or not row.get("reference_contexts") or not row.get("reference_provenance"):
                raise ValueError(f"Answerable case lacks an independent reference: {label}")
        elif row.get("reference") is not None or not row.get("expected_behavior"):
            raise ValueError(f"Negative control needs no reference and a scoped expected behavior: {label}")
        pair = row.get("paraphrase_of")
        if pair and pair not in {case["id"] for case in cases}:
            raise ValueError(f"Unknown paired question: {label}")
    return sorted(cases, key=lambda row: row["id"])


def build(root: Path, *, check: bool = False) -> dict:
    root = Path(root).resolve()
    folder = root / "data" / "challenge"
    design_path = folder / "design.json"
    design = json.loads(design_path.read_text(encoding="utf-8"))
    cases = validate_design(root, design)
    encoded = "".join(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n" for row in cases).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    manifest_path = folder / "manifest.json"
    existing = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    dataset_path = root / "results" / "challenge" / "dataset.jsonl"
    if dataset_path.exists() and (existing.get("testset_sha256") != digest
                                  or existing.get("design_sha256") != sha256(design_path)):
        raise ValueError("Executed challenge is immutable; create a separately versioned benchmark")
    if check:
        if (not existing or existing.get("testset_sha256") != digest
                or existing.get("design_sha256") != sha256(design_path)
                or not (folder / "testset.jsonl").exists()
                or sha256(folder / "testset.jsonl") != digest
                or not (folder / "source_evidence.json").exists()
                or existing.get("source_evidence_sha256") != sha256(folder / "source_evidence.json")):
            raise ValueError("Challenge design, frozen questions and manifest do not match")
        return existing
    baseline = read_jsonl(root / "data" / "testset.jsonl")
    old_titles = {source["title"].casefold() for row in baseline for source in row.get("source_documents", [])}
    old_categories = {source["category"] for row in baseline for source in row.get("source_documents", [])}
    new_titles = {source["title"].casefold() for row in cases for source in row["source_documents"]}
    new_categories = {source["category"] for row in cases for source in row["source_documents"]}
    same = (existing.get("testset_sha256") == digest and existing.get("design_sha256") == sha256(design_path)
            and (folder / "testset.jsonl").exists() and sha256(folder / "testset.jsonl") == digest)
    manifest = {
        "benchmark": "prospective_challenge_v1",
        "frozen_at": existing["frozen_at"] if same else datetime.now(timezone.utc).isoformat(),
        "testset_sha256": digest, "design_sha256": sha256(design_path),
        "baseline_testset_sha256": sha256(root / "data" / "testset.jsonl"),
        "question_count": len(cases), "answerable_count": sum(row["answerable"] for row in cases),
        "question_types": dict(Counter(row["question_type"] for row in cases)),
        "multi_document_cases": sum(len(row["source_documents"]) > 1 for row in cases),
        "paper_title_cues": 0,
        "covered_unique_titles": len(new_titles), "covered_categories": len(new_categories),
        "new_titles_beyond_baseline": len(new_titles - old_titles),
        "new_categories_beyond_baseline": sorted(new_categories - old_categories),
        "combined_unique_titles": len(new_titles | old_titles),
        "combined_categories": len(new_categories | old_categories),
        "selection_method": "Prospective purposive challenge set: uncued developer queries, body-section details, cross-document synthesis, source-scoped unanswerables and paired language/paraphrase variants. All planned cases are retained irrespective of their outputs.",
        "designed_after_baseline": True,
        "outcome_blind_to_extension_responses": True,
        "reference_method": "Automated analyst paraphrases checked against primary full-text sections/tables; not SUT answers, human annotation or abstract-only references",
        "negative_control_scope": "Requested evidence is unsupported in the identified pinned source(s); no exhaustive claim about absence from the complete corpus",
        "selection_notes": design.get("selection_notes", []),
        "rejection_notes": design.get("rejection_notes", []),
        "limitations": ["A purposive challenge set is not a representative sample of user traffic or proof that all sampling bias is removed.",
                        "Design follows the original evaluation; only the extension outputs were unseen at freeze time.",
                        "Public source versions can differ from the uninspected uploaded PDFs.",
                        "Source-scoped unanswerability does not establish corpus-wide absence."],
    }
    # Hash and write identical bytes on Windows as well as Unix.
    temporary = folder / "testset.jsonl.tmp"
    temporary.write_bytes(encoded)
    temporary.replace(folder / "testset.jsonl")
    write_json(folder / "source_evidence.json", {"testset_sha256": digest,
        "reference_method": manifest["reference_method"], "sources": design.get("sources", [])})
    manifest["source_evidence_sha256"] = sha256(folder / "source_evidence.json")
    write_json(manifest_path, manifest)
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--check", action="store_true", help="Validate the existing freeze without writing")
    args = parser.parse_args()
    manifest = build(args.root, check=args.check)
    print(f"Challenge freeze verified: {manifest['question_count']} cases, {manifest['multi_document_cases']} multi-document; {manifest['testset_sha256']}")
