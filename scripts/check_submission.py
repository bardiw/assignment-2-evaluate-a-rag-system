"""Validate saved evaluation evidence and the submission archive without API calls."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
from zipfile import ZipFile

from literature_eval.score_validation import validate_score_rows
from literature_eval.storage import read_jsonl


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _json(path):
    _require(path.is_file(), f"Missing artifact: {path.name}")
    return json.loads(path.read_text(encoding="utf-8"))


def _unique(rows, field, label):
    values = [row.get(field) for row in rows]
    _require(all(value is not None for value in values), f"Missing {label}")
    _require(len(values) == len(set(values)), f"Duplicate {label}")
    return {row[field]: row for row in rows}


def _validate_optional_challenge_review(root: Path) -> dict:
    if not (root / "results" / "challenge" / "answer_review.json").is_file():
        return {}
    if __package__:
        from scripts.check_challenge_review import validate_challenge_review
    else:
        from check_challenge_review import validate_challenge_review
    return validate_challenge_review(root)


def _safe_member(name):
    path = PurePosixPath(name)
    _require(bool(name) and "\\" not in name and not path.is_absolute()
             and not any(part in {"", ".", ".."} or ":" in part for part in name.split("/")),
             f"Unsafe archive member: {name}")
    return path


def _workspace_artifacts(root):
    """Mirror the public package allowlist without reading caches or secrets."""
    from literature_eval.package import ROOT_FILES, DIRECTORIES, EXCLUDED_PARTS, SUFFIXES

    candidates = [root / name for name in ROOT_FILES]
    for directory in sorted(DIRECTORIES):
        for folder, directories, names in os.walk(root / directory):
            directories[:] = [name for name in directories if name not in EXCLUDED_PARTS
                              and not name.startswith(".") and not name.endswith(".egg-info")]
            candidates.extend(Path(folder) / name for name in names)
    result = set()
    for path in candidates:
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(root)
        if relative.name.startswith(("~$", "Evaluation-report")):
            continue
        if any(part in EXCLUDED_PARTS for part in relative.parts):
            continue
        allowed = (relative.as_posix() in ROOT_FILES or
                   (len(relative.parts) > 1 and relative.parts[0] in DIRECTORIES
                    and path.suffix.lower() in SUFFIXES))
        if not allowed or (relative.name.startswith(".env") and relative.as_posix() != ".env.example"):
            continue
        _require(path.resolve().is_relative_to(root), f"Artifact resolves outside workspace: {relative.as_posix()}")
        result.add(relative.as_posix())
    return result


def validate_archive(root: Path, destination: Path) -> dict:
    """Reject corrupt, unsafe, incomplete and internally valid but stale ZIPs."""
    root = Path(root).resolve()
    destination = Path(destination)
    with ZipFile(destination) as archive:
        names = archive.namelist()
        _require(len(names) == len(set(names)), "Duplicate ZIP member names")
        for name in names:
            _safe_member(name)
        _require("MANIFEST.sha256" in names, "ZIP is missing MANIFEST.sha256")
        manifested = {}
        for line in archive.read("MANIFEST.sha256").decode("utf-8").split("\n"):
            if not line:
                continue
            parts = line.split("  ", 1)
            _require(len(parts) == 2 and re.fullmatch(r"[0-9a-f]{64}", parts[0]), "Invalid checksum manifest line")
            digest, name = parts
            _safe_member(name)
            _require(name not in manifested and name != "MANIFEST.sha256", "Duplicate or recursive manifest entry")
            manifested[name] = digest
        _require(set(names) - {"MANIFEST.sha256"} == set(manifested), "ZIP member/manifest coverage mismatch")
        _require(set(manifested) == _workspace_artifacts(root), "ZIP artifact set is stale or outside the submission allowlist")
        for name, digest in manifested.items():
            _require(hashlib.sha256(archive.read(name)).hexdigest() == digest, f"ZIP checksum mismatch: {name}")
            path = root / name
            _require(path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest,
                     f"ZIP differs from current workspace: {name}")
    return {"archive_files": len(manifested), "archive_matches_workspace": True}


def validate_raw_evidence(cases, dataset, raw, manifest, coverage) -> dict:
    """Check frozen inputs and both API response routes against the raw audit."""
    by_case = _unique(cases, "id", "question IDs")
    by_dataset = _unique(dataset, "id", "dataset question IDs")
    _require(set(by_dataset) == set(by_case), "Incomplete or unexpected collected questions")
    by_request = _unique(raw, "request_id", "raw request IDs")
    _require(raw and len(raw) <= 900, "Endpoint request budget is empty or exceeds 900 attempts")
    for request in raw:
        _require(isinstance(request["request_id"], int) and not isinstance(request["request_id"], bool)
                 and 0 < request["request_id"] <= 900, "Invalid raw request ID or budget")
        latency = request.get("latency_s")
        _require(isinstance(latency, (int, float)) and not isinstance(latency, bool)
                 and math.isfinite(latency) and latency >= 0, "Invalid raw request latency")

    def get_request(request_id, route, label):
        _require(request_id in by_request, f"Missing raw request: {label}")
        request = by_request[request_id]
        _require(request.get("route") == route and request.get("method") == "POST"
                 and request.get("auth_mode") == "valid", f"Raw route/method/auth mismatch: {label}")
        _require(request.get("status_code") == 200 and isinstance(request.get("body"), dict),
                 f"Unsuccessful raw request: {label}")
        return request

    for case_id, row in by_dataset.items():
        for field, value in by_case[case_id].items():
            _require(row.get(field) == value, f"Frozen case input mismatch: {case_id}/{field}")
        chat = get_request(row.get("chat_request_id"), "/v1/chat/completions", case_id)
        context = get_request(row.get("context_request_id"), "/v1/context", case_id)
        question = by_case[case_id]["user_input"]
        _require(chat.get("request") == {"messages": [{"role": "user", "content": question}]}, f"Raw chat question mismatch: {case_id}")
        _require(context.get("request") == {"query": question}
                 and context["body"].get("query") == question, f"Raw context query mismatch: {case_id}")
        body = chat["body"]
        try:
            response = body["choices"][0]["message"]["content"]
        except (KeyError, TypeError, IndexError) as exc:
            raise ValueError(f"Invalid chat response schema: {case_id}") from exc
        generation = body.get("contexts")
        _require(isinstance(generation, list) and generation, f"Missing actual generation contexts: {case_id}")
        _require(row.get("response") == response and isinstance(response, str) and response,
                 f"Raw generated answer mismatch: {case_id}")
        _require(row.get("generation_contexts") == generation, f"Generation context/source metadata mismatch: {case_id}")
        _require(row.get("retrieved_contexts") == [chunk["text"] for chunk in generation]
                 and row.get("context_provenance") == "generation_response", f"Generation evidence mismatch: {case_id}")
        _require(row.get("retrieval_contexts") == context["body"].get("contexts"), f"Separate retrieval payload mismatch: {case_id}")
        _require(row.get("chat_status") == 200 and row.get("context_status") == 200, f"Collected status mismatch: {case_id}")
        _require(row.get("chat_latency_s") == chat["latency_s"] and row.get("context_latency_s") == context["latency_s"],
                 f"Collected latency mismatch: {case_id}")
    documents = _unique(manifest, "document_id", "inventory document IDs")
    _require({source["document_id"] for case in cases for source in case.get("source_documents", [])} <= set(documents),
             "Reference source is absent from the document inventory")
    unique_titles = {}
    for doc in manifest:
        unique_titles.setdefault(doc["title"].casefold(), doc)
    coverage_by_id = _unique(coverage, "document_id", "coverage document IDs")
    _require(set(coverage_by_id) == {doc["document_id"] for doc in unique_titles.values()},
             "Coverage does not contain exactly one probe per unique inventory title")
    for document_id, row in coverage_by_id.items():
        doc = documents[document_id]
        _require(row.get("title") == doc["title"] and str(row.get("source_number")) == str(doc["source_number"]),
                 f"Coverage inventory mismatch: {document_id}")
        query = f"Find the scientific paper titled '{doc['title']}' and describe its main contribution."
        request = get_request(row.get("request_id"), "/v1/context", document_id)
        _require(row.get("query") == query and request.get("request") == {"query": query}
                 and request["body"].get("query") == query, f"Coverage query mismatch: {document_id}")
        _require(row.get("status_code") == 200 and row.get("contexts") == request["body"].get("contexts"),
                 f"Coverage response mismatch: {document_id}")
    return {"cases": len(cases), "endpoint_attempts": len(raw), "title_probes": len(coverage)}


def validate_submission(root: Path, archive: Path | None = None) -> dict:
    """Validate saved evaluation evidence; a successful result requires no network."""
    root = Path(root).resolve()
    cases = read_jsonl(root / "data" / "testset.jsonl")
    dataset = read_jsonl(root / "results" / "dataset.jsonl")
    raw = read_jsonl(root / "data" / "raw" / "endpoint.jsonl")
    coverage = read_jsonl(root / "results" / "coverage.jsonl")
    _require(cases, "The frozen test set is empty")
    with (root / "data" / "corpus_manifest.csv").open(encoding="utf-8-sig", newline="") as stream:
        manifest = list(csv.DictReader(stream))
    result = validate_raw_evidence(cases, dataset, raw, manifest, coverage)
    evidence = _json(root / "data" / "source_evidence.json")
    _require(evidence.get("testset_sha256") == hashlib.sha256((root / "data" / "testset.jsonl").read_bytes()).hexdigest(),
             "Frozen test-set checksum mismatch")
    result.update(validate_score_rows(dataset, _json(root / "results" / "evaluation.json")))
    summary = _json(root / "results" / "summary.json")
    _require(summary.get("endpoint_attempts") == len(raw) and summary.get("test_cases_total") == len(cases)
             and summary.get("collected_cases") == len(dataset), "Operational summary count mismatch")
    by_request = {row["request_id"]: row for row in raw}
    protocol = read_jsonl(root / "results" / "protocol.jsonl")
    _unique(protocol, "id", "protocol case IDs")
    _require(protocol, "Protocol observations are missing")
    for row in protocol:
        request = by_request.get(row.get("request_id"))
        _require(request is not None and row.get("actual_status") == request.get("status_code")
                 and row.get("detail") == request.get("body"), f"Protocol raw response mismatch: {row.get('id')}")
        _require(row.get("passed") == (row.get("actual_status") in row.get("expected", [])),
                 f"Protocol pass/fail mismatch: {row.get('id')}")
    repeats = read_jsonl(root / "results" / "repeated.jsonl")
    pairs = [(row.get("id"), row.get("trial")) for row in repeats]
    expected = {(case_id, trial) for case_id in ("Q01", "Q23") if any(c["id"] == case_id for c in cases) for trial in (1, 2)}
    _require(len(pairs) == len(set(pairs)) and set(pairs) == expected, "Repeat observation coverage mismatch")
    for row in repeats:
        request = by_request.get(row.get("request_id"))
        _require(request is not None and row.get("status_code") == 200 and request.get("status_code") == 200,
                 f"Unsuccessful repeat request: {row.get('id')}")
        _require(row.get("response") == request["body"]["choices"][0]["message"]["content"]
                 and row.get("contexts") == request["body"].get("contexts"), f"Repeat response mismatch: {row.get('id')}")
    if (root / "data" / "challenge" / "manifest.json").exists():
        if __package__:
            from scripts.check_challenge import validate_challenge
        else:
            from check_challenge import validate_challenge
        result.update(validate_challenge(root))
        from literature_eval.challenge_judge_validation import validate_selected_challenge_judging
        result.update(validate_selected_challenge_judging(root))
    result.update(_validate_optional_challenge_review(root))
    if archive is not None:
        result.update(validate_archive(root, archive))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--zip", type=Path)
    args = parser.parse_args(argv)
    try:
        result = validate_submission(args.root, args.zip)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        parser.exit(1, f"Validation failed: {exc}\n")
    print(f"Evidence verified: {result['cases']} cases, {result['endpoint_attempts']} endpoint attempts, "
          f"{result['measured_scores']} valid scores, {result['skipped_scores']} explicit exclusions.")
    if result.get("challenge_cases"):
        print(f"Prospective extension verified: {result['challenge_cases']} cases, "
              f"{result['challenge_endpoint_attempts']} attempts; frozen before requests.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
