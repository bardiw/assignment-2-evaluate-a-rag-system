"""Private configuration must stay out of working candidates and staged blobs."""
from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from scripts import check_secrets


@pytest.fixture(autouse=True)
def isolated_credentials(monkeypatch):
    for key in check_secrets.SECRET_NAMES:
        monkeypatch.delenv(key, raising=False)


def configure(root):
    (root / ".gitignore").write_text(".env*\n!.env.example\nassignment-2.md\n.cache/\n", encoding="utf-8")
    (root / ".env").write_text("LITERATURE_API_BASE_URL=https://private-api.example.test/v1\nLITERATURE_API_KEY=private-unit-test-key\n", encoding="utf-8")
    (root / ".env.example").write_text("LITERATURE_API_BASE_URL=\nLITERATURE_API_KEY=\n", encoding="utf-8")


def git(root, *args):
    result = subprocess.run(["git", "-c", "safe.directory=" + root.as_posix(), "-C", str(root), *args], capture_output=True)
    assert result.returncode == 0


def test_working_scan_obeys_ignore_rules_before_repository_initialization(tmp_path):
    configure(tmp_path)
    (tmp_path / "assignment-2.md").write_text("private-unit-test-key", encoding="utf-8")
    (tmp_path / "public.txt").write_text("Public evaluation results", encoding="utf-8")
    result = check_secrets.scan(tmp_path)
    assert result["findings"] == []
    assert result["configured_values_available"] is True
    assert result["checked_files"] == 3
    assert not (tmp_path / ".git").exists()


def test_staged_scan_blocks_force_added_private_files_without_printing_values(tmp_path, capsys):
    configure(tmp_path)
    git(tmp_path, "init", "--quiet")
    (tmp_path / "assignment-2.md").write_text("private-unit-test-key", encoding="utf-8")
    git(tmp_path, "add", "-f", ".env", "assignment-2.md")
    assert check_secrets.main(["--root", str(tmp_path), "--staged"]) == 1
    output = capsys.readouterr().out
    assert "private-unit-test-key" not in output
    assert "private-api.example.test" not in output
    assert {row["path"] for row in json.loads(output)["findings"]} == {".env", "assignment-2.md"}


def test_staged_scan_reads_index_even_after_working_file_is_cleaned(tmp_path):
    configure(tmp_path)
    git(tmp_path, "init", "--quiet")
    path = tmp_path / "result.json"
    path.write_text('{"error":"connection failed at private-api.example.test"}', encoding="utf-8")
    git(tmp_path, "add", "result.json")
    path.write_text('{"error":"[REDACTED]"}', encoding="utf-8")
    assert check_secrets.scan(tmp_path)["findings"] == []
    findings = check_secrets.scan(tmp_path, staged=True)["findings"]
    assert len(findings) == 1 and findings[0]["path"] == "result.json"


def test_secret_collection_checks_hidden_dotenv_and_environment_values(tmp_path, monkeypatch):
    configure(tmp_path)
    monkeypatch.setenv("LITERATURE_API_KEY", "different-environment-test-key")
    tokens = check_secrets.secret_tokens(tmp_path)
    assert b"private-unit-test-key" in tokens
    assert b"different-environment-test-key" in tokens
    assert b"private-api.example.test" in tokens


def test_compressed_office_xml_is_scanned():
    output = io.BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", "<text>private-unit-test-key</text>")
    assert b"private-unit-test-key" not in output.getvalue()
    assert check_secrets.inspect_content("report.docx", output.getvalue(), [b"private-unit-test-key"])


def test_compressed_pdf_text_is_scanned():
    output = io.BytesIO()
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
    })
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 40 750 Td (private-api.example.test) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream.flate_encode())
    writer.write(output)
    assert b"private-api.example.test" not in output.getvalue()
    assert check_secrets.inspect_content("report.pdf", output.getvalue(), [b"private-api.example.test"]) == "private value in PDF text, metadata or links"


def test_staged_check_requires_repository_without_creating_one(tmp_path):
    configure(tmp_path)
    with pytest.raises(ValueError, match="No local Git repository"):
        check_secrets.scan(tmp_path, staged=True)
    assert not (tmp_path / ".git").exists()


def test_reported_filenames_do_not_echo_secret_tokens(tmp_path):
    configure(tmp_path)
    (tmp_path / "private-unit-test-key.txt").write_text("safe content", encoding="utf-8")
    result = check_secrets.scan(tmp_path)
    serialized = json.dumps(result)
    assert result["findings"]
    assert "private-unit-test-key" not in serialized
    assert "[REDACTED].txt" in serialized
