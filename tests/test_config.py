"""Private configuration must stay hidden in representations and audit data."""

from literature_eval.config import Settings, redact


def test_settings_repr_hides_all_private_configuration():
    settings = Settings(
        api_base_url="https://endpoint.example.invalid/v1",
        api_key="synthetic-endpoint-key",
        judge_base_url="https://judge.example.invalid/api",
        judge_api_key="synthetic-judge-key",
        judge_model="public-model-name",
    )

    rendered = repr(settings)

    assert all(secret not in rendered for secret in settings.secret_values())
    assert "public-model-name" in rendered


def test_redact_hides_full_urls_and_hostname_only_errors():
    secrets = ["https://endpoint.example.invalid/api/v1", "synthetic-api-key"]
    message = (
        "ConnectError: endpoint.example.invalid:443; "
        "request=https://endpoint.example.invalid/api/v1/context; "
        "Authorization: Bearer synthetic-api-key"
    )

    result = redact(message, secrets)

    assert "endpoint.example.invalid" not in result
    assert "synthetic-api-key" not in result
    assert result == (
        "ConnectError: [REDACTED]:443; "
        "request=[REDACTED]/context; Authorization: Bearer [REDACTED]"
    )


def test_redact_hides_nested_dictionary_keys_and_values_without_mutating_input():
    payload = {
        "nested": [{"synthetic-api-key": {
            "https://endpoint.example.invalid/v1": "endpoint.example.invalid",
        }}],
        7: [None, True, 2.5, "public text"],
    }

    result = redact(payload, ["synthetic-api-key", "https://endpoint.example.invalid/v1"])

    assert result == {
        "nested": [{"[REDACTED]": {"[REDACTED]": "[REDACTED]"}}],
        7: [None, True, 2.5, "public text"],
    }
    assert "synthetic-api-key" in payload["nested"][0]
    assert "https://endpoint.example.invalid/v1" in payload["nested"][0]["synthetic-api-key"]


def test_redact_preserves_non_json_objects_and_empty_secrets():
    opaque = object()

    assert redact(opaque, ["synthetic-key"]) is opaque
    assert redact({"items": ["public text", None, False, 0]}, ["", None]) == {
        "items": ["public text", None, False, 0],
    }


def test_redact_keeps_exact_matching_when_private_url_is_malformed():
    secret = "https://[malformed-private-url"

    assert redact(f"Cannot use {secret}", [secret]) == "Cannot use [REDACTED]"
