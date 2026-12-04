"""Regression checks for stale archives, score coverage and aggregate integrity."""
import copy

import pytest

from literature_eval.evaluate import METRIC_NAMES, summarize_scores
from literature_eval.package import package_submission
from scripts.check_submission import validate_archive, validate_score_rows


def observations():
    dataset = [{"id": case_id, "question_type": "mechanism", "response": "A supported explanation.",
                "user_input": "Explain the mechanism.", "reference": "A supported explanation.",
                "answerable": True, "retrieved_contexts": ["A supported explanation."],
                "context_provenance": "generation_response"} for case_id in ("Q1", "Q2")]
    scores = [{"id": case["id"], "question_type": case["question_type"], "metric": metric,
               "status": "ok", "score": 0.5, "context_provenance": case["context_provenance"]}
              for case in dataset for metric in METRIC_NAMES]
    metrics, groups = summarize_scores(scores)
    evaluation = {"status": "complete", "selected_cases": 2, "available_cases": 2,
                  "scores": scores, "metrics": metrics, "by_type": groups,
                  "measured_metric_observations": 8, "failed_metric_observations": 0,
                  "undefined_metric_observations": 0}
    return dataset, evaluation


def test_score_cross_product_accepts_complete_observations():
    dataset, evaluation = observations()
    assert validate_score_rows(dataset, evaluation)["measured_scores"] == 8


def test_duplicate_pair_is_rejected_even_when_row_count_is_unchanged():
    dataset, evaluation = observations()
    evaluation["scores"][0] = copy.deepcopy(evaluation["scores"][1])
    assert len(evaluation["scores"]) == 8
    with pytest.raises(ValueError, match="Duplicate question/metric"):
        validate_score_rows(dataset, evaluation)


def test_tampered_aggregate_is_rejected():
    dataset, evaluation = observations()
    evaluation["metrics"]["faithfulness"]["mean"] = 0.123
    with pytest.raises(ValueError, match="Aggregate mismatch"):
        validate_score_rows(dataset, evaluation)


@pytest.mark.parametrize("value", [float("nan"), 1.1, -0.1])
def test_invalid_scores_are_rejected(value):
    dataset, evaluation = observations()
    evaluation["scores"][0]["score"] = value
    with pytest.raises(ValueError, match="finite and within"):
        validate_score_rows(dataset, evaluation)


def test_internally_valid_but_stale_archive_is_rejected(tmp_path):
    readme = tmp_path / "README.md"
    readme.write_text("First version", encoding="utf-8")
    archive = package_submission(tmp_path, tmp_path / "dist" / "submission.zip", [])
    assert validate_archive(tmp_path, archive)["archive_matches_workspace"] is True
    readme.write_text("Changed after packaging", encoding="utf-8")
    with pytest.raises(ValueError, match="differs from current workspace"):
        validate_archive(tmp_path, archive)


def test_legacy_temperature_cannot_be_retroactively_authenticated():
    dataset, evaluation = observations()
    evaluation["scores"][0]["configuration_provenance"] = "legacy_configuration_unverified"
    evaluation.update(judge_temperature=0, judge_max_completion_tokens=None,
                      legacy_measured_metric_observations=1, legacy_excluded_raw_observations=0)
    with pytest.raises(ValueError, match="Historical unverified"):
        validate_score_rows(dataset, evaluation)


