"""The extension is independently sourced and cannot drift after execution."""
import copy
import hashlib
import json
from pathlib import Path
import shutil

import pytest

from scripts.build_challenge_testset import build, validate_design

PROJECT = Path(__file__).resolve().parents[1]


@pytest.fixture
def design_root(tmp_path):
    (tmp_path / "data" / "challenge").mkdir(parents=True)
    for relative in ("data/corpus_manifest.csv", "data/testset.jsonl", "data/challenge/design.json"):
        shutil.copyfile(PROJECT / relative, tmp_path / relative)
    return tmp_path


def test_freeze_is_exact_across_newlines_and_rebuild_preserves_identity(design_root):
    manifest = build(design_root)
    path = design_root / "data/challenge/testset.jsonl"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == manifest["testset_sha256"]
    assert b"\r\n" not in path.read_bytes()
    repeated = build(design_root)
    assert repeated == manifest
    assert build(design_root, check=True) == manifest
    assert manifest["question_count"] == 32
    assert manifest["multi_document_cases"] == 13
    assert manifest["new_titles_beyond_baseline"] == 15
    assert len(manifest["new_categories_beyond_baseline"]) == 8


def test_executed_reference_cannot_be_revised_silently(design_root):
    build(design_root)
    destination = design_root / "results/challenge/dataset.jsonl"
    destination.parent.mkdir(parents=True)
    destination.write_text('{"id":"C01"}\n', encoding="utf-8")
    path = design_root / "data/challenge/design.json"
    design = json.loads(path.read_text(encoding="utf-8"))
    design["cases"][0]["reference"] += " An outcome-dependent addition."
    path.write_text(json.dumps(design), encoding="utf-8")
    before = (design_root / "data/challenge/testset.jsonl").read_bytes()
    with pytest.raises(ValueError, match="immutable"):
        build(design_root)
    assert (design_root / "data/challenge/testset.jsonl").read_bytes() == before


def test_supporting_evidence_tampering_is_detected(design_root):
    build(design_root)
    path = design_root / "data/challenge/source_evidence.json"
    path.write_text('{}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="do not match"):
        build(design_root, check=True)


@pytest.mark.parametrize("mutation,expected", [
    ("title", "paper title"), ("abstract", "body-section evidence"),
    ("inventory", "differs from inventory"), ("negative", "expected behavior"),
])
def test_design_rejects_source_or_difficulty_shortcuts(design_root, mutation, expected):
    design = copy.deepcopy(json.loads((design_root / "data/challenge/design.json").read_text(encoding="utf-8")))
    first = design["cases"][0]
    if mutation == "title":
        first["user_input"] += " " + first["source_documents"][0]["title"]
    elif mutation == "abstract":
        first["evidence"][0]["location"] = "Abstract"
    elif mutation == "inventory":
        first["source_documents"][0]["category"] = "Invented category"
    else:
        next(row for row in design["cases"] if not row["answerable"]).pop("expected_behavior")
    with pytest.raises(ValueError, match=expected):
        validate_design(design_root, design)
