"""Read-only validation of complete score coverage and aggregate integrity."""
from __future__ import annotations

from collections import Counter
import math


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _unique(rows, field, label):
    values = [row.get(field) for row in rows]
    _require(all(value is not None for value in values), f"Missing {label}")
    _require(len(values) == len(set(values)), f"Duplicate {label}")
    return {row[field]: row for row in rows}


def _finite_score(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value <= 1


def _same_aggregate(actual, expected, label):
    """Check every computed field, including counts, exclusions and intervals."""
    if isinstance(expected, dict):
        _require(isinstance(actual, dict), f"Missing aggregate: {label}")
        for key, value in expected.items():
            _require(key in actual, f"Missing aggregate: {label}.{key}")
            _same_aggregate(actual[key], value, f"{label}.{key}")
    elif isinstance(expected, list):
        _require(isinstance(actual, list) and len(actual) == len(expected), f"Invalid aggregate: {label}")
        for index, value in enumerate(expected):
            _same_aggregate(actual[index], value, f"{label}[{index}]")
    elif isinstance(expected, (int, float)):
        _require(isinstance(actual, (int, float)) and not isinstance(actual, bool)
                 and math.isfinite(actual) and math.isclose(actual, expected, rel_tol=1e-10, abs_tol=1e-12),
                 f"Aggregate mismatch: {label}")
    else:
        _require(actual == expected, f"Aggregate mismatch: {label}")


def validate_score_rows(dataset: list[dict], evaluation: dict) -> dict:
    """Validate the complete case/metric cross-product and recompute summaries."""
    from .evaluate import METRIC_NAMES, metric_eligibility, summarize_scores

    by_id = _unique(dataset, "id", "dataset question IDs")
    expected_pairs = {(case_id, metric) for case_id in by_id for metric in METRIC_NAMES}
    rows = evaluation.get("scores", [])
    pairs = [(row.get("id"), row.get("metric")) for row in rows]
    _require(len(pairs) == len(set(pairs)), "Duplicate question/metric score pair")
    _require(set(pairs) == expected_pairs, "Missing or unexpected question/metric score pair")
    _require(evaluation.get("selected_cases") == len(by_id)
             and evaluation.get("available_cases") == len(by_id), "Evaluation is incomplete or a smoke subset")
    _require(evaluation.get("status") == "complete", "Evaluation has not completed")
    for row in rows:
        label = f"{row['id']}/{row['metric']}"
        case = by_id[row["id"]]
        _require(row.get("question_type") == case.get("question_type"), f"Question type mismatch: {label}")
        _require(row.get("context_provenance") == case.get("context_provenance"), f"Context provenance mismatch: {label}")
        if "judge_model" in evaluation:
            _require(row.get("model") == evaluation["judge_model"], f"Judge model mismatch: {label}")
        if "ragas_version" in evaluation:
            _require(row.get("ragas_version") == evaluation["ragas_version"], f"Ragas version mismatch: {label}")
        status = row.get("status")
        _require(status in {"ok", "skipped", "undefined", "error"}, f"Invalid score status: {label}")
        _require(status != "error", f"Unresolved judge failure: {label}")
        eligible, _ = metric_eligibility(case, row["metric"])
        if status == "ok":
            _require(eligible, f"Inapplicable metric was scored: {label}")
            _require(_finite_score(row.get("score")), f"Score must be finite and within [0,1]: {label}")
        else:
            _require(row.get("score") is None and bool(row.get("reason")), f"Unscored observation lacks an explicit reason: {label}")
            _require((not eligible) if status == "skipped" else eligible,
                     f"Metric eligibility/status mismatch: {label}")
        if "excluded_raw_score" in row:
            _require(status == "skipped" and _finite_score(row["excluded_raw_score"])
                     and row.get("excluded_raw_status") == "ok", f"Invalid preserved raw score: {label}")
    counts = Counter(row["status"] for row in rows)
    legacy = [row for row in rows if row.get("configuration_provenance") == "legacy_configuration_unverified"]
    if legacy:
        _require(evaluation.get("judge_temperature") is None and evaluation.get("judge_max_completion_tokens") is None,
                 "Historical unverified judge settings must not be authenticated")
        _require(evaluation.get("legacy_measured_metric_observations") == sum(row["status"] == "ok" for row in legacy),
                 "Legacy measured-score count mismatch")
        _require(evaluation.get("legacy_excluded_raw_observations") == sum(row.get("excluded_raw_score") is not None for row in legacy),
                 "Legacy excluded-score count mismatch")
    for row in rows:
        if row.get("configuration_provenance") == "requested_configuration_recorded":
            _require(isinstance(row.get("requested_judge_configuration"), dict)
                     and row["requested_judge_configuration"] == evaluation.get("configured_judge_configuration"),
                     f"Recorded judge configuration mismatch: {row['id']}/{row['metric']}")
    _require(evaluation.get("measured_metric_observations") == counts["ok"], "Measured metric count mismatch")
    _require(evaluation.get("failed_metric_observations") == counts["error"], "Failed metric count mismatch")
    _require(evaluation.get("undefined_metric_observations", 0) == counts["undefined"], "Undefined metric count mismatch")
    metrics, groups = summarize_scores(rows)
    _require(set(evaluation.get("metrics", {})) == set(metrics), "Metric aggregate coverage mismatch")
    _require(set(evaluation.get("by_type", {})) == set(groups), "Question-type aggregate coverage mismatch")
    _same_aggregate(evaluation["metrics"], metrics, "metrics")
    _same_aggregate(evaluation["by_type"], groups, "by_type")
    return {"score_rows": len(rows), "measured_scores": counts["ok"],
            "skipped_scores": counts["skipped"], "undefined_scores": counts["undefined"]}
