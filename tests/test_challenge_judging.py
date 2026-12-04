"""Saved challenge judging preserves separate cohorts and raw evidence."""
from dataclasses import replace
import hashlib
import json

import pytest

from literature_eval import challenge, cli, evaluate, models
from literature_eval.config import Settings
from literature_eval.storage import write_json, write_jsonl
from test_challenge import benchmark, fake_client, settings


def collected_challenge(tmp_path, monkeypatch):
    benchmark(tmp_path)
    calls = []
    fake_client(monkeypatch, calls)
    challenge.collect_challenge(tmp_path, settings(), workers=1)
    monkeypatch.setattr(models, "list_judge_models", lambda configured: [
        {"id": "available-gemma-id", "name": "Gemma 4 31B"},
    ])
    return replace(settings(), judge_model_name="Gemma 4 31B"), calls


def test_challenge_judging_binds_saved_evidence_and_preserves_original_results(tmp_path, monkeypatch):
    configured, calls = collected_challenge(tmp_path, monkeypatch)
    source_path = tmp_path / "data/challenge/source_evidence.json"
    write_json(source_path, {"description": "Independent source annotations"})
    protected = {path: path.read_bytes() for path in (
        tmp_path / "results/evaluation.json", tmp_path / "results/dataset.jsonl",
        tmp_path / "data/raw/endpoint.jsonl", tmp_path / "data/challenge/testset.jsonl",
        tmp_path / "results/challenge/dataset.jsonl", tmp_path / "results/challenge/endpoint.jsonl",
        source_path,
    )}
    captured = {}

    def score(records, output_dir, selected, **kwargs):
        captured.update(records=records, output_dir=output_dir, selected=selected, options=kwargs)
        return {"status": "partial", "judge_model": selected.judge_model}

    monkeypatch.setattr(evaluate, "evaluate_dataset", score)
    result, destination = challenge.evaluate_challenge(
        tmp_path, configured, max_workers=2, limit=1, require_verified_config=True)
    assert destination.parent == tmp_path / "results/challenge/judges"
    assert destination.name.startswith("Gemma-4-31B-")
    assert captured["selected"].judge_model == "available-gemma-id"
    assert [row["id"] for row in captured["records"]] == ["C01", "C02", "C03"]
    assert captured["options"] == {
        "max_workers": 2, "limit": 1, "retry_failed": False, "reuse_legacy_cache": False,
    }
    assert result["cohort"] == "challenge"
    for key, path in (
        ("dataset_sha256", tmp_path / "results/challenge/dataset.jsonl"),
        ("endpoint_sha256", tmp_path / "results/challenge/endpoint.jsonl"),
        ("source_evidence_sha256", source_path),
        ("benchmark_fingerprint", tmp_path / "data/challenge/testset.jsonl"),
    ):
        assert result[key] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert result["benchmark_frozen_at"] == "2020-01-01T00:00:00+00:00"
    assert json.loads((destination / "evaluation.json").read_text(encoding="utf-8")) == result
    assert len(calls) == 6  # Scoring only reads saved endpoint responses.
    assert all(path.read_bytes() == before for path, before in protected.items())


@pytest.mark.parametrize("invalid_destination", ["baseline", "different_cohort"])
def test_challenge_judging_rejects_mixed_outputs_before_scoring(tmp_path, monkeypatch, invalid_destination):
    configured, _ = collected_challenge(tmp_path, monkeypatch)
    if invalid_destination == "baseline":
        destination = tmp_path / "results"
        message = "separate output directory"
    else:
        destination = tmp_path / "results/challenge/judges/other-cohort"
        write_jsonl(destination / "metric_scores.jsonl", [{
            "id": "Q01", "model": "available-gemma-id", "cache_key": "historical",
        }])
        message = "different benchmark"
    before = {path: path.read_bytes() for path in destination.rglob("*") if path.is_file()}
    monkeypatch.setattr(evaluate, "evaluate_dataset", lambda *a, **k: pytest.fail("No scoring for mixed evidence"))
    with pytest.raises(ValueError, match=message):
        challenge.evaluate_challenge(tmp_path, configured, output_dir=destination)
    assert all(path.read_bytes() == value for path, value in before.items())


def test_challenge_cli_passes_only_explicit_legacy_run_selection(tmp_path, monkeypatch):
    original = Settings(judge_model="configured-other-id")
    monkeypatch.setattr(cli.Settings, "load", lambda root: original)
    captured = {}

    def score(root, configured, **kwargs):
        captured.update(settings=configured, options=kwargs)
        return {"status": "partial"}, root / "results/challenge/judges/selected"

    monkeypatch.setattr(challenge, "evaluate_challenge", score)
    assert cli.main([
        "--root", str(tmp_path), "challenge", "evaluate", "--judge-model-name", "GPT OSS 120B",
        "--allow-legacy-judge", "--require-verified-config", "--judge-max-completion-tokens", "8192",
    ]) == 0
    assert captured["settings"].judge_model == ""
    assert captured["settings"].judge_model_name == "GPT OSS 120B"
    assert captured["options"]["allow_legacy_judge"] is True
    assert captured["options"]["require_verified_config"] is True
    assert captured["settings"].judge_max_completion_tokens == 8192
    assert original.judge_model == "configured-other-id"
    assert original.judge_model_name == "Gemma 4 31B"
    assert original.judge_max_completion_tokens == 4096
