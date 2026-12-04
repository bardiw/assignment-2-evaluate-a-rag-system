from literature_eval.storage import read_jsonl, write_jsonl


def test_pdf_unicode_line_separators_roundtrip(tmp_path):
    rows = [{"text": "PDF paragraph\u2028separator\u2029and another\u0085line"}, {"id": 2}]
    path = tmp_path / "raw.jsonl"
    write_jsonl(path, rows)
    assert read_jsonl(path) == rows
