"""Build a reviewable submission without local credentials or private caches."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile


ROOT_FILES = {
    "README.md", "pyproject.toml", "requirements.txt", "requirements.lock", "requirements-py313.lock",
    ".env.example", ".gitignore", ".gitattributes", ".githooks/pre-commit", "LICENSE",
}
DIRECTORIES = {"src", "scripts", "tests", "data", "results"}
SUFFIXES = {".py", ".ps1", ".json", ".jsonl", ".csv", ".md", ".txt", ".toml", ".docx", ".pdf", ".png"}
EXCLUDED_PARTS = {"__pycache__", ".pytest_cache", ".cache", "cache", "private", "sourcefiles", "papers", "figures"}


def _secret_tokens(secrets: list[str]) -> list[bytes]:
    tokens: set[str] = set()
    for secret in secrets:
        if not secret:
            continue
        tokens.add(secret.rstrip("/"))
        if secret.startswith(("http://", "https://")):
            host = urlsplit(secret).hostname
            if host:
                tokens.add(host)
    return [token.encode("utf-8") for token in tokens if len(token) >= 6]


def _check_content(name: str, content: bytes, tokens: list[bytes]) -> None:
    if any(token in content for token in tokens):
        raise ValueError(f"Submission contains a configured secret in {name}; redact it before packaging.")
    if Path(name).suffix.lower() == ".docx":
        with ZipFile(io.BytesIO(content)) as document:
            for member in document.namelist():
                if member.endswith((".xml", ".rels")):
                    if any(token in document.read(member) for token in tokens):
                        raise ValueError(f"Submission contains a configured secret in {name}; redact it before packaging.")


def package_submission(root: Path, destination: Path, secrets: list[str]) -> Path:
    """Create an allowlisted ZIP and checksum manifest; reject known secrets."""
    root = root.resolve()
    destination = destination.resolve()
    tokens = _secret_tokens(secrets)
    files: list[tuple[str, bytes]] = []
    candidates = [root / name for name in ROOT_FILES]
    for directory in sorted(DIRECTORIES):
        for folder, child_directories, names in os.walk(root / directory):
            child_directories[:] = [name for name in child_directories if name not in EXCLUDED_PARTS and not name.startswith(".") and not name.endswith(".egg-info")]
            candidates.extend(Path(folder) / name for name in names)
    for path in sorted(candidates):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(root)
        if relative.name.startswith(("~$", "Evaluation-report")):
            continue  # Ignore Office lock files.
        if path.resolve() == destination or any(part in EXCLUDED_PARTS for part in relative.parts):
            continue
        allowed = (relative.as_posix() in ROOT_FILES or
                   (len(relative.parts) > 1 and relative.parts[0] in DIRECTORIES
                    and path.suffix.lower() in SUFFIXES))
        if not allowed:
            continue
        if relative.name.startswith(".env") and relative.as_posix() != ".env.example":
            continue
        content = path.read_bytes()
        _check_content(relative.as_posix(), content, tokens)
        files.append((relative.as_posix(), content))
    if not files:
        raise ValueError("No submission files were found.")
    manifest = "".join(f"{hashlib.sha256(content).hexdigest()}  {name}\n" for name, content in files)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
            for name, content in files:
                archive.writestr(name, content)
            archive.writestr("MANIFEST.sha256", manifest.encode("utf-8"))
        os.replace(temporary, destination)
    finally:
        if temporary.exists():
            temporary.unlink()
    return destination
