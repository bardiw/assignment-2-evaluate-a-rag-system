"""Offline checks for evaluation applicability and missing data."""
from types import SimpleNamespace
from copy import deepcopy
import asyncio

import pytest

from literature_eval.evaluate import is_claim_free_refusal, metric_eligibility, summarize_scores


def settings(**changes):
    values = {"judge_model": "test-judge", "judge_base_url": "https://judge.invalid",
              "judge_api_key": "private-test-key", "judge_timeout": 1,
              "secret_values": lambda: ["private-test-key"]}
    values.update(changes)
    return SimpleNamespace(**values)


def fake_metric_calls(monkeypatch, calls):
    """Use real metric constructors but replace the scoring/network boundary."""
    from literature_eval import evaluate as evaluation
    from ragas.metrics import (Faithfulness, FactualCorrectness,
                               LLMContextPrecisionWithReference, LLMContextRecall)

    async def score(self, *args, **kwargs):
        calls.append(self.name)
        return 0.5

    for metric in (Faithfulness, FactualCorrectness, LLMContextPrecisionWithReference, LLMContextRecall):
        monkeypatch.setattr(metric, "single_turn_ascore", score)
    monkeypatch.setattr(evaluation, "_make_judge", lambda *args: (None, SimpleNamespace(close=lambda: None)))


def legacy_rows(record, judge_settings):
    """Create the exact historical policy-1 format to test backward compatibility."""
    from literature_eval import evaluate as evaluation
    from literature_eval.storage import fingerprint
    rows = []
    for name in evaluation.METRIC_NAMES:
        identity = {"policy": 1, "ragas": evaluation.version("ragas"),
                    "model": judge_settings.judge_model,
                    "server": fingerprint(judge_settings.judge_base_url), "metric": name,
                    "sample": {k: record.get(k) for k in (
                        "id", "user_input", "response", "retrieved_contexts", "reference",
                        "answerable", "context_provenance")}}
        rows.append({"id": record["id"], "question_type": record["question_type"],
                     "metric": name, "model": judge_settings.judge_model,
                     "ragas_version": evaluation.version("ragas"),
                     "cache_key": fingerprint(identity), "score": 0.5, "status": "ok",
                     "context_provenance": "generation_response"})
    return rows


def sample(**changes):
    value = {"response": "A fact.", "retrieved_contexts": ["A fact."],
             "context_provenance": "generation_response", "reference": "A fact.",
             "answerable": True}
    value.update(changes)
    return value


def test_replacement_judge_scores_are_fresh_and_resume_independently(tmp_path, monkeypatch):
    from literature_eval import evaluate as evaluation
    from literature_eval.storage import read_jsonl, write_jsonl
    record = sample(id="case", user_input="Question?", question_type="single")
    original = legacy_rows(record, settings(judge_model="original-judge"))
    original_path = tmp_path / "original" / "metric_scores.jsonl"
    write_jsonl(original_path, original)
    original_bytes = original_path.read_bytes()
    calls = []
    fake_metric_calls(monkeypatch, calls)
    replacement = settings(judge_model="replacement-judge",
                           resolved_judge_model_name="Qwen3.8-27B")
    first = evaluation.evaluate_dataset([record], tmp_path / "replacement", replacement)
    assert len(calls) == 4
    assert first["judge_model"] == "replacement-judge"
    assert first["judge_model_name"] == "Qwen3.8-27B"
    assert first["legacy_measured_metric_observations"] == 0
    original_keys = {row["cache_key"] for row in original}
    assert all(row["cache_key"] not in original_keys for row in first["scores"])
    second = evaluation.evaluate_dataset([record], tmp_path / "replacement", replacement)
    assert len(calls) == 4
    assert second["metrics"] == first["metrics"]
    assert original_path.read_bytes() == original_bytes
    assert all(row["model"] == "replacement-judge"
               for row in read_jsonl(tmp_path / "replacement" / "metric_scores.jsonl"))


def test_different_judge_cannot_replace_existing_run(tmp_path, monkeypatch):
    import pytest
    from literature_eval import evaluate as evaluation
    from literature_eval.storage import write_jsonl
    record = sample(id="case", user_input="Question?", question_type="single")
    output = tmp_path / "results"
    original = legacy_rows(record, settings(judge_model="original-judge"))
    write_jsonl(output / "metric_scores.jsonl", original)
    original_bytes = (output / "metric_scores.jsonl").read_bytes()
    monkeypatch.setattr(evaluation, "_make_judge", lambda *args: (_ for _ in ()).throw(AssertionError("No judge calls")))
    with pytest.raises(ValueError, match="different judge"):
        evaluation.evaluate_dataset([record], output, settings(judge_model="replacement-judge"))
    assert (output / "metric_scores.jsonl").read_bytes() == original_bytes
    assert not (output / "evaluation.json").exists()


def test_unresolved_judge_does_not_create_results(tmp_path):
    import pytest
    from literature_eval import evaluate as evaluation
    with pytest.raises(ValueError, match="real Lehmus judge model ID"):
        evaluation.evaluate_dataset([], tmp_path / "unwritten", settings(judge_model=""))
    assert not (tmp_path / "unwritten").exists()


def test_legacy_replay_cannot_inherit_new_configuration_display_name(tmp_path, monkeypatch):
    from literature_eval import evaluate as evaluation
    from literature_eval.storage import write_jsonl
    record = sample(id="case", user_input="Question?", question_type="single")
    configured = settings(judge_model="azsydsttjnlbfjbgqnwd", judge_model_name="Qwen3.8-27B")
    write_jsonl(tmp_path / "metric_scores.jsonl", legacy_rows(record, configured))
    monkeypatch.setattr(evaluation, "_make_judge", lambda *args: (_ for _ in ()).throw(AssertionError("No judge calls")))
    result = evaluation.evaluate_dataset([record], tmp_path, configured)
    assert result["judge_model_name"] == "GPT OSS 120B"


def test_grounding_is_not_inferred_from_independent_retrieval():
    eligible, reason = metric_eligibility(sample(context_provenance="retrieval_only"), "faithfulness")
    assert not eligible
    assert "independent retrieval" in reason
    assert metric_eligibility(sample(), "faithfulness") == (True, None)


def test_unanswerable_cases_do_not_contaminate_reference_metrics():
    for metric in ("factual_correctness", "context_precision", "context_recall"):
        assert not metric_eligibility(sample(answerable=False), metric)[0]
        assert not metric_eligibility(sample(reference=None), metric)[0]
    # A generated unsupported assertion on an unanswerable case remains eligible
    # for the grounding metric if actual generation contexts were supplied.
    assert metric_eligibility(sample(answerable=False, reference=None), "faithfulness")[0]


def test_claim_free_refusals_have_no_grounding_denominator_but_still_fail_answerable_cases():
    for response in ("I don't know.", "I don’t know!", "I do not know.", "En tiedä."):
        assert is_claim_free_refusal(response)
        assert not metric_eligibility(sample(response=response), "faithfulness")[0]
        assert metric_eligibility(sample(response=response), "factual_correctness")[0]
    for response in ("I don't know. ReAct uses no reasoning.", "I cannot answer because the paper has no experiments."):
        assert not is_claim_free_refusal(response)
        assert metric_eligibility(sample(response=response), "faithfulness")[0]


def test_failed_and_missing_scores_are_not_treated_as_zero():
    rows = [
        {"metric": "faithfulness", "question_type": "single", "status": "ok", "score": 1.0},
        {"metric": "faithfulness", "question_type": "single", "status": "error", "score": None},
        {"metric": "faithfulness", "question_type": "multi", "status": "skipped", "score": None},
        {"metric": "factual_correctness", "question_type": "single", "status": "ok", "score": 0.0},
    ]
    metrics, groups = summarize_scores(rows)
    assert metrics["faithfulness"]["mean"] == 1.0
    assert metrics["faithfulness"]["failed_count"] == 1
    assert metrics["faithfulness"]["skipped_count"] == 1
    assert metrics["factual_correctness"]["mean"] == 0.0
    assert metrics["context_recall"]["mean"] is None
    assert groups["multi"]["faithfulness"]["mean"] is None


def test_checkpoint_resume_makes_no_judge_calls_and_preserves_undefined(tmp_path, monkeypatch):
    from literature_eval import evaluate as evaluation
    from ragas.metrics import (Faithfulness, FactualCorrectness,
                               LLMContextPrecisionWithReference, LLMContextRecall)

    calls = []

    def scorer(value=None, error=None):
        async def score(self, *args, **kwargs):
            calls.append(self.name)
            if error:
                raise error
            return value
        return score

    monkeypatch.setattr(Faithfulness, "single_turn_ascore", scorer(float("nan")))
    monkeypatch.setattr(FactualCorrectness, "single_turn_ascore", scorer(0.4))
    monkeypatch.setattr(LLMContextPrecisionWithReference, "single_turn_ascore", scorer(0.5))
    monkeypatch.setattr(LLMContextRecall, "single_turn_ascore", scorer(error=TimeoutError("judge timed out")))
    monkeypatch.setattr(evaluation, "_make_judge", lambda *args: (None, SimpleNamespace(close=lambda: None)))
    settings = SimpleNamespace(judge_model="test-judge", judge_base_url="https://judge.invalid",
                               judge_api_key="private-test-key", judge_timeout=1,
                               secret_values=lambda: ["private-test-key"])
    records = [sample(id="test-case", user_input="A question?", question_type="single")]
    first = evaluation.evaluate_dataset(records, tmp_path / "results", settings)
    assert len(calls) == 4
    assert first["measured_metric_observations"] == 2
    assert first["failed_metric_observations"] == 1
    assert first["undefined_metric_observations"] == 1
    assert first["metrics"]["faithfulness"]["mean"] is None
    assert first["metrics"]["faithfulness"]["undefined_count"] == 1

    def should_not_make_judge(*args):
        raise AssertionError("Resuming unchanged completed metrics must not initialize a network judge")

    monkeypatch.setattr(evaluation, "_make_judge", should_not_make_judge)
    second = evaluation.evaluate_dataset(records, tmp_path / "results", settings)
    assert len(calls) == 4
    assert second["metrics"] == first["metrics"]


def test_refusal_exclusion_preserves_original_raw_score_on_replay(tmp_path, monkeypatch):
    from literature_eval import evaluate as evaluation
    from literature_eval.storage import read_jsonl, write_jsonl

    settings = SimpleNamespace(judge_model="test-judge", judge_base_url="",
                               judge_api_key="", judge_timeout=1,
                               secret_values=lambda: [])
    records = [sample(id="refusal", user_input="Question?", response="I don't know.",
                      answerable=False, reference=None, question_type="unanswerable")]
    output = tmp_path / "results"
    initial = evaluation.evaluate_dataset(records, output, settings)
    checkpoint = output / "metric_scores.jsonl"
    rows = read_jsonl(checkpoint)
    for row in rows:
        if row["metric"] == "faithfulness":
                    row.update(status="ok", score=0.0, recorded_at="2026-11-26T00:00:00+00:00")
    write_jsonl(checkpoint, rows)
    for _ in range(2):
        result = evaluation.evaluate_dataset(records, output, settings)
        grounding = next(row for row in result["scores"] if row["metric"] == "faithfulness")
        assert grounding["status"] == "skipped"
        assert grounding["score"] is None
        assert grounding["excluded_raw_score"] == 0.0
        assert grounding["excluded_raw_status"] == "ok"
        assert result["metrics"]["faithfulness"]["valid_count"] == 0
        assert result["metrics"]["faithfulness"]["skipped_count"] == 1
        assert result["metrics"]["faithfulness"]["including_excluded_raw_mean"] == 0.0
        assert result["metrics"]["faithfulness"]["including_excluded_raw_count"] == 1


def test_legacy_replay_preserves_identities_without_claiming_current_temperature(tmp_path, monkeypatch):
    from literature_eval import evaluate as evaluation
    from literature_eval.storage import read_jsonl, write_jsonl
    judge_settings = settings()
    record = sample(id="historical", user_input="Question?", question_type="single")
    historical = legacy_rows(record, judge_settings)
    write_jsonl(tmp_path / "metric_scores.jsonl", historical)

    def forbidden(*args):
        raise AssertionError("A legacy migration must not initialize a network judge")

    monkeypatch.setattr(evaluation, "_make_judge", forbidden)
    result = evaluation.evaluate_dataset([record], tmp_path, judge_settings)
    assert result["judge_temperature"] is None
    assert result["judge_max_completion_tokens"] is None
    assert result["configured_judge_temperature"] == 0
    assert result["judge_configuration_status"] == "legacy_configuration_unverified"
    assert result["legacy_measured_metric_observations"] == 4
    assert result["configuration_warnings"]
    assert {row["cache_key"] for row in result["scores"]} == {row["cache_key"] for row in historical}
    assert len(read_jsonl(tmp_path / "metric_scores.jsonl")) == 4
    for row in result["scores"]:
        assert row["score"] == 0.5
        assert row["configuration_provenance"] == "legacy_configuration_unverified"
        assert row["requested_judge_configuration"] is None
        assert row["metric_identity"] is None


def test_require_recorded_configuration_does_not_promote_legacy_measurements(tmp_path, monkeypatch):
    from literature_eval import evaluate as evaluation
    from literature_eval.storage import read_jsonl, write_jsonl
    judge_settings = settings()
    record = sample(id="historical", user_input="Question?", question_type="single")
    original = legacy_rows(record, judge_settings)
    write_jsonl(tmp_path / "metric_scores.jsonl", original)
    calls = []
    fake_metric_calls(monkeypatch, calls)
    result = evaluation.evaluate_dataset([record], tmp_path, judge_settings, reuse_legacy_cache=False)
    assert len(calls) == 4
    assert result["legacy_measured_metric_observations"] == 0
    assert result["recorded_configuration_metric_observations"] == 4
    assert result["judge_temperature"] == 0
    assert all(row["cache_policy"] == 2 for row in result["scores"])
    assert not ({row["cache_key"] for row in result["scores"]} & {row["cache_key"] for row in original})
    assert len(read_jsonl(tmp_path / "metric_scores.jsonl")) == 8


def test_future_cache_binds_judge_settings_parameters_and_prompt_source(tmp_path, monkeypatch):
    from literature_eval import evaluate as evaluation
    calls = []
    fake_metric_calls(monkeypatch, calls)
    record = sample(id="future", user_input="Question?", question_type="single")
    judge_settings = settings()
    first = evaluation.evaluate_dataset([record], tmp_path, judge_settings)
    assert len(calls) == 4
    assert first["judge_configuration_status"] == "requested_configuration_recorded"
    evaluation.evaluate_dataset([record], tmp_path, judge_settings)
    assert len(calls) == 4, "An unchanged future profile must replay without calls"

    original_configuration = evaluation._judge_configuration

    def changed_configuration(value):
        profile = original_configuration(value)
        profile["temperature"] = 0.2
        return profile

    monkeypatch.setattr(evaluation, "_judge_configuration", changed_configuration)
    changed = evaluation.evaluate_dataset([record], tmp_path, judge_settings)
    assert len(calls) == 8, "Changed generation settings must invalidate all four metric results"
    assert changed["judge_temperature"] == 0.2
    monkeypatch.setattr(evaluation, "_judge_configuration", original_configuration)

    parameters = deepcopy(evaluation.METRIC_PARAMETERS)
    parameters["factual_correctness"]["mode"] = "precision"
    monkeypatch.setattr(evaluation, "METRIC_PARAMETERS", parameters)
    changed = evaluation.evaluate_dataset([record], tmp_path, judge_settings)
    assert len(calls) == 9, "Changed constructor parameters must invalidate the affected metric"
    factual = next(row for row in changed["scores"] if row["metric"] == "factual_correctness")
    assert factual["metric_identity"]["parameters"]["mode"] == "precision"

    # Source edits must invalidate the cache even when versions and parameters match.
    original_distribution = evaluation.distribution
    real_package = original_distribution("ragas")
    replacement = tmp_path / "changed_faithfulness.py"
    replacement.write_bytes(real_package.locate_file("ragas/metrics/_faithfulness.py").read_bytes() + b"\n# changed prompt source\n")

    class ModifiedSource:
        def locate_file(self, path):
            return replacement if path == "ragas/metrics/_faithfulness.py" else real_package.locate_file(path)

    monkeypatch.setattr(evaluation, "distribution", lambda name: ModifiedSource())
    changed = evaluation.evaluate_dataset([record], tmp_path, judge_settings)
    assert len(calls) == 11, "A changed shared prompt source must invalidate faithfulness and factual correctness"
    assert changed["metrics"]["context_recall"]["valid_count"] == 1


def test_legacy_refusal_raw_score_stays_historical_after_applicability_audit(tmp_path, monkeypatch):
    from literature_eval import evaluate as evaluation
    from literature_eval.storage import write_jsonl
    judge_settings = settings()
    record = sample(id="refusal", user_input="Question?", question_type="single", response="I don't know.")
    original = legacy_rows(record, judge_settings)
    original[0]["score"] = 0.0
    write_jsonl(tmp_path / "metric_scores.jsonl", original)
    monkeypatch.setattr(evaluation, "_make_judge", lambda *args: (_ for _ in ()).throw(AssertionError("No judge calls")))
    for _ in range(2):
        result = evaluation.evaluate_dataset([record], tmp_path, judge_settings)
        faith = next(row for row in result["scores"] if row["metric"] == "faithfulness")
        assert faith["status"] == "skipped"
        assert faith["excluded_raw_score"] == 0.0
        assert faith["cache_key"] == original[0]["cache_key"]
        assert faith["configuration_provenance"] == "legacy_configuration_unverified"
        assert result["legacy_measured_metric_observations"] == 3
        assert result["legacy_excluded_raw_observations"] == 1


def test_future_generation_cache_cannot_relabel_legacy_outputs(tmp_path, monkeypatch):
    from literature_eval import evaluate as evaluation
    from literature_eval.storage import fingerprint, read_jsonl
    from langchain_core.outputs import Generation
    monkeypatch.setenv("RAGAS_DO_NOT_TRACK", "true")
    output = tmp_path / "results"
    output.mkdir()
    judge, store = evaluation._make_judge(settings(), tmp_path / "cache", output)
    try:
        prompt, llm_string = "test prompt", "test serialized model"
        cache = judge.langchain_llm.cache
        store.set(fingerprint({"prompt": prompt, "model": llm_string}), [Generation(text="legacy")])
        assert cache.lookup(prompt, llm_string) is None
        cache.update(prompt, llm_string, [Generation(text="recorded")])
        assert cache.lookup(prompt, llm_string)[0].text == "recorded"
        audit = read_jsonl(output / "judge_outputs.jsonl")
        assert len(audit) == 1
        assert audit[0]["cache_policy"] == 2
        assert audit[0]["requested_judge_configuration"]["temperature"] == 0
        assert audit[0]["requested_judge_configuration"]["wrapper_bypass_temperature"] is True
        assert audit[0]["prompt_fingerprint"] == fingerprint(prompt)
    finally:
        store.close()


@pytest.mark.parametrize("metadata_location,reason", [
    ("generation_info", "length"), ("generation_info", "content_filter"),
    ("response_metadata", "length"), ("response_metadata", "max_tokens"),
    ("normalized_finish_reason", "length"), ("response_status", "incomplete"),
])
def test_generation_cache_retries_incomplete_outputs_and_preserves_completed_hits(
        tmp_path, monkeypatch, metadata_location, reason):
    from literature_eval import evaluate as evaluation
    from literature_eval.storage import read_jsonl
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration

    monkeypatch.setenv("RAGAS_DO_NOT_TRACK", "true")
    output = tmp_path / "results"
    output.mkdir()
    judge, store = evaluation._make_judge(settings(), tmp_path / "cache", output)
    try:
        cache = judge.langchain_llm.cache
        llm_string = "same selected model and 4096-token profile"
        metadata = {"finish_reason": reason}
        partial = ChatGeneration(message=AIMessage(content="Truncated judgment"))
        if metadata_location == "generation_info":
            partial.generation_info = metadata
        elif metadata_location == "normalized_finish_reason":
            partial.generation_info = {"normalized_finish_reason": reason}
        else:
            field = "status" if metadata_location == "response_status" else "finish_reason"
            partial.message.response_metadata = {field: reason}
        complete = ChatGeneration(message=AIMessage(content="Complete judgment"),
                                  generation_info={"finish_reason": "stop"})
        cache.update("completed prompt", llm_string, [complete])
        cache.update("retry prompt", llm_string, [partial])
        audit_path = output / "judge_outputs.jsonl"
        before = audit_path.read_bytes()

        assert cache.lookup("completed prompt", llm_string) == [complete]
        assert cache.lookup("retry prompt", llm_string) is None
        assert asyncio.run(cache.alookup("retry prompt", llm_string)) is None
        assert audit_path.read_bytes() == before, "A cache lookup must retain the original raw attempts"

        cache.update("retry prompt", llm_string, [complete])
        assert cache.lookup("retry prompt", llm_string) == [complete]
        audit = read_jsonl(audit_path)
        assert len(audit) == 3
        assert audit[1]["cache_key"] == audit[2]["cache_key"]
        assert audit[1]["generations"][0]["text"] == "Truncated judgment"
        assert audit[2]["generations"][0]["text"] == "Complete judgment"
        assert all(row["requested_judge_configuration"]["max_completion_tokens"] == 4096 for row in audit)
    finally:
        store.close()


def test_completion_budget_changes_metric_cache_identity_and_keeps_default_profile(tmp_path, monkeypatch):
    from literature_eval import evaluate as evaluation
    from literature_eval.storage import read_jsonl

    calls = []
    fake_metric_calls(monkeypatch, calls)
    record = sample(id="token-budget", user_input="Question?", question_type="single")
    original_settings = settings()
    original = evaluation.evaluate_dataset([record], tmp_path, original_settings)
    expanded_settings = settings(judge_max_completion_tokens=8192)
    expanded = evaluation.evaluate_dataset([record], tmp_path, expanded_settings)
    assert len(calls) == 8
    assert original["judge_max_completion_tokens"] == 4096
    assert expanded["judge_max_completion_tokens"] == 8192
    assert not ({row["cache_key"] for row in original["scores"]}
                & {row["cache_key"] for row in expanded["scores"]})
    assert len(read_jsonl(tmp_path / "metric_scores.jsonl")) == 8
    replay = evaluation.evaluate_dataset([record], tmp_path, expanded_settings)
    assert len(calls) == 8
    assert replay["scores"] == expanded["scores"]
    assert evaluation._judge_configuration(original_settings)["max_completion_tokens"] == 4096


@pytest.mark.parametrize("budget", [0, -1, True, 8192.5, "8192"])
def test_invalid_direct_token_budget_fails_before_output_writes(tmp_path, budget):
    from literature_eval import evaluate as evaluation

    output = tmp_path / "invalid-run"
    record = sample(id="token-budget", user_input="Question?", question_type="single")
    with pytest.raises(ValueError, match="positive integer"):
        evaluation.evaluate_dataset([record], output, settings(judge_max_completion_tokens=budget))
    assert not output.exists()
