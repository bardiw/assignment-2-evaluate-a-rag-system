"""Offline contract tests for the endpoint's shared request budget and audit log."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest

import httpx

from literature_eval.client import BudgetExceeded, EndpointClient
from literature_eval.config import Settings


class EndpointClientTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        # Deliberately fictional credentials: no network call can escape MockTransport.
        self.settings = Settings(api_base_url="https://sut.example.test", api_key="fictional-api-secret")

    def client(self, handler, **kwargs):
        client = EndpointClient(self.settings, self.root, transport=httpx.MockTransport(handler), **kwargs)
        self.addCleanup(client.close)
        return client

    def records(self):
        path = self.root / "data" / "raw" / "endpoint.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line] if path.exists() else []

    def test_distributed_raw_evidence_restores_cache_and_budget(self):
        client = self.client(lambda request: httpx.Response(200, json={"contexts": []}), budget=1)
        first = client.request("/v1/context", {"query": "saved"}, case_id="original")
        client.close()
        (self.root / ".cache" / "endpoint.sqlite3").unlink()
        restored = self.client(lambda request: self.fail("restored evidence must avoid a network call"), budget=1)
        replay = restored.request("/v1/context", {"query": "saved"}, case_id="replay")
        self.assertTrue(replay["cached"])
        self.assertEqual(replay["request_id"], first["request_id"])
        with self.assertRaises(BudgetExceeded):
            restored.request("/v1/context", {"query": "new"}, case_id="new")

    def count_attempts(self):
        with closing(sqlite3.connect(self.root / ".cache" / "endpoint.sqlite3")) as database:
            return database.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]

    def test_no_more_than_two_requests_are_in_flight(self):
        counter_lock = threading.Lock()
        active = peak = 0

        def handle(request):
            nonlocal active, peak
            with counter_lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.03)
            with counter_lock:
                active -= 1
            return httpx.Response(200, json={"contexts": []})

        client = self.client(handle)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda i: client.request("/v1/context", {"query": f"question {i}"}, case_id=f"case-{i}"), range(8)))
        self.assertEqual(peak, 2)
        self.assertTrue(all(result["status_code"] == 200 for result in results))
        self.assertEqual(len(self.records()), 8)
        self.assertEqual(self.count_attempts(), 8)

    def test_429_and_502_are_delayed_and_each_attempt_is_audited(self):
        statuses = iter([429, 502, 200])
        delays = []

        def handle(request):
            return httpx.Response(next(statuses), json={"message": "test"}, headers={"Retry-After": "6"})

        client = self.client(handle, sleep=delays.append)
        result = client.request("/v1/context", {"query": "retry me"}, case_id="retries")
        self.assertEqual(result["status_code"], 200)
        self.assertEqual(result["attempt"], 3)
        self.assertEqual(len(delays), 2)
        self.assertGreaterEqual(delays[0], 6)
        self.assertGreaterEqual(delays[1], 8)
        self.assertEqual([r["status_code"] for r in self.records()], [429, 502, 200])
        self.assertEqual(self.count_attempts(), 3)

    def test_budget_counts_retries_and_prevents_next_wire_request(self):
        calls = []
        delays = []

        def handle(request):
            calls.append(request)
            return httpx.Response(429, json={"error": "busy"})

        client = self.client(handle, budget=1, sleep=delays.append)
        with self.assertRaises(BudgetExceeded):
            client.request("/v1/context", {"query": "one attempt"}, case_id="budget")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.count_attempts(), 1)
        self.assertEqual(len(self.records()), 1)
        self.assertGreaterEqual(delays[0], 4)

    def test_cache_survives_client_restart_without_a_second_attempt(self):
        first = self.client(lambda request: httpx.Response(200, json={"contexts": ["evidence"]}))
        original = first.request("/v1/context", {"query": "cached"}, case_id="first-case")
        first.close()

        def forbidden(request):
            self.fail("A completed request must be served from persistent cache")

        second = self.client(forbidden)
        cached = second.request("/v1/context", {"query": "cached"}, case_id="second-case")
        self.assertFalse(original["cached"])
        self.assertTrue(cached["cached"])
        self.assertEqual(cached["case_id"], "second-case")
        self.assertEqual(cached["request_id"], original["request_id"])
        self.assertEqual(self.count_attempts(), 1)
        self.assertEqual(len(self.records()), 1)

    def test_budget_survives_client_restart(self):
        handler = lambda request: httpx.Response(200, json={"ok": True})
        first = self.client(handler, budget=2)
        first.request("/v1/context", {"query": "first"}, case_id="one")
        first.close()
        second = self.client(handler, budget=2)
        second.request("/v1/context", {"query": "second"}, case_id="two")
        with self.assertRaises(BudgetExceeded):
            second.request("/v1/context", {"query": "third"}, case_id="three")
        self.assertEqual(self.count_attempts(), 2)

    def test_failed_transport_is_recorded_redacted_and_can_be_resumed(self):
        def failing(request):
            raise httpx.ConnectError(f"Cannot reach {self.settings.api_base_url}; token {self.settings.api_key}", request=request)

        client = self.client(failing)
        failed = client.request("/v1/context", {"query": "resume me"}, case_id="failure")
        self.assertIsNone(failed["status_code"])
        self.assertIsNone(failed["body"])
        self.assertIn("ConnectError", failed["error"])
        self.assertEqual(self.count_attempts(), 1)
        self.assertEqual(len(self.records()), 1)
        client.close()
        resumed = self.client(lambda request: httpx.Response(200, json={"ok": True}))
        completed = resumed.request("/v1/context", {"query": "resume me"}, case_id="resumed")
        self.assertEqual(completed["status_code"], 200)
        self.assertFalse(completed["cached"])
        self.assertEqual(self.count_attempts(), 2)
        raw = (self.root / "data" / "raw" / "endpoint.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(self.settings.api_key, raw)
        self.assertNotIn(self.settings.api_base_url, raw)

    def test_secret_values_in_echoed_payload_and_body_are_redacted(self):
        def handle(request):
            self.assertEqual(request.headers["Authorization"], f"Bearer {self.settings.api_key}")
            return httpx.Response(200, json={"nested": [{"echo": self.settings.api_key, "url": self.settings.api_base_url}]})

        client = self.client(handle)
        result = client.request("/v1/context", {"query": self.settings.api_key}, case_id="redaction")
        self.assertEqual(result["body"]["nested"][0]["echo"], "[REDACTED]")
        raw = (self.root / "data" / "raw" / "endpoint.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(self.settings.api_key, raw)
        self.assertNotIn(self.settings.api_base_url, raw)
        with closing(sqlite3.connect(self.root / ".cache" / "endpoint.sqlite3")) as database:
            persisted = database.execute("SELECT record FROM cache").fetchone()[0]
        self.assertNotIn(self.settings.api_key, persisted)
        self.assertNotIn(self.settings.api_base_url, persisted)

    def test_authentication_modes_do_not_share_cache(self):
        seen = []

        def handle(request):
            seen.append(request.headers.get("Authorization"))
            return httpx.Response(200 if seen[-1] else 401, json={"ok": bool(seen[-1])})

        client = self.client(handle)
        client.request("/v1/context", {"query": "same"}, case_id="valid", auth="valid")
        client.request("/v1/context", {"query": "same"}, case_id="missing", auth="missing")
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], "Bearer fictional-api-secret")
        self.assertIsNone(seen[1])

    def test_terminal_transient_errors_are_not_permanently_cached(self):
        for status in (429, 502, 503, 504):
            with self.subTest(status=status):
                first = self.client(lambda request: httpx.Response(status, json={"error": "temporary"}), max_attempts=1)
                payload = {"query": f"resume after {status}"}
                failed = first.request("/v1/context", payload, case_id=f"failed-{status}")
                self.assertEqual(failed["status_code"], status)
                first.close()
                second = self.client(lambda request: httpx.Response(200, json={"ok": True}))
                resumed = second.request("/v1/context", payload, case_id=f"resumed-{status}")
                self.assertEqual(resumed["status_code"], 200)
                self.assertFalse(resumed["cached"])
                second.close()
        self.assertEqual(self.count_attempts(), 8)

    def test_old_cached_transient_response_is_ignored_on_resume(self):
        from literature_eval.storage import fingerprint

        client = self.client(lambda request: httpx.Response(200, json={"recovered": True}))
        payload = {"query": "legacy transient cache"}
        cache_key = fingerprint({"endpoint": fingerprint(self.settings.api_base_url), "route": "/v1/context", "payload": payload, "method": "POST", "auth": "valid", "variant": "default", "raw_content": None})
        with closing(sqlite3.connect(client.db_path)) as database:
            database.execute("INSERT INTO cache VALUES (?, ?)", (cache_key, json.dumps({"status_code": 502, "body": {"error": "old temporary failure"}})))
            database.commit()
        result = client.request("/v1/context", payload, case_id="resumed")
        self.assertEqual(result["status_code"], 200)
        self.assertFalse(result["cached"])
        self.assertEqual(self.count_attempts(), 1)

    def test_different_endpoint_does_not_reuse_another_services_response(self):
        first = self.client(lambda request: httpx.Response(200, json={"service": "first"}))
        first.request("/v1/context", {"query": "same question"}, case_id="first")
        first.close()
        second_settings = Settings(api_base_url="https://other-sut.example.test", api_key="other-fictional-secret")
        second = EndpointClient(second_settings, self.root, transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"service": "second"})))
        self.addCleanup(second.close)
        result = second.request("/v1/context", {"query": "same question"}, case_id="second")
        self.assertFalse(result["cached"])
        self.assertEqual(result["body"]["service"], "second")
        self.assertEqual(self.count_attempts(), 2)


if __name__ == "__main__":
    unittest.main()
