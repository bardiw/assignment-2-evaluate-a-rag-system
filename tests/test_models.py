"""Migration checks at the catalogue, configuration and CLI boundaries."""
from dataclasses import replace
import json

import httpx
import pytest

from literature_eval import cli, models
from literature_eval.config import Settings


def configured(**changes):
    settings = Settings(judge_base_url="https://judge.invalid/v1",
                        judge_api_key="private-test-key")
    return replace(settings, **changes)


def catalogue(monkeypatch, rows):
    monkeypatch.setattr(models, "list_judge_models", lambda settings: rows)


def transport(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(models.httpx, "Client", lambda **kwargs: client(
        transport=httpx.MockTransport(handler), **kwargs))


def test_replacement_display_name_resolves_to_available_opaque_id(monkeypatch):
    catalogue(monkeypatch, [{"id": "replacement-primary-id", "name": "Gemma 4 31B"}])
    original = configured()
    selected = models.resolve_judge(original)
    assert selected.judge_model == "replacement-primary-id"
    assert selected.resolved_judge_model_name == "Gemma 4 31B"
    assert original.judge_model == ""


def test_explicit_id_takes_precedence_and_records_actual_catalogue_name(monkeypatch):
    catalogue(monkeypatch, [
        {"id": "replacement-primary-id", "name": "Qwen3.8-27B"},
        {"id": "replacement-flash-id", "name": "Qwen3.8-Flash-Next-NVFP4"},
    ])
    selected = models.resolve_judge(configured(judge_model="replacement-flash-id"))
    assert selected.judge_model == "replacement-flash-id"
    assert selected.judge_model_name == "Qwen3.8-Flash-Next-NVFP4"
    assert selected.resolved_judge_model_name == "Qwen3.8-Flash-Next-NVFP4"


def test_missing_replacement_does_not_fall_back_to_old_or_optional_model(monkeypatch):
    catalogue(monkeypatch, [
        {"id": model_id, "name": name} for model_id, name in models.LEGACY_JUDGE_NAMES.items()
    ] + [{"id": "replacement-small-id", "name": "Qwen3.8-27B"}])
    with pytest.raises(ValueError, match="not available"):
        models.resolve_judge(configured(judge_small_model="replacement-small-id"))


@pytest.mark.parametrize("selection", [*models.LEGACY_JUDGE_NAMES, *models.LEGACY_JUDGE_NAMES.values()])
def test_legacy_selection_is_rejected_before_catalogue_request(monkeypatch, selection):
    def forbidden(settings):
        raise AssertionError("Legacy configurations must be caught before network access")
    monkeypatch.setattr(models, "list_judge_models", forbidden)
    with pytest.raises(ValueError, match="Legacy judges are disabled for new evaluations"):
        models.resolve_judge(configured(judge_model=selection))


def test_ambiguous_replacement_name_requires_explicit_id(monkeypatch):
    catalogue(monkeypatch, [
        {"id": "deployment-one", "name": "Gemma 4 31B"},
        {"id": "deployment-two", "name": "Gemma 4 31B"},
    ])
    with pytest.raises(ValueError, match="ambiguous"):
        models.resolve_judge(configured())


def test_catalogue_get_sends_auth_and_returns_only_public_identity(monkeypatch):
    def handler(request):
        assert request.method == "GET"
        assert str(request.url) == "https://judge.invalid/v1/models"
        assert request.headers["Authorization"] == "Bearer private-test-key"
        return httpx.Response(200, json={"data": [{
            "id": "replacement-primary-id", "display_name": "Qwen3.8-27B",
            "name": "provider-internal-name", "private_metadata": "do not return",
        }]})
    transport(monkeypatch, handler)
    assert models.list_judge_models(configured()) == [
        {"id": "replacement-primary-id", "name": "Qwen3.8-27B"}
    ]


@pytest.mark.parametrize("payload", [[], {}, {"data": {}}, {"data": [None]},
                                     {"data": [{"id": " "}]}, {"data": [{"id": 42}]}])
def test_malformed_catalogue_is_rejected(monkeypatch, payload):
    transport(monkeypatch, lambda request: httpx.Response(200, json=payload))
    with pytest.raises(ValueError, match="data list with nonempty model IDs"):
        models.list_judge_models(configured())


def test_catalogue_rejects_plain_http_before_sending_credentials(monkeypatch):
    def forbidden(**kwargs):
        raise AssertionError("No credentials may be sent over plain HTTP")
    monkeypatch.setattr(models.httpx, "Client", forbidden)
    with pytest.raises(ValueError, match="HTTPS"):
        models.list_judge_models(configured(judge_base_url="http://judge.invalid/v1"))


def test_catalogue_connection_error_redacts_endpoint_and_key(monkeypatch):
    settings = configured()
    def handler(request):
        raise httpx.ConnectError(f"Cannot reach {settings.judge_base_url}; key={settings.judge_api_key}")
    transport(monkeypatch, handler)
    with pytest.raises(ValueError) as failure:
        models.list_judge_models(settings)
    message = str(failure.value)
    assert "Cannot read Lehmus model catalogue" in message
    assert settings.judge_base_url not in message
    assert settings.judge_api_key not in message
    assert "[REDACTED]" in message


def test_defaults_target_replacements_without_guessing_ids(tmp_path, monkeypatch):
    for key in ("JUDGE_MODEL", "JUDGE_MODEL_NAME", "JUDGE_SMALL_MODEL", "JUDGE_SMALL_MODEL_NAME"):
        monkeypatch.delenv(key, raising=False)
    settings = Settings.load(tmp_path)
    assert settings.judge_model == settings.judge_small_model == ""
    assert settings.judge_model_name == "Gemma 4 31B"
    assert settings.judge_small_model_name == "Gemma 4 31B"


def test_existing_environment_takes_precedence_over_dotenv(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("JUDGE_MODEL=dotenv-id\nJUDGE_MODEL_NAME=Dotenv name\n", encoding="utf-8")
    monkeypatch.setenv("JUDGE_MODEL", "environment-id")
    monkeypatch.setenv("JUDGE_MODEL_NAME", "Environment name")
    settings = Settings.load(tmp_path)
    assert settings.judge_model == "environment-id"
    assert settings.judge_model_name == "Environment name"


def test_changed_judge_gets_separate_safe_default_directory(tmp_path):
    original = tmp_path / "results"
    original.mkdir()
    evidence = original / "evaluation.json"
    evidence.write_text(json.dumps({"judge_model": "original-judge-id"}), encoding="utf-8")
    before = evidence.read_bytes()
    selected = configured(judge_model="replacement-primary-id")
    destination = models.default_judge_output(tmp_path, selected)
    assert destination.parent == original / "judge-runs"
    assert destination.name.startswith("Gemma-4-31B-")
    assert not destination.exists()
    assert evidence.read_bytes() == before
    same = replace(selected, judge_model="original-judge-id")
    assert models.default_judge_output(tmp_path, same) == original


@pytest.mark.parametrize("filename,content", [
    ("evaluation.json", {"judge_model": "original-judge-id"}),
    ("metric_scores.jsonl", {"model": "original-judge-id", "status": "error", "cache_key": "old-key"}),
])
def test_mixed_model_output_is_rejected_without_mutating_evidence(tmp_path, filename, content):
    evidence = tmp_path / filename
    evidence.write_text(json.dumps(content) + "\n", encoding="utf-8")
    before = evidence.read_bytes()
    with pytest.raises(ValueError, match="different judge"):
        models.validate_judge_output(tmp_path, "replacement-primary-id")
    assert evidence.read_bytes() == before
    assert sorted(path.name for path in tmp_path.iterdir()) == [filename]


def test_cli_missing_replacement_fails_before_scoring_or_output_writes(tmp_path, monkeypatch, capsys):
    from literature_eval import evaluate
    monkeypatch.setattr(cli.Settings, "load", lambda root: configured())
    catalogue(monkeypatch, [{"id": model_id, "name": name}
                           for model_id, name in models.LEGACY_JUDGE_NAMES.items()])
    def forbidden(*args, **kwargs):
        raise AssertionError("Unavailable judges must not reach scoring")
    monkeypatch.setattr(evaluate, "evaluate_dataset", forbidden)
    result = cli.main(["--root", str(tmp_path), "evaluate", "--output-dir", "new-run"])
    assert result == 1
    assert "not available" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_offline_summary_never_requests_judge_catalogue(tmp_path, monkeypatch, capsys):
    from literature_eval import analysis
    monkeypatch.setattr(cli.Settings, "load", lambda root: Settings())
    def forbidden(*args, **kwargs):
        raise AssertionError("Offline summary must not request the model catalogue")
    monkeypatch.setattr(models, "list_judge_models", forbidden)
    monkeypatch.setattr(models, "resolve_judge", forbidden)
    monkeypatch.setattr(analysis, "summarize", lambda root: {"answered_cases": 1, "test_cases_total": 1})
    assert cli.main(["--root", str(tmp_path), "summarize"]) == 0
    assert "1/1" in capsys.readouterr().out


def test_explicit_qwen_name_remains_available_as_an_alternative(monkeypatch):
    catalogue(monkeypatch, [
        {"id": "gemma-primary-id", "name": "Gemma4 31B"},
        {"id": "qwen-alternative-id", "name": "Qwen3.8-27B"},
    ])
    selected = models.resolve_judge(configured(judge_model_name="Qwen3.8-27B"))
    assert selected.judge_model == "qwen-alternative-id"
    assert selected.resolved_judge_model_name == "Qwen3.8-27B"


@pytest.mark.parametrize("explicit_id", [False, True])
def test_legacy_judge_requires_explicit_opt_in_and_actual_catalogue_availability(monkeypatch, explicit_id):
    catalogue(monkeypatch, [{"id": "azsydsttjnlbfjbgqnwd", "name": "GPT OSS 120B"}])
    selected_settings = configured(
        judge_model="azsydsttjnlbfjbgqnwd" if explicit_id else "", judge_model_name="GPT OSS 120B")
    selected = models.resolve_judge(selected_settings, allow_legacy=True)
    assert selected.judge_model == "azsydsttjnlbfjbgqnwd"
    assert selected.judge_model_name == "GPT OSS 120B"
    catalogue(monkeypatch, [])
    with pytest.raises(ValueError, match="not available"):
        models.resolve_judge(selected_settings, allow_legacy=True)


def test_legacy_opt_in_never_falls_back_from_the_configured_gemma_name(monkeypatch):
    catalogue(monkeypatch, [{"id": "azsydsttjnlbfjbgqnwd", "name": "GPT OSS 120B"}])
    with pytest.raises(ValueError, match="not available"):
        models.resolve_judge(configured(), allow_legacy=True)


def test_cli_explicit_run_name_overrides_an_existing_id_without_changing_configuration(tmp_path, monkeypatch):
    from literature_eval import evaluate
    original = configured(judge_model="configured-other-model")
    monkeypatch.setattr(cli.Settings, "load", lambda root: original)
    catalogue(monkeypatch, [{"id": "azsydsttjnlbfjbgqnwd", "name": "GPT OSS 120B"}])
    captured = {}

    def score(records, output_dir, selected, **kwargs):
        captured.update(selected=selected, output_dir=output_dir)
        return {"status": "complete"}

    monkeypatch.setattr(evaluate, "evaluate_dataset", score)
    assert cli.main([
        "--root", str(tmp_path), "evaluate", "--judge-model-name", "GPT OSS 120B",
        "--allow-legacy-judge", "--judge-max-completion-tokens", "8192", "--output-dir", "results/new-run",
    ]) == 0
    assert captured["selected"].judge_model == "azsydsttjnlbfjbgqnwd"
    assert captured["selected"].resolved_judge_model_name == "GPT OSS 120B"
    assert original.judge_model == "configured-other-model"
    assert original.judge_model_name == "Gemma 4 31B"
    assert captured["selected"].judge_max_completion_tokens == 8192
    assert original.judge_max_completion_tokens == 4096
    assert captured["output_dir"] == tmp_path / "results/new-run"
    assert not (tmp_path / "results/evaluation.json").exists()


@pytest.mark.parametrize("command", [["evaluate"], ["challenge", "evaluate"]])
@pytest.mark.parametrize("budget", ["0", "-1", "not-a-number"])
def test_invalid_cli_token_budget_is_rejected_before_loading_configuration(tmp_path, monkeypatch, command, budget):
    monkeypatch.setattr(cli.Settings, "load", lambda root: pytest.fail("No configuration or output writes before validation"))
    with pytest.raises(SystemExit) as failure:
        cli.main(["--root", str(tmp_path), *command, "--judge-max-completion-tokens", budget])
    assert failure.value.code == 2
    assert not list(tmp_path.iterdir())
