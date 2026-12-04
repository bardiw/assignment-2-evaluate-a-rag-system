"""Regression tests for filename provenance when inventory numbering differs."""
import unittest

from literature_eval.analysis import source_matches


class SourceMatchingTests(unittest.TestCase):
    manifest = [
        {"source_number": "174", "title": "WOLF: Werewolf-based Observations for LLM Deception and Falsehoods"},
        {"source_number": "175", "title": "Emergence of human-like polarization among large language model agents"},
        {"source_number": "155", "title": "WebArena: A Realistic Web Environment for Building Autonomous Agents"},
        {"source_number": "156", "title": "Sleeper Agents: Training Deceptive LLMs that Persist Through Safety Training"},
        {"source_number": "17", "title": "ReAct: Synergizing Reasoning and Acting in Language Models"},
        {"source_number": "37", "title": "ReAct: Synergizing Reasoning and Acting in Language Models"},
        {"source_number": "164", "title": "MELON: Provable Defense Against Indirect Prompt Injection Attacks in AI Agents"},
        {"source_number": "108", "title": "PARNESS: A Paper Harness for End-to-End Automated Scientific Research with Dynamic Workflows, Full-Text Indexing, and Cross-Run Knowledge Accumulation"},
    ]

    def test_wolf_alias_does_not_use_conflicting_inventory_number(self):
        self.assertEqual(source_matches("175 - WOLF.pdf", self.manifest), {self.manifest[0]["title"].casefold()})

    def test_full_filename_title_overrides_conflicting_number(self):
        self.assertEqual(source_matches("156 - WebArena A Realistic Web Environment for Building Autonomous Agents.pdf", self.manifest), {self.manifest[2]["title"].casefold()})

    def test_duplicate_inventory_rows_are_one_title(self):
        self.assertEqual(source_matches("037 - ReAct Synergizing Reasoning and Acting in Language Models.pdf", self.manifest), {self.manifest[4]["title"].casefold()})

    def test_number_only_unknown_label_stays_unmapped(self):
        self.assertEqual(source_matches("175 - unknown document.pdf", self.manifest), set())

    def test_truncated_long_filename_matches_unique_title_prefix(self):
        filename = "109 - PARNESS A Paper Harness for End-to-End Automated Scientific Research with Dynamic Workflows, Full-Text Indexing, and Cro.pdf"
        self.assertEqual(source_matches(filename, self.manifest), {self.manifest[7]["title"].casefold()})

    def test_distinctive_short_title_matches_subtitle(self):
        self.assertEqual(source_matches("165 - MELON.pdf", self.manifest), {self.manifest[6]["title"].casefold()})

    def test_ambiguous_prefix_stays_unmapped(self):
        docs = [{"title": "A sufficiently long shared paper title: First study"}, {"title": "A sufficiently long shared paper title: Second study"}]
        self.assertEqual(source_matches("017 - A sufficiently long shared paper title.pdf", docs), set())

    def test_unicode_ligatures_normalize(self):
        docs = [{"title": "A scientiﬁc method for exploring hypotheses"}]
        self.assertEqual(source_matches("042 - A scientific method for exploring hypotheses.pdf", docs), {docs[0]["title"].casefold()})


def test_challenge_requests_do_not_change_original_latency_or_schema_sample(tmp_path):
    from literature_eval.analysis import summarize
    from literature_eval.storage import write_jsonl

    baseline = {"request_id": 1, "case_id": "Q01", "variant": "default",
                "route": "/v1/chat/completions", "status_code": 200, "latency_s": 1.0,
                "started_at": "2026-11-26T12:00:00+00:00",
                "body": {"id": "response-1", "model": "supplied-model", "contexts": [],
                         "choices": [{"message": {"content": "An answer."}}]}}
    write_jsonl(tmp_path / "data/raw/endpoint.jsonl", [baseline])
    (tmp_path / "data/corpus_manifest.csv").write_text(
        "document_id,title,url,category\n", encoding="utf-8")
    before = summarize(tmp_path)
    challenge = {"request_id": 2, "case_id": "C01", "variant": "challenge-frozen-fingerprint",
                 "route": "/v1/chat/completions", "status_code": 200, "latency_s": 100.0,
                 "started_at": "2026-12-03T12:00:00+00:00", "body": {"unexpected_schema": True}}
    write_jsonl(tmp_path / "data/raw/endpoint.jsonl", [baseline, challenge])
    after = summarize(tmp_path)
    assert after["route_stats"] == before["route_stats"]
    assert after["schema_checks"] == before["schema_checks"]
    route = after["route_stats"]["/v1/chat/completions"]
    assert route["count"] == 1 and route["p50_latency_s"] == route["p95_latency_s"] == 1.0
    assert after["schema_checks"]["/v1/chat/completions"]["eligible_200_responses"] == 1
    assert after["endpoint_attempts"] == 2
    assert after["original_endpoint_attempts"] == after["challenge_endpoint_attempts"] == 1
    assert after["observation_window"] == before["observation_window"]
    assert after["global_observation_window"]["last_attempt_utc"] == challenge["started_at"]
    assert "prospective challenge requests are excluded" in after["operational_scope"]


if __name__ == "__main__":
    unittest.main()
