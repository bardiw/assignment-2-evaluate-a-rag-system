import httpx

from literature_eval.client import EndpointClient
from literature_eval.config import Settings
from literature_eval.runner import system_tests
from literature_eval.storage import read_jsonl, write_jsonl


def test_completed_negative_protocol_probes_are_not_retried_on_resume(tmp_path, monkeypatch):
    settings = Settings(api_base_url="https://example.test", api_key="fictional")
    write_jsonl(tmp_path / "data" / "testset.jsonl", [])
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(502, text="simulated gateway error")

    monkeypatch.setattr("literature_eval.runner.EndpointClient", lambda settings, root, **kwargs:
                        EndpointClient(settings, root, transport=httpx.MockTransport(handler),
                                       sleep=lambda seconds: None, **kwargs))
    first = system_tests(tmp_path, settings)
    attempted = len(calls)
    assert attempted == 14 * 3
    assert all(r["actual_status"] == 502 for r in first)
    assert system_tests(tmp_path, settings) == first
    assert len(calls) == attempted
    assert len(read_jsonl(tmp_path / "data" / "raw" / "endpoint.jsonl")) == attempted
