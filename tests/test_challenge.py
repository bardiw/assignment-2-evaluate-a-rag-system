"""Frozen challenge collection preserves the baseline and the lifetime budget."""
import hashlib
import json
from pathlib import Path
import sqlite3

import httpx
import pytest

from literature_eval import challenge, cli
from literature_eval.client import BudgetExceeded, EndpointClient
from literature_eval.config import Settings
from literature_eval.storage import read_jsonl, write_json, write_jsonl


def benchmark(root):
    first = {"document_id": "doc-001", "title": "First Study", "category": "First topic",
             "url": "https://paper.invalid/first", "evidence_url": "https://paper.invalid/first/v1"}
    second = {"document_id": "doc-002", "title": "Second Study", "category": "Second topic",
              "url": "https://paper.invalid/second", "evidence_url": "https://paper.invalid/second/v1"}
    base = {"answerable": True, "question_type": "unnamed_detail", "reference": "Independent source claim.",
            "reference_contexts": ["Verified body section claim."],
            "reference_provenance": "Independent full-text paraphrase; section 3",
            "source_documents": [first]}
    cases = [{**base, "id": "C01", "user_input": "How does the mechanism use feedback?"},
             {**base, "id": "C02", "user_input": "Compare the two memory mechanisms.",
              "question_type": "unnamed_cross_document", "source_documents": [first, second]},
             {**base, "id": "C03", "user_input": "What confidence interval is reported?",
              "answerable": False, "reference": None, "question_type": "unreported_detail"}]
    write_jsonl(root / "data/challenge/testset.jsonl", cases)
    path = root / "data/challenge/testset.jsonl"
    write_json(root / "data/challenge/manifest.json", {
        "testset_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "frozen_at": "2020-01-01T00:00:00+00:00", "question_count": len(cases)})
    write_jsonl(root / "data/testset.jsonl", [{**base, "id": "Q01", "user_input": "Original question"}])
    write_jsonl(root / "results/dataset.jsonl", [{"id": "Q01", "response": "Original answer"}])
    write_json(root / "results/evaluation.json", {"judge_model": "original", "scores": ["original"]})
    return cases


def settings():
    return Settings(api_base_url="https://sut.invalid", api_key="private-test-key")


def fake_client(monkeypatch, calls, *, failed_control=False):
    def handler(request):
        calls.append(request)
        payload = json.loads(request.content)
        text = payload.get("query") or payload["messages"][0]["content"]
        chunks = [{"text": "A primary-source body passage.", "source": "001 - First Study.pdf", "page": 3}]
        if request.url.path.endswith("/context"):
            return httpx.Response(200, json={"query": text, "contexts": chunks})
        if failed_control and text.startswith("What confidence"):
            return httpx.Response(502, json={"error": "simulated gateway failure"})
        response = "I don't know." if text.startswith("Compare") else "The confidence interval is 0.1." if text.startswith("What confidence") else "A supported explanation."
        return httpx.Response(200, json={"choices": [{"message": {"content": response}}], "contexts": chunks})
    monkeypatch.setattr(challenge, "EndpointClient", lambda config, root, **kwargs: EndpointClient(
        config, root, transport=httpx.MockTransport(handler), sleep=lambda delay: None, **kwargs))


def test_frozen_hash_mismatch_fails_before_network_or_output(tmp_path, monkeypatch):
    benchmark(tmp_path)
    path = tmp_path / "data/challenge/testset.jsonl"
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    monkeypatch.setattr(challenge, "EndpointClient", lambda *a, **k: pytest.fail("No client before freeze validation"))
    with pytest.raises(ValueError, match="hash mismatch"):
        challenge.collect_challenge(tmp_path, settings())
    assert not (tmp_path / "results/challenge").exists()
    assert not (tmp_path / ".cache").exists()


def test_collection_isolated_resumable_and_shares_baseline_budget(tmp_path, monkeypatch):
    benchmark(tmp_path)
    protected = {path: path.read_bytes() for path in (tmp_path / "data/testset.jsonl",
                 tmp_path / "results/dataset.jsonl", tmp_path / "results/evaluation.json")}
    config = settings()
    with_client = EndpointClient(config, tmp_path, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"query": "baseline", "contexts": []})))
    with_client.request("/v1/context", {"query": "baseline"}, case_id="original")
    with_client.close()
    old_raw = (tmp_path / "data/raw/endpoint.jsonl").read_bytes()
    calls = []
    fake_client(monkeypatch, calls)
    assert len(challenge.collect_challenge(tmp_path, config, workers=1, limit=1)) == 1
    assert len(calls) == 2
    assert len(challenge.collect_challenge(tmp_path, config, workers=2)) == 3
    assert len(calls) == 6
    assert len(challenge.collect_challenge(tmp_path, config, workers=1, limit=1)) == 3
    assert len(calls) == 6
    assert (tmp_path / "data/raw/endpoint.jsonl").read_bytes().startswith(old_raw)
    assert all(path.read_bytes() == expected for path, expected in protected.items())
    assert len(read_jsonl(tmp_path / "results/challenge/endpoint.jsonl")) == 6
    connection = sqlite3.connect(tmp_path / ".cache/endpoint.sqlite3")
    try:
        assert connection.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 7
    finally:
        connection.close()


def test_summary_distinguishes_refusal_source_miss_and_unverified_control(tmp_path, monkeypatch):
    benchmark(tmp_path)
    calls = []
    fake_client(monkeypatch, calls)
    challenge.collect_challenge(tmp_path, settings(), workers=1)
    result = challenge.summarize_challenge(tmp_path)
    assert result["collection_status"] == "complete"
    assert result["answerable_exact_refusals"] == ["C02"]
    assert result["source_coverage"] == {"eligible_collected_cases": 2,
                                         "any_expected_source_hits": 2, "all_expected_source_hits": 1}
    assert result["controls"]["non_refusal_responses_requiring_source_review"] == ["C03"]
    assert "accuracy" not in result and "success_rate" not in result["controls"]
    assert result["frozen_before_first_request"] is True
    assert result["endpoint_attempts"] == 6
    assert result["sampling"]["additional_titles"] == 1
    assert result["sampling"]["additional_categories"] == ["Second topic"]


def test_no_response_is_not_a_control_refusal_or_success(tmp_path, monkeypatch):
    benchmark(tmp_path)
    calls = []
    fake_client(monkeypatch, calls, failed_control=True)
    challenge.collect_challenge(tmp_path, settings(), workers=1)
    result = challenge.summarize_challenge(tmp_path)
    assert result["collection_status"] == "partial"
    assert result["controls"]["no_response"] == ["C03"]
    assert result["controls"]["exact_refusals"] == []
    assert result["controls"]["non_refusal_responses_requiring_source_review"] == []


def test_summary_rejects_answer_tampering_against_raw_response(tmp_path, monkeypatch):
    benchmark(tmp_path)
    calls = []
    fake_client(monkeypatch, calls)
    challenge.collect_challenge(tmp_path, settings(), workers=1, limit=1)
    path = tmp_path / "results/challenge/dataset.jsonl"
    rows = read_jsonl(path)
    rows[0]["response"] = "An invented replacement answer."
    write_jsonl(path, rows)
    with pytest.raises(ValueError, match="differs from its raw observation"):
        challenge.summarize_challenge(tmp_path)


def test_shared_budget_exhaustion_preserves_completed_case_checkpoint(tmp_path, monkeypatch):
    benchmark(tmp_path)
    calls = []
    fake_client(monkeypatch, calls)
    with pytest.raises(BudgetExceeded):
        challenge.collect_challenge(tmp_path, settings(), workers=1, budget=2)
    assert len(calls) == 2
    assert [row["id"] for row in read_jsonl(tmp_path / "results/challenge/dataset.jsonl")] == ["C01"]
    assert len(read_jsonl(tmp_path / "results/challenge/endpoint.jsonl")) == 2


def test_rebuilt_manifest_cannot_relabel_saved_responses(tmp_path, monkeypatch):
    benchmark(tmp_path)
    calls = []
    fake_client(monkeypatch, calls)
    challenge.collect_challenge(tmp_path, settings(), workers=1, limit=1)
    path = tmp_path / "data/challenge/testset.jsonl"
    rows = read_jsonl(path)
    rows[0]["reference"] = "Changed after seeing output."
    write_jsonl(path, rows)
    manifest_path = path.with_name("manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["testset_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    write_json(manifest_path, manifest)
    with pytest.raises(ValueError, match="changed after collection"):
        challenge.collect_challenge(tmp_path, settings(), workers=1)
    assert len(calls) == 2


def test_uncollected_summary_does_not_invent_test_outcomes(tmp_path):
    benchmark(tmp_path)
    result = challenge.summarize_challenge(tmp_path)
    assert result["collection_status"] == "uncollected"
    assert result["collected_cases"] == result["nonempty_response_cases"] == 0
    assert result["uncollected_cases"] == ["C01", "C02", "C03"]
    assert result["frozen_before_first_request"] is None
    assert result["controls"]["collected"] == 0


def test_cli_exposes_challenge_actions_without_loading_baseline_evaluation(tmp_path, monkeypatch, capsys):
    benchmark(tmp_path)
    monkeypatch.setattr(cli.Settings, "load", lambda root: Settings())
    assert cli.main(["--root", str(tmp_path), "challenge", "summarize"]) == 0
    assert "0/3" in capsys.readouterr().out
