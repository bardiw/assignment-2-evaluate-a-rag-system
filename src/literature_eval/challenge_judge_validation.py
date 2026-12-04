"""Read-only provenance checks for a separately judged frozen challenge."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from .challenge import _saved_cases, _when, load_challenge
from .score_validation import validate_score_rows
from .storage import fingerprint, read_jsonl


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _sha256(path: Path) -> str:
    _require(path.is_file(), f"Missing challenge judge evidence: {path.name}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _digest(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _run_directory(root: Path, directory: Path) -> Path:
    run = (root / directory).resolve()
    challenge_root = root / "results" / "challenge"
    _require(run != challenge_root and run.is_relative_to(challenge_root),
             "Challenge judge run must be a separate directory under results/challenge")
    return run


def validate_selected_challenge_judging(root: Path) -> dict:
    """Validate the optional complete run selected in the challenge status file."""
    root = Path(root).resolve()
    status_path = root / "results" / "challenge" / "judge_status.json"
    if not status_path.is_file():
        return {}
    status = json.loads(status_path.read_text(encoding="utf-8"))
    _require(isinstance(status, dict), "Challenge judge status must be an object")
    directory = status.get("evaluation_directory")
    if directory is None:
        return {}
    _require(isinstance(directory, str) and bool(directory.strip()) and not Path(directory).is_absolute(),
             "Selected challenge evaluation directory must be a relative path")
    run = _run_directory(root, Path(directory))
    evaluation_path = run / "evaluation.json"
    _require(evaluation_path.is_file(), "Missing selected challenge evaluation.json")
    evaluation = json.loads(evaluation_path.read_text(encoding="utf-8"))
    return validate_challenge_judging(root, evaluation, run)


def validate_challenge_judging(root: Path, evaluation: dict, judge_audit_dir: Path) -> dict:
    """Check score coverage and provenance, without certifying judge correctness.
    
    Metric and generation cache keys do not provide a per-metric call mapping."""
    root = Path(root).resolve()
    run = _run_directory(root, Path(judge_audit_dir))
    challenge_root = root / "results" / "challenge"
    _require(isinstance(evaluation, dict), "Challenge evaluation must be an object")
    evaluation_path = run / "evaluation.json"
    _require(evaluation_path.is_file(), "Missing selected challenge evaluation.json")
    _require(json.loads(evaluation_path.read_text(encoding="utf-8")) == evaluation,
             "Selected challenge evaluation differs from its saved run")

    cases, manifest, benchmark_digest = load_challenge(root)
    dataset = _saved_cases(root, cases, benchmark_digest)
    ids = {case["id"] for case in cases}
    _require(len(dataset) == len(cases) and {row["id"] for row in dataset} == ids,
             "Challenge judging must retain every frozen case")
    _require(evaluation.get("cohort") == "challenge", "Selected evaluation is not the challenge cohort")
    _require(evaluation.get("benchmark_fingerprint") == benchmark_digest,
             "Challenge evaluation frozen test-set hash mismatch")
    _require(evaluation.get("benchmark_frozen_at") == manifest["frozen_at"],
             "Challenge evaluation freeze timestamp mismatch")
    for key, path in (
        ("dataset_sha256", challenge_root / "dataset.jsonl"),
        ("endpoint_sha256", challenge_root / "endpoint.jsonl"),
        ("source_evidence_sha256", root / "data" / "challenge" / "source_evidence.json"),
    ):
        _require(evaluation.get(key) == _sha256(path), f"Challenge evaluation {key} mismatch")
    source_path = root / "data" / "challenge" / "source_evidence.json"
    source_evidence = json.loads(source_path.read_text(encoding="utf-8"))
    _require(source_evidence.get("testset_sha256") == benchmark_digest,
             "Challenge source evidence belongs to a different frozen test set")
    if manifest.get("source_evidence_sha256") is not None:
        _require(manifest["source_evidence_sha256"] == evaluation["source_evidence_sha256"],
                 "Challenge source evidence differs from its frozen manifest")
    if manifest.get("baseline_testset_sha256") is not None:
        _require(manifest["baseline_testset_sha256"] == _sha256(root / "data" / "testset.jsonl"),
                 "Challenge baseline test-set hash mismatch")

    root_raw = read_jsonl(root / "data" / "raw" / "endpoint.jsonl")
    request_ids = [row.get("request_id") for row in root_raw]
    _require(None not in request_ids and len(request_ids) == len(set(request_ids)),
             "Challenge raw request IDs must be present and unique")
    variant = "challenge-" + benchmark_digest[:16]
    exported_raw = [row for row in root_raw if row.get("case_id") in ids and row.get("variant") == variant]
    _require(exported_raw == read_jsonl(challenge_root / "endpoint.jsonl"),
             "Challenge raw endpoint export omits or changes saved observations")
    _require(len(exported_raw) >= 2 * len(cases), "Missing challenge generation/retrieval observations")

    counts = validate_score_rows(dataset, evaluation)
    _require(evaluation.get("errors", []) == [], "Challenge evaluation contains unresolved judge errors")
    model = evaluation.get("judge_model")
    _require(isinstance(model, str) and bool(model.strip()), "Challenge judge model ID is missing")
    _require(isinstance(evaluation.get("judge_model_name"), str)
             and bool(evaluation["judge_model_name"].strip()), "Challenge judge model name is missing")
    ragas_version = evaluation.get("ragas_version")
    _require(isinstance(ragas_version, str) and bool(ragas_version), "Challenge Ragas version is missing")
    configuration = evaluation.get("configured_judge_configuration")
    _require(isinstance(configuration, dict) and configuration.get("model") == model,
             "Challenge judge configuration does not identify the selected model")
    for legacy_count in ("legacy_measured_metric_observations", "legacy_excluded_raw_observations",
                         "legacy_configuration_unverified_observations"):
        _require(evaluation.get(legacy_count, 0) == 0, "Challenge judging must record its own invocation settings")
    _require(evaluation.get("recorded_configuration_metric_observations") == counts["measured_scores"],
             "Challenge recorded-configuration score count mismatch")
    expected_configuration_status = ("requested_configuration_recorded" if counts["measured_scores"]
                                     else "no_measured_observations")
    _require(evaluation.get("judge_configuration_status") == expected_configuration_status,
             "Challenge judge configuration status mismatch")
    for field, configuration_key in (("configured_judge_temperature", "temperature"),
                                     ("configured_judge_max_completion_tokens", "max_completion_tokens")):
        _require(field in evaluation and configuration_key in configuration
                 and evaluation[field] == configuration[configuration_key],
                 f"Challenge judge setting summary mismatch: {field}")
    for field, configuration_key in (("judge_temperature", "temperature"),
                                     ("judge_max_completion_tokens", "max_completion_tokens")):
        expected = configuration[configuration_key] if counts["measured_scores"] else None
        _require(evaluation.get(field) == expected, f"Challenge measured judge setting mismatch: {field}")

    scores = evaluation["scores"]
    selected_keys = [row.get("cache_key") for row in scores]
    _require(all(_digest(key) for key in selected_keys) and len(selected_keys) == len(set(selected_keys)),
             "Challenge score cache keys must be unique SHA-256 identities")
    checkpoint_path = run / "metric_scores.jsonl"
    _require(checkpoint_path.is_file(), "Missing selected challenge metric checkpoint")
    checkpoint = read_jsonl(checkpoint_path)
    checkpoint_keys = [row.get("cache_key") for row in checkpoint]
    _require(all(_digest(key) for key in checkpoint_keys)
             and len(checkpoint_keys) == len(set(checkpoint_keys)), "Duplicate or invalid challenge checkpoint keys")
    checkpoint_by_key = {row["cache_key"]: row for row in checkpoint}
    _require(all(row.get("id") in ids and row.get("model") == model for row in checkpoint),
             "Challenge metric checkpoint contains another cohort or judge")
    identities = {}
    for row in scores:
        label = f"{row['id']}/{row['metric']}"
        _require(checkpoint_by_key.get(row["cache_key"]) == row, f"Challenge checkpoint mismatch: {label}")
        _require(row.get("cache_policy") == 2, f"Challenge score lacks current cache provenance: {label}")
        _require(row.get("requested_judge_configuration") == configuration,
                 f"Challenge score configuration mismatch: {label}")
        if row["status"] != "ok":
            _require(isinstance(row.get("reason"), str) and bool(row["reason"].strip()),
                     f"Challenge unscored observation lacks an explicit reason: {label}")
        if row["status"] == "skipped":
            _require(row.get("configuration_provenance") == "not_judged"
                     and "excluded_raw_score" not in row, f"Challenge skipped score has an invented judgment: {label}")
        else:
            _require(row.get("configuration_provenance") == "requested_configuration_recorded"
                     and row.get("requested_judge_configuration") == configuration,
                     f"Challenge score configuration mismatch: {label}")
        identity = row.get("metric_identity")
        _require(isinstance(identity, dict) and identity.get("metric") == row["metric"]
                 and identity.get("ragas_version") == ragas_version
                 and isinstance(identity.get("parameters"), dict), f"Challenge metric identity mismatch: {label}")
        sources = identity.get("source_sha256")
        _require(isinstance(sources, dict) and bool(sources) and all(_digest(value) for value in sources.values())
                 and identity.get("prompt_source_fingerprint") == fingerprint(sources),
                 f"Challenge metric prompt identity mismatch: {label}")
        previous = identities.setdefault(row["metric"], identity)
        _require(previous == identity, f"Challenge metric settings vary within the selected run: {row['metric']}")

    audit_path = run / "judge_outputs.jsonl"
    audit = read_jsonl(audit_path)
    _require(bool(audit), "Missing raw challenge judge outputs")
    profiles = set()
    for row in audit:
        _require(row.get("model") == model and row.get("requested_judge_configuration") == configuration
                 and row.get("cache_policy") == 2
                 and row.get("configuration_provenance") == "requested_configuration_recorded",
                 "Raw challenge judge output model or configuration mismatch")
        _require(_digest(row.get("cache_key")) and _digest(row.get("judge_profile_fingerprint")),
                 "Raw challenge judge output lacks cache identity")
        profiles.add(row["judge_profile_fingerprint"])
        prompt = row.get("prompt")
        _require(isinstance(prompt, str) and bool(prompt)
                 and row.get("prompt_fingerprint") == fingerprint(prompt),
                 "Raw challenge judge prompt fingerprint mismatch")
        generations = row.get("generations")
        _require(isinstance(generations, list) and bool(generations)
                 and all(isinstance(generation, dict) for generation in generations),
                 "Raw challenge judge generations are missing")
        _require(_when(row.get("recorded_at")) >= _when(manifest["frozen_at"]),
                 "Raw challenge judge output predates the frozen test set")
    _require(len(profiles) == 1, "Raw challenge judge outputs contain different judge profiles")

    return {
        "challenge_judge_cases": len(dataset),
        "challenge_judge_score_rows": counts["score_rows"],
        "challenge_judge_measured_scores": counts["measured_scores"],
        "challenge_judge_skipped_scores": counts["skipped_scores"],
        "challenge_judge_undefined_scores": counts["undefined_scores"],
        "challenge_judge_calls": len(audit),
        "challenge_judge_model": model,
        "challenge_judge_model_name": evaluation["judge_model_name"],
        "challenge_judge_evaluation_directory": run.relative_to(root).as_posix(),
        "challenge_judging_provenance_verified": True,
    }
