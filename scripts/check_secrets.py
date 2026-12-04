"""Check Git candidates for private configuration and known API credentials."""
from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import quote, urlsplit
from zipfile import BadZipFile, ZipFile

from dotenv import dotenv_values

SECRET_NAMES = ("LITERATURE_API_BASE_URL", "LITERATURE_API_KEY", "JUDGE_BASE_URL", "JUDGE_API_KEY")
PRIVATE_PARTS = {".git", ".cache", ".venv", "venv", "__pycache__", ".pytest_cache", "dist", "private", "cache", "private-cache", "private_cache", "private-sources", "private_sources", "source-files", "source_files", "sources", "sourcefiles", "papers"}


def secret_tokens(root: Path) -> list[bytes]:
    """Check both sources even when an environment override hides a dotenv value."""
    local = dotenv_values(root / ".env")
    values = {value for key in SECRET_NAMES for value in (local.get(key), os.environ.get(key)) if value}
    for value in list(values):
        if value.startswith(("https://", "http://")):
            try:
                host = urlsplit(value).hostname
            except ValueError:
                host = None
            if host:
                values.add(host)
        values.add(value.rstrip("/"))
        values.add(quote(value, safe=""))
        values.add(json.dumps(value)[1:-1])
    return sorted({value.encode("utf-8") for value in values if value}, key=len, reverse=True)


def protected_path(name: str) -> bool:
    parts = Path(name).parts
    return (any(part.lower() in PRIVATE_PARTS for part in parts)
            or any(part.lower().startswith(".env") and part != ".env.example" for part in parts)
            or bool(re.search(r"assignment[-_ ]2", Path(name).name, re.I))
            or Path(name).name.startswith("~$"))


def inspect_content(name: str, data: bytes, tokens: list[bytes], depth: int = 0) -> str | None:
    if any(token in data or token in name.encode("utf-8") for token in tokens):
        return "contains a configured private value or API hostname"
    suffix = Path(name).suffix.lower()
    if suffix in {".docx", ".xlsx", ".pptx", ".zip"}:
        if depth >= 3:
            return "nested archive exceeds inspection depth"
        try:
            with ZipFile(io.BytesIO(data)) as archive:
                for member in archive.infolist():
                    if member.is_dir():
                        continue
                    if inspect_content(member.filename, archive.read(member), tokens, depth + 1):
                        return "private value or unreadable content inside an archive"
        except (BadZipFile, RuntimeError, OSError):
            return "cannot inspect archive content"
    elif suffix == ".pdf":
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data), strict=False)
            texts = [str(reader.metadata or {})]
            for page in reader.pages:
                texts.append(page.extract_text() or "")
                for annotation in page.get("/Annots", []):
                    texts.append(str(annotation.get_object()))
            if any(token in "\n".join(texts).encode("utf-8") for token in tokens):
                return "private value in PDF text, metadata or links"
        except Exception:
            return "cannot inspect PDF content; install the documented dependencies or review the file"
    return None


def _git(root: Path, args: list[str], metadata: Path | None = None) -> bytes:
    command = ["git", "-c", "safe.directory=" + root.as_posix()]
    command += (["--git-dir=" + str(metadata), "--work-tree=" + str(root)] if metadata else ["-C", str(root)])
    result = subprocess.run(command + args, capture_output=True)
    if result.returncode:
        raise ValueError("Git could not read the file list or index; no content was printed")
    return result.stdout


def scan(root: Path, *, staged: bool = False) -> dict:
    root = root.resolve()
    tokens = secret_tokens(root)
    metadata = None
    temporary = None
    # A private temporary repository applies .gitignore before the first git init.
    if not (root / ".git").exists():
        if staged:
            raise ValueError("No local Git repository exists; run git init and stage the intended files first")
        cache = root / ".cache" / "secret-check"
        cache.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="git-", dir=cache)
        location = Path(temporary.name).resolve()
        assert location.is_relative_to(cache.resolve())
        result = subprocess.run(["git", "init", "--quiet", str(location)], capture_output=True)
        if result.returncode:
            temporary.cleanup()
            raise ValueError("Git initialization for the local check failed")
        metadata = location / ".git"
    try:
        args = (["ls-files", "--cached", "-z"] if staged
                else ["ls-files", "--cached", "--others", "--exclude-standard", "-z"])
        paths = sorted(set(name.decode("utf-8", errors="surrogateescape") for name in _git(root, args, metadata).split(b"\0") if name))
        findings = []
        for name in paths:
            safe_name = name
            for token in tokens:
                safe_name = safe_name.replace(token.decode("utf-8"), "[REDACTED]")
            if protected_path(name):
                findings.append({"path": safe_name, "reason": "private file must not be committed"})
                continue
            path = root / name
            if not staged and (not path.is_file() or path.is_symlink()):
                if path.is_symlink():
                    findings.append({"path": safe_name, "reason": "symbolic link needs manual review"})
                continue
            data = _git(root, ["show", ":" + name]) if staged else path.read_bytes()
            reason = inspect_content(name, data, tokens)
            if reason:
                findings.append({"path": safe_name, "reason": reason})
        return {"scope": "staged index blobs" if staged else "Git-tracked and nonignored working files", "checked_files": len(paths), "configured_values_available": bool(tokens), "findings": findings}
    finally:
        if temporary is not None:
            temporary.cleanup()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--staged", action="store_true", help="Inspect exact staged bytes, including force-added private files")
    args = parser.parse_args(argv)
    try:
        result = scan(args.root, staged=args.staged)
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 1 if result["findings"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
