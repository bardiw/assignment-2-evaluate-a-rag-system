"""Private configuration; never persist credentials in result artifacts."""
from dataclasses import dataclass, field
import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

DEFAULT_JUDGE_MODEL_NAME = "Gemma 4 31B"
DEFAULT_SMALL_JUDGE_MODEL_NAME = "Gemma 4 31B"


@dataclass(frozen=True)
class Settings:
    api_base_url: str = field(default="", repr=False)
    api_key: str = field(default="", repr=False)
    judge_base_url: str = field(default="", repr=False)
    judge_api_key: str = field(default="", repr=False)
    # Lehmus IDs are deployment-specific: resolve these names from its catalogue.
    judge_model: str = ""
    judge_small_model: str = ""
    judge_timeout: float = 180
    judge_max_completion_tokens: int = 4096
    judge_model_name: str = DEFAULT_JUDGE_MODEL_NAME
    judge_small_model_name: str = DEFAULT_SMALL_JUDGE_MODEL_NAME
    resolved_judge_model_name: str = ""

    @classmethod
    def load(cls, root: Path):
        load_dotenv(root / ".env", override=False)
        return cls(
            api_base_url=os.getenv("LITERATURE_API_BASE_URL", "").rstrip("/"),
            api_key=os.getenv("LITERATURE_API_KEY", ""),
            judge_base_url=os.getenv("JUDGE_BASE_URL", "").rstrip("/"),
            judge_api_key=os.getenv("JUDGE_API_KEY", ""),
            judge_model=os.getenv("JUDGE_MODEL", "").strip(),
            judge_small_model=os.getenv("JUDGE_SMALL_MODEL", "").strip(),
            judge_timeout=float(os.getenv("JUDGE_TIMEOUT", "180")),
            judge_model_name=os.getenv("JUDGE_MODEL_NAME", DEFAULT_JUDGE_MODEL_NAME).strip(),
            judge_small_model_name=os.getenv("JUDGE_SMALL_MODEL_NAME", DEFAULT_SMALL_JUDGE_MODEL_NAME).strip(),
        )

    def secret_values(self):
        return [v for v in (self.api_base_url, self.api_key, self.judge_base_url,
                            self.judge_api_key) if v]

    def require_endpoint(self):
        if not self.api_base_url or not self.api_key:
            raise ValueError("Set LITERATURE_API_BASE_URL and LITERATURE_API_KEY in .env")
        if not self.api_base_url.startswith("https://"):
            raise ValueError("The endpoint must use HTTPS")


def redact(value, secrets):
    """Hide configured credentials and service hosts throughout JSON-like data."""
    tokens = set(filter(None, secrets))
    for secret in tuple(tokens):
        if secret.startswith(("http://", "https://")):
            # Connection errors can mention only the host, without the base URL.
            try:
                host = urlsplit(secret).hostname
            except ValueError:
                host = None
            if host:
                tokens.add(host)
    ordered = sorted(tokens, key=len, reverse=True)

    def replace(item):
        if isinstance(item, str):
            for secret in ordered:
                item = item.replace(secret, "[REDACTED]")
            return item
        if isinstance(item, dict):
            return {replace(key): replace(content) for key, content in item.items()}
        if isinstance(item, list):
            return [replace(content) for content in item]
        return item

    return replace(value)
