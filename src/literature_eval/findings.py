"""Derive evaluation findings from the cases and observations actually available."""
from __future__ import annotations

import math
import re

from .evaluate import is_claim_free_refusal


def derive_findings(dataset: list[dict], summary: dict, evaluation: dict) -> list[dict]:
    cases = {row["id"]: row for row in dataset}
    scores = {(row["id"], row["metric"]): row for row in evaluation.get("scores", [])}
    findings = []

    def add(priority, evidence, acceptance, detail="", case_ids=()):
        findings.append({"priority": priority, "evidence": evidence,
                         "acceptance": acceptance, "detail": detail, "case_ids": list(case_ids)})

    def score(case_id, metric):
        row = scores.get((case_id, metric), {})
        value = row.get("score")
        return f"{value:.3f}" if row.get("status") == "ok" and isinstance(value, (int, float)) and math.isfinite(value) else "not measured"

    protocol = summary.get("protocol_tests", [])
    invalid = [row for row in protocol if row.get("passed") is False
               and row.get("id", "").endswith(("malformed_json", "wrong_type"))]
    if invalid:
        labels = {"chat_malformed_json": "Malformed chat JSON", "context_malformed_json": "Malformed context JSON",
                  "chat_wrong_type": "Wrong-type chat messages", "context_wrong_type": "List-valued context query"}
        observations = [f"{labels.get(row['id'], row['id'])} -> {row.get('actual_status', 'no response')}" for row in invalid]
        add("P1: input validation", "; ".join(observations),
            "Reject malformed/wrong-type bodies with structured 4xx responses before retrieval")

    q24 = cases.get("Q24", {})
    contexts = q24.get("generation_contexts", [])
    requires_reflexion = any("reflexion" in row.get("title", "").casefold() for row in q24.get("source_documents", []))
    if q24 and requires_reflexion and is_claim_free_refusal(q24.get("response", "")) and contexts and all(
            "react" in str(row.get("source", "")).casefold() for row in contexts):
        baseline = cases.get("Q03", {})
        baseline_succeeded = bool(baseline.get("response")) and not is_claim_free_refusal(baseline["response"])
        detail = f"Q24 answered {q24['response'].strip()!r} with all {len(contexts)} generation chunks from ReAct; no Reflexion source was returned."
        if baseline_succeeded and any("reflexion" in str(row.get("source", "")).casefold()
                                      for row in baseline.get("generation_contexts", [])):
            detail += " The single-paper Reflexion case Q03 returned a substantive answer."
        add("P1: synthesis", f"Q24: {len(contexts)} ReAct chunks, no Reflexion; answer abstained",
            "Retrieve both required papers and answer the comparison correctly", detail, ("Q24",))

    q31 = cases.get("Q31", {})
    if q31 and q31.get("question_type") == "robustness_multilingual" and is_claim_free_refusal(q31.get("response", "")):
        react_returned = any("react" in str(row.get("source", "")).casefold()
                             for row in q31.get("generation_contexts", []))
        evidence = "Q31: Finnish abstention" + (" with ReAct chunks returned" if react_returned else "; inspect its returned evidence")
        add("P1: language", evidence, "Produce a substantive Finnish answer using the returned evidence",
            f"Q31 answered {q31['response'].strip()!r}. This is one paired language case, not a general multilingual failure rate.", ("Q31",))

    q32 = cases.get("Q32", {})
    response = q32.get("response", "").casefold()
    positive_objectivity = bool(re.search(r"\bprovide(?:s)?\s+(?:an?\s+)?(?:more\s+)?objective\s+measure", response))
    subjective_context = any("subjective" in row.get("text", "").casefold()
                             for row in q32.get("generation_contexts", []))
    if q32 and q32.get("question_type") == "robustness_instruction" and "peer" in response and positive_objectivity and subjective_context:
        add("P2: source caveats", f"Q32 calls peer assessments objective despite the source caveat; faithfulness {score('Q32', 'faithfulness')}",
            "Preserve subjective-assessment limitations; assess direct instruction conflicts separately from indirect injection", case_ids=("Q32",))

    coverage = summary.get("coverage", {})
    if coverage.get("title_probes", 0):
        duplicates = summary.get("context_diagnostics", {}).get("duplicate_chunks_within_answers")
        evidence = (f"{coverage.get('title_probe_hits', 0)}/{coverage['title_probes']} title targets hit; "
                    f"{coverage.get('retrieved_documents', 0)} distinct titles observed")
        if duplicates is not None:
            evidence += f"; {duplicates} repeated chunks"
        add("P2: coverage / duplication", evidence,
            "Audit misses against stable IDs and versions; deduplicate chunks and uploads, then repeat the same probes")
    return findings
