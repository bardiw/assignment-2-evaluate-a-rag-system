"""Integrity checks for the automated review of the fixed 32-case challenge."""
import hashlib
import json
from pathlib import Path
import shutil

import pytest

from scripts.check_challenge_review import BINDING_PATHS, validate_challenge_review
from scripts.check_submission import _validate_optional_challenge_review


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PUBLIC_PATHS = (
    "results/challenge/answer_review.json", "results/challenge/answer_review.csv",
    "results/challenge/Answer-review.md",
)


@pytest.fixture
def review_root(tmp_path):
    for relative in BINDING_PATHS + PUBLIC_PATHS:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PROJECT_ROOT / relative, target)
    return tmp_path


def edit_review(root, mutate):
    path = root / PUBLIC_PATHS[0]
    document = json.loads(path.read_text(encoding="utf-8"))
    mutate(document)
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")


def test_full_review_checks_quotes_and_provenance_without_writing(review_root):
    before = {p: p.read_bytes() for p in review_root.rglob("*") if p.is_file()}
    result = validate_challenge_review(review_root)
    assert result["review_cases"] == 32
    assert result["response_quotes_verified"] is True
    assert result["raw_response_provenance_verified"] is True
    assert before == {p: p.read_bytes() for p in review_root.rglob("*") if p.is_file()}
    # U+2028 inside a JSON string must not create another JSONL record.
    assert "\u2028" in (review_root / "results/challenge/dataset.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize("mutation, message", [
    (lambda d: d["cases"].pop(), "32 cases"),
    (lambda d: d["cases"][1].update(id="C01"), "32 cases"),
    (lambda d: d["cases"][0].update(verdict="accurate"), "Invalid verdict"),
    (lambda d: d["cases"][0]["required_claims"][0].update(status="pass"), "claim status"),
    (lambda d: d["cases"][0]["response_citations"][0].update(response_quote="invented quotation"), "quote is not exact"),
    (lambda d: d["cases"][0]["response_citations"][0].update(generation_context_indices_zero_based=[5]), "context citation index"),
    (lambda d: d["cases"][0].update(chat_request_id=271), "Chat request mismatch"),
    (lambda d: d.update(human_review=True), "not human"),
])
def test_review_tampering_is_rejected(review_root, mutation, message):
    edit_review(review_root, mutation)
    with pytest.raises(ValueError, match=message):
        validate_challenge_review(review_root)


def test_dataset_drift_is_rejected_before_reviewing_changed_text(review_root):
    path = review_root / "results/challenge/dataset.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n")
    with pytest.raises(ValueError, match="Stale binding: results/challenge/dataset.jsonl"):
        validate_challenge_review(review_root)


def test_rebinding_changed_reference_still_fails_frozen_comparison(review_root):
    path = review_root / "results/challenge/dataset.jsonl"
    with path.open(encoding="utf-8") as handle:
        rows = [json.loads(line) for line in handle if line.strip()]
    rows[0]["reference"] = "Retrospectively altered reference"
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    edit_review(review_root, lambda d: d["bindings"].update({"results/challenge/dataset.jsonl": digest}))
    with pytest.raises(ValueError, match="Frozen reference/input mismatch: C01"):
        validate_challenge_review(review_root)


def test_csv_drift_is_rejected(review_root):
    path = review_root / "results/challenge/answer_review.csv"
    path.write_text(path.read_text(encoding="utf-8").replace("unsupported_or_wrong", "supported_complete", 1),
                    encoding="utf-8")
    with pytest.raises(ValueError, match="CSV differs from JSON"):
        validate_challenge_review(review_root)


def test_submission_checker_skips_an_absent_optional_review(tmp_path, monkeypatch):
    monkeypatch.setattr("scripts.check_challenge_review.validate_challenge_review",
                        lambda root: pytest.fail("Absent optional review must not be validated"))
    assert _validate_optional_challenge_review(tmp_path) == {}


def test_submission_checker_validates_a_present_complete_review(review_root):
    result = _validate_optional_challenge_review(review_root)
    assert result["review_cases"] == 32
    assert result["response_quotes_verified"] is True
    assert result["frozen_bindings_verified"] is True


def test_submission_checker_rejects_an_invalid_present_review(review_root):
    edit_review(review_root, lambda review: review["cases"][0]["response_citations"][0].update(
        response_quote="A quotation absent from the saved answer"))
    with pytest.raises(ValueError, match="quote is not exact"):
        _validate_optional_challenge_review(review_root)
