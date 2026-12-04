"""Collect frozen cases and modest protocol/collection-discovery probes."""
from concurrent.futures import ThreadPoolExecutor
import csv
from pathlib import Path

from .client import EndpointClient
from .storage import read_jsonl, write_jsonl


def contexts(body):
    """Preserve actual generation-time context when supplied by the API."""
    if not isinstance(body, dict):
        return []
    raw = body.get("contexts", body.get("chunks", body.get("results", [])))
    if not isinstance(raw, list):
        return []
    result = []
    for item in raw:
        if isinstance(item, str):
            result.append({"text": item})
        elif isinstance(item, dict) and isinstance(item.get("text", item.get("content")), str):
            result.append({**item, "text": item.get("text", item.get("content"))})
    return result


def answer(body):
    try:
        content = body["choices"][0]["message"]["content"]
        return content if isinstance(content, str) else ""
    except (KeyError, IndexError, TypeError):
        return ""


def collect(root: Path, settings, *, workers=2, limit=None, budget=900):
    if workers not in (1, 2):
        raise ValueError("Endpoint workers must be 1 or 2")
    if limit is not None and limit < 1:
        raise ValueError("Collection limit must be positive")
    cases = read_jsonl(root / "data" / "testset.jsonl")
    if limit is not None:
        cases = cases[:limit]
    client = EndpointClient(settings, root, budget=budget)
    def run(case):
        chat = client.request("/v1/chat/completions", {
            "messages": [{"role": "user", "content": case["user_input"]}]
        }, case_id=case["id"])
        retrieval = client.request("/v1/context", {"query": case["user_input"]},
                                   case_id=case["id"])
        generation_contexts = contexts(chat.get("body"))
        retrieval_contexts = contexts(retrieval.get("body"))
        actual = bool(generation_contexts)
        return {**case, "response": answer(chat.get("body")),
                "retrieved_contexts": [c["text"] for c in generation_contexts or retrieval_contexts],
                "context_provenance": "generation_response" if actual else "separate_retrieval_proxy",
                "generation_contexts": generation_contexts, "retrieval_contexts": retrieval_contexts,
                "chat_request_id": chat["request_id"], "context_request_id": retrieval["request_id"],
                "chat_status": chat["status_code"], "context_status": retrieval["status_code"],
                "chat_latency_s": chat["latency_s"], "context_latency_s": retrieval["latency_s"]}
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            rows = list(pool.map(run, cases))
    finally:
        client.close()
    existing = {r["id"]: r for r in read_jsonl(root / "results" / "dataset.jsonl")}
    existing.update({r["id"]: r for r in rows})
    all_cases = read_jsonl(root / "data" / "testset.jsonl")
    merged = [existing[c["id"]] for c in all_cases if c["id"] in existing]
    write_jsonl(root / "results" / "dataset.jsonl", merged)
    return merged


def system_tests(root: Path, settings, *, budget=900):
    client = EndpointClient(settings, root, budget=budget)
    completed_protocol = {r["id"]: r for r in read_jsonl(root / "results" / "protocol.jsonl")}
    specs = []
    for route in ("/v1/chat/completions", "/v1/context"):
        valid = {"messages": [{"role": "user", "content": "What is WOLF?"}]} if route.endswith("completions") else {"query": "What is WOLF?"}
        name = "chat" if route.endswith("completions") else "context"
        specs.extend([
            (name + "_missing_auth", route, valid, {"auth": "missing"}, [401, 403]),
            (name + "_invalid_auth", route, valid, {"auth": "invalid"}, [401, 403]),
            (name + "_missing_field", route, {}, {}, [400, 422]),
            (name + "_wrong_type", route, {"messages": "not-a-list"} if name == "chat" else {"query": [1, 2]}, {}, [400, 422]),
            (name + "_malformed_json", route, None, {"raw_content": "{broken-json"}, [400, 422]),
            (name + "_wrong_method", route, None, {"method": "GET"}, [404, 405]),
        ])
    specs.extend([
        ("chat_empty_messages", "/v1/chat/completions", {"messages": []}, {}, [400, 422]),
        ("context_empty_query", "/v1/context", {"query": ""}, {}, [400, 422]),
    ])
    rows = []
    try:
        for case_id, route, payload, kwargs, expected in specs:
            previous = completed_protocol.get(case_id)
            if previous and previous.get("expected") == expected and previous.get("actual_status") is not None:
                # Reuse completed negative tests even when their status was unexpected.
                rows.append(previous)
                continue
            record = client.request(route, payload, case_id=case_id, **kwargs)
            rows.append({"id": case_id, "expected": expected,
                         "actual_status": record["status_code"],
                         "passed": record["status_code"] in expected,
                         "request_id": record["request_id"], "detail": record.get("body")})
        cases = {r["id"]: r for r in read_jsonl(root / "data" / "testset.jsonl")}
        repeated = []
        for case_id in ("Q01", "Q23"):
            if case_id not in cases:
                continue
            for trial in (1, 2):
                record = client.request("/v1/chat/completions", {
                    "messages": [{"role": "user", "content": cases[case_id]["user_input"]}]
                }, case_id=f"{case_id}_repeat_{trial}", variant=f"repeat-{trial}")
                repeated.append({"id": case_id, "trial": trial, "request_id": record["request_id"],
                                 "response": answer(record.get("body")),
                                 "contexts": contexts(record.get("body")),
                                 "status_code": record["status_code"]})
    finally:
        client.close()
    write_jsonl(root / "results" / "protocol.jsonl", rows)
    write_jsonl(root / "results" / "repeated.jsonl", repeated)
    return rows


def probe_coverage(root: Path, settings, *, limit=None, workers=2, budget=900):
    if workers not in (1, 2):
        raise ValueError("Endpoint workers must be 1 or 2")
    if limit is not None and limit < 1:
        raise ValueError("Coverage limit must be positive")
    with (root / "data" / "corpus_manifest.csv").open(encoding="utf-8-sig", newline="") as f:
        manifest = list(csv.DictReader(f))
    distinct = {}
    for doc in manifest:
        distinct.setdefault(doc["title"].casefold(), doc)
    docs = list(distinct.values())[:limit]
    client = EndpointClient(settings, root, budget=budget)
    def run(doc):
        query = f"Find the scientific paper titled '{doc['title']}' and describe its main contribution."
        response = client.request("/v1/context", {"query": query}, case_id="coverage_" + doc["document_id"])
        return {"document_id": doc["document_id"], "title": doc["title"],
                "source_number": doc["source_number"], "query": query,
                "request_id": response["request_id"], "status_code": response["status_code"],
                "contexts": contexts(response.get("body"))}
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            rows = list(pool.map(run, docs))
    finally:
        client.close()
    existing = {r["document_id"]: r for r in read_jsonl(root / "results" / "coverage.jsonl")}
    existing.update({r["document_id"]: r for r in rows})
    write_jsonl(root / "results" / "coverage.jsonl", list(existing.values()))
    return rows
