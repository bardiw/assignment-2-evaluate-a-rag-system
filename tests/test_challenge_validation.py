"""The challenge checker is read-only and rejects edited evidence or summaries."""
import csv
import json

import pytest

from literature_eval import challenge
from literature_eval.storage import read_jsonl, write_json, write_jsonl
from scripts.build_challenge_testset import build
from scripts.check_challenge import validate_challenge
from test_challenge import benchmark, fake_client, settings


def collected(root, monkeypatch, *, failed_control=False):
    cases = benchmark(root)
    documents = {doc["document_id"]: doc for row in cases for doc in row["source_documents"]}
    with (root / "data/corpus_manifest.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["document_id", "title", "url", "category", "evidence_url"])
        writer.writeheader()
        writer.writerows(documents.values())
    for case in cases:
        case["evidence"] = [{"document_id": doc["document_id"], "evidence_url": doc["evidence_url"],
                             "location": "Section 3", "note": "An independently checked method detail."}
                            for doc in case["source_documents"]]
        if not case["answerable"]:
            case["expected_behavior"] = "Explain that the requested confidence interval is not reported."
    write_json(root / "data/challenge/design.json", {"cases": cases, "sources": list(documents.values())})
    build(root)
    fake_client(monkeypatch, [], failed_control=failed_control)
    challenge.collect_challenge(root, settings(), workers=1)
    challenge.summarize_challenge(root)


def test_complete_challenge_validates_without_writing_any_artifacts(tmp_path, monkeypatch):
    collected(tmp_path, monkeypatch)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    result = validate_challenge(tmp_path)
    assert result["challenge_cases"] == 3
    assert result["challenge_endpoint_attempts"] == 6
    assert result["challenge_multi_document_cases"] == 1
    assert result["challenge_raw_provenance_verified"] is True
    assert all(path.read_bytes() == expected for path, expected in before.items())
    assert {path for path in tmp_path.rglob("*") if path.is_file()} == set(before)


def test_summary_count_tampering_is_rejected(tmp_path, monkeypatch):
    collected(tmp_path, monkeypatch)
    path = tmp_path / "results/challenge/summary.json"
    summary = json.loads(path.read_text(encoding="utf-8"))
    summary["source_coverage"]["all_expected_source_hits"] += 1
    write_json(path, summary)
    with pytest.raises(ValueError, match="source coverage"):
        validate_challenge(tmp_path)


def test_raw_subset_omission_is_rejected(tmp_path, monkeypatch):
    collected(tmp_path, monkeypatch)
    path = tmp_path / "results/challenge/endpoint.jsonl"
    write_jsonl(path, read_jsonl(path)[:-1])
    with pytest.raises(ValueError, match="raw endpoint subset"):
        validate_challenge(tmp_path)


def test_frozen_source_notes_cannot_be_edited_after_collection(tmp_path, monkeypatch):
    collected(tmp_path, monkeypatch)
    path = tmp_path / "data/challenge/source_evidence.json"
    evidence = json.loads(path.read_text(encoding="utf-8"))
    evidence["sources"][0]["new_note"] = "An unsupported retrospective claim."
    write_json(path, evidence)
    with pytest.raises(ValueError, match="do not match"):
        validate_challenge(tmp_path)


def test_baseline_drift_is_rejected(tmp_path, monkeypatch):
    collected(tmp_path, monkeypatch)
    path = tmp_path / "data/testset.jsonl"
    rows = read_jsonl(path)
    rows[0]["user_input"] = "Changed after freezing the comparison."
    write_jsonl(path, rows)
    with pytest.raises(ValueError, match="baseline test-set hash"):
        validate_challenge(tmp_path)


def test_complete_attempt_coverage_can_honestly_record_collection_failures(tmp_path, monkeypatch):
    collected(tmp_path, monkeypatch, failed_control=True)
    result = validate_challenge(tmp_path)
    assert result["challenge_cases"] == 3
    assert result["challenge_failed_cases"] == 1
    assert result["challenge_endpoint_attempts"] == 8
