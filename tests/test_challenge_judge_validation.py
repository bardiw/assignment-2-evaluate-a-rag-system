"""Complete challenge judging must remain traceable to frozen saved evidence."""
from collections import Counter
import copy
import hashlib
import json

import pytest

from literature_eval import challenge
from literature_eval.challenge_judge_validation import (
    validate_challenge_judging, validate_selected_challenge_judging,
)
from literature_eval.evaluate import METRIC_NAMES, metric_eligibility, summarize_scores
from literature_eval.storage import fingerprint, read_jsonl, write_json, write_jsonl
from test_challenge import benchmark, fake_client, settings


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def update_aggregates(evaluation):
    rows = evaluation["scores"]
    counts = Counter(row["status"] for row in rows)
    evaluation["metrics"], evaluation["by_type"] = summarize_scores(rows)
    evaluation.update(
        measured_metric_observations=counts["ok"], failed_metric_observations=counts["error"],
        undefined_metric_observations=counts["undefined"],
        recorded_configuration_metric_observations=counts["ok"],
        judge_configuration_status="requested_configuration_recorded" if counts["ok"] else "no_measured_observations",
        judge_temperature=0 if counts["ok"] else None,
        judge_max_completion_tokens=4096 if counts["ok"] else None,
    )


@pytest.fixture
def judged(tmp_path, monkeypatch):
    benchmark(tmp_path)
    fake_client(monkeypatch, [])
    challenge.collect_challenge(tmp_path, settings(), workers=1)
    manifest_path = tmp_path / "data/challenge/manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    source_path = tmp_path / "data/challenge/source_evidence.json"
    write_json(source_path, {"testset_sha256": manifest["testset_sha256"], "sources": []})
    manifest.update(source_evidence_sha256=sha(source_path),
                    baseline_testset_sha256=sha(tmp_path / "data/testset.jsonl"))
    write_json(manifest_path, manifest)
    configuration = {"model": "selected-gemma-id", "temperature": 0, "max_completion_tokens": 4096}
    scores = []
    for case in read_jsonl(tmp_path / "results/challenge/dataset.jsonl"):
        for metric in METRIC_NAMES:
            eligible, reason = metric_eligibility(case, metric)
            sources = {f"ragas/metrics/{metric}.py": fingerprint(metric)}
            identity = {"metric": metric, "ragas_version": "0.4.4", "parameters": {},
                        "source_sha256": sources, "prompt_source_fingerprint": fingerprint(sources)}
            row = {"id": case["id"], "question_type": case["question_type"], "metric": metric,
                   "model": configuration["model"], "ragas_version": "0.4.4",
                   "context_provenance": case["context_provenance"], "metric_identity": identity,
                   "cache_key": fingerprint({"id": case["id"], "metric": metric}), "cache_policy": 2,
                   "status": "ok" if eligible else "skipped", "score": 0.5 if eligible else None,
                   "configuration_provenance": "requested_configuration_recorded" if eligible else "not_judged",
                   "requested_judge_configuration": configuration}
            if not eligible:
                row["reason"] = reason
            scores.append(row)
    evaluation = {
        "cohort": "challenge", "benchmark_fingerprint": manifest["testset_sha256"],
        "benchmark_frozen_at": manifest["frozen_at"],
        "dataset_sha256": sha(tmp_path / "results/challenge/dataset.jsonl"),
        "endpoint_sha256": sha(tmp_path / "results/challenge/endpoint.jsonl"),
        "source_evidence_sha256": sha(source_path), "status": "complete", "errors": [],
        "selected_cases": 3, "available_cases": 3,
        "judge_model": configuration["model"], "judge_model_name": "Gemma 4 31B", "ragas_version": "0.4.4",
        "configured_judge_configuration": configuration, "configured_judge_temperature": 0,
        "configured_judge_max_completion_tokens": 4096,
        "legacy_measured_metric_observations": 0, "legacy_excluded_raw_observations": 0,
        "legacy_configuration_unverified_observations": 0, "scores": scores,
    }
    update_aggregates(evaluation)
    run = tmp_path / "results/challenge/judges/gemma"
    write_json(run / "evaluation.json", evaluation)
    write_jsonl(run / "metric_scores.jsonl", scores)
    audit = []
    for row in scores:
        if row["status"] == "skipped":
            continue
        prompt = f"Evaluate saved case {row['id']} for {row['metric']}"
        audit.append({"model": configuration["model"], "requested_judge_configuration": configuration,
                      "cache_policy": 2, "configuration_provenance": "requested_configuration_recorded",
                      "cache_key": fingerprint(prompt), "judge_profile_fingerprint": fingerprint(configuration),
                      "prompt": prompt, "prompt_fingerprint": fingerprint(prompt),
                      "recorded_at": "2026-01-01T00:00:00+00:00", "generations": [{"text": '{"verdict":1}'}]})
    write_jsonl(run / "judge_outputs.jsonl", audit)
    return tmp_path, evaluation, run


def test_complete_challenge_judging_validates_without_changing_saved_files(judged):
    root, evaluation, run = judged
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    result = validate_challenge_judging(root, evaluation, run)
    assert result["challenge_judge_cases"] == 3
    assert result["challenge_judge_score_rows"] == 12
    assert result["challenge_judge_measured_scores"] == 8
    assert result["challenge_judge_skipped_scores"] == 4
    assert result["challenge_judge_undefined_scores"] == 0
    assert result["challenge_judge_calls"] == 8
    assert result["challenge_judging_provenance_verified"] is True
    assert result["challenge_judge_evaluation_directory"] == "results/challenge/judges/gemma"
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("part,message", [
    ("dataset_hash", "dataset_sha256 mismatch"), ("source_hash", "source_evidence_sha256 mismatch"),
    ("frozen_hash", "frozen test-set hash mismatch"), ("wrong_cohort", "not the challenge cohort"),
    ("smoke", "incomplete or a smoke subset"), ("missing_score", "Missing or unexpected question/metric"),
    ("error", "Unresolved judge failure"), ("hidden_error", "unresolved judge errors"),
    ("aggregate", "Aggregate mismatch"), ("checkpoint", "checkpoint mismatch"),
    ("missing_checkpoint", "Missing selected challenge metric checkpoint"),
    ("other_checkpoint", "another cohort or judge"), ("missing_audit", "Missing raw challenge judge outputs"),
    ("audit_model", "model or configuration mismatch"), ("audit_configuration", "model or configuration mismatch"),
    ("audit_prompt", "prompt fingerprint mismatch"), ("audit_output", "generations are missing"),
    ("audit_date", "predates the frozen"), ("metric_identity", "metric identity mismatch"),
    ("mixed_metric_settings", "metric settings vary"), ("judge_temperature", "measured judge setting mismatch"),
])
def test_changed_or_incomplete_judge_evidence_is_rejected(judged, part, message):
    root, evaluation, run = judged
    audit_path = run / "judge_outputs.jsonl"
    audit = read_jsonl(audit_path)
    checkpoint_path = run / "metric_scores.jsonl"
    checkpoint = read_jsonl(checkpoint_path)
    if part == "dataset_hash":
        evaluation["dataset_sha256"] = "0" * 64
    elif part == "source_hash":
        evaluation["source_evidence_sha256"] = "0" * 64
    elif part == "frozen_hash":
        evaluation["benchmark_fingerprint"] = "0" * 64
    elif part == "wrong_cohort":
        evaluation["cohort"] = "baseline"
    elif part == "smoke":
        evaluation["selected_cases"] = 1
    elif part == "missing_score":
        evaluation["scores"].pop()
    elif part == "error":
        evaluation["scores"][0].update(status="error", score=None, reason="Judge failed")
    elif part == "hidden_error":
        evaluation["errors"] = ["Judge failed"]
    elif part == "aggregate":
        evaluation["metrics"]["faithfulness"]["mean"] = 0.123
    elif part == "checkpoint":
        checkpoint[0]["score"] = 0.99
        write_jsonl(checkpoint_path, checkpoint)
    elif part == "missing_checkpoint":
        checkpoint_path.unlink()
    elif part == "other_checkpoint":
        checkpoint.append({**checkpoint[0], "id": "Q01", "cache_key": "f" * 64})
        write_jsonl(checkpoint_path, checkpoint)
    elif part == "missing_audit":
        audit_path.unlink()
    elif part == "audit_model":
        audit[0]["model"] = "different-model"
    elif part == "audit_configuration":
        audit[0]["requested_judge_configuration"]["temperature"] = 0.7
    elif part == "audit_prompt":
        audit[0]["prompt"] = "Changed prompt"
    elif part == "audit_output":
        audit[0]["generations"] = []
    elif part == "audit_date":
        audit[0]["recorded_at"] = "2019-01-01T00:00:00+00:00"
    elif part == "metric_identity":
        evaluation["scores"][0]["metric_identity"]["metric"] = "different-metric"
        write_jsonl(checkpoint_path, evaluation["scores"])
    elif part == "mixed_metric_settings":
        evaluation["scores"][4]["metric_identity"] = copy.deepcopy(evaluation["scores"][4]["metric_identity"])
        evaluation["scores"][4]["metric_identity"]["parameters"] = {"changed": True}
        write_jsonl(checkpoint_path, evaluation["scores"])
    elif part == "judge_temperature":
        evaluation["judge_temperature"] = 0.7
    if part.startswith("audit_"):
        write_jsonl(audit_path, audit)
    write_json(run / "evaluation.json", evaluation)
    with pytest.raises(ValueError, match=message):
        validate_challenge_judging(root, evaluation, run)


def test_endpoint_export_cannot_omit_raw_responses_even_with_a_new_hash(judged):
    root, evaluation, run = judged
    path = root / "results/challenge/endpoint.jsonl"
    write_jsonl(path, read_jsonl(path)[1:])
    evaluation["endpoint_sha256"] = sha(path)
    write_json(run / "evaluation.json", evaluation)
    with pytest.raises(ValueError, match="omits or changes"):
        validate_challenge_judging(root, evaluation, run)


def test_edited_answer_is_rejected_even_when_its_dataset_hash_is_updated(judged):
    root, evaluation, run = judged
    path = root / "results/challenge/dataset.jsonl"
    dataset = read_jsonl(path)
    dataset[0]["response"] = "A substituted answer."
    write_jsonl(path, dataset)
    evaluation["dataset_sha256"] = sha(path)
    write_json(run / "evaluation.json", evaluation)
    with pytest.raises(ValueError, match="differs from its raw observation"):
        validate_challenge_judging(root, evaluation, run)


def test_undefined_observation_remains_visible_and_is_not_a_zero(judged):
    root, evaluation, run = judged
    evaluation["scores"][0].update(status="undefined", score=None, reason="No claims were extracted")
    update_aggregates(evaluation)
    write_json(run / "evaluation.json", evaluation)
    write_jsonl(run / "metric_scores.jsonl", evaluation["scores"])
    result = validate_challenge_judging(root, evaluation, run)
    assert result["challenge_judge_measured_scores"] == 7
    assert result["challenge_judge_undefined_scores"] == 1
    assert evaluation["metrics"]["faithfulness"]["valid_count"] == 1


def test_status_file_selects_a_complete_isolated_run(judged):
    root, evaluation, run = judged
    write_json(root / "results/challenge/judge_status.json", {"evaluation_directory": run.relative_to(root).as_posix()})
    assert validate_selected_challenge_judging(root)["challenge_judge_measured_scores"] == 8
    for directory in ("results", "../outside", "results/challenge"):
        write_json(root / "results/challenge/judge_status.json", {"evaluation_directory": directory})
        with pytest.raises(ValueError, match="separate directory under results/challenge"):
            validate_selected_challenge_judging(root)


def test_unselected_status_does_not_inherit_any_judge_run(tmp_path):
    assert validate_selected_challenge_judging(tmp_path) == {}
    write_json(tmp_path / "results/challenge/judge_status.json", {"status": "not_started", "evaluation_directory": None})
    assert validate_selected_challenge_judging(tmp_path) == {}
