"""Delivery checks: source evidence stays honest and secrets never enter ZIPs."""

from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from literature_eval.package import package_submission


class PackagingTests(unittest.TestCase):
    def test_allowlist_and_checksum_manifest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "README.md").write_text("run instructions", encoding="utf-8")
            (root / ".gitattributes").write_text(".githooks/* text eol=lf\n", encoding="utf-8")
            (root / ".githooks").mkdir()
            (root / ".githooks" / "pre-commit").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (root / ".env").write_text("KEY=secret-token", encoding="utf-8")
            (root / "assignment-2.md").write_text("secret-token", encoding="utf-8")
            (root / ".cache").mkdir()
            (root / ".cache" / "raw.json").write_text("secret-token", encoding="utf-8")
            (root / "results").mkdir()
            (root / "results" / "summary.json").write_text('{"count":1}', encoding="utf-8")
            (root / "results" / "~$Evaluation-report-completed.docx").write_bytes(b"not a DOCX archive")
            (root / "scripts").mkdir()
            (root / "scripts" / "check_evidence.py").write_text("print('check saved evidence')", encoding="utf-8")
            destination = package_submission(root, root / "submission.zip", ["secret-token"])
            with ZipFile(destination) as archive:
                self.assertEqual(set(archive.namelist()), {"README.md", ".gitattributes", ".githooks/pre-commit", "results/summary.json", "scripts/check_evidence.py", "MANIFEST.sha256"})
                for line in archive.read("MANIFEST.sha256").decode().splitlines():
                    checksum, name = line.split("  ", 1)
                    self.assertEqual(checksum, hashlib.sha256(archive.read(name)).hexdigest())

    def test_rejects_configured_service_hostname_without_exposing_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "README.md").write_text("https://private.example.test/v1/context", encoding="utf-8")
            with self.assertRaises(ValueError) as raised:
                package_submission(root, root / "submission.zip", ["https://private.example.test"])
            self.assertIn("README.md", str(raised.exception))
            self.assertNotIn("private.example.test", str(raised.exception))
            self.assertFalse((root / "submission.zip").exists())

    def test_checks_inside_compressed_docx(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "results").mkdir()
            with ZipFile(root / "results" / "evidence.docx", "w") as document:
                document.writestr("word/document.xml", "<text>secret-token</text>")
            with self.assertRaises(ValueError):
                package_submission(root, root / "submission.zip", ["secret-token"])


if __name__ == "__main__":
    unittest.main()
