"""Resolve deployment-specific judge IDs without guessing or falling back."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import re

import httpx

from .config import Settings, redact
from .storage import fingerprint, read_jsonl

LEGACY_JUDGE_NAMES = {
    "azsydsttjnlbfjbgqnwd": "GPT OSS 120B",
    "wnofibsjlomanbprgbdp": "Gemma4 26B MoE",
}


def _normalized(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def _legacy_judge(value: str) -> bool:
    return value in LEGACY_JUDGE_NAMES or _normalized(value) in {
        _normalized(name) for name in LEGACY_JUDGE_NAMES.values()
    }


def list_judge_models(settings: Settings) -> list[dict]:
    """Return only public model identities, never endpoint or credentials."""
    if not settings.judge_base_url or not settings.judge_api_key:
        raise ValueError("Set JUDGE_BASE_URL and JUDGE_API_KEY in .env to read the judge model catalogue")
    if not settings.judge_base_url.startswith("https://"):
        raise ValueError("The judge endpoint must use HTTPS")
    try:
        with httpx.Client(timeout=min(settings.judge_timeout, 30),
                          headers={"Authorization": "Bearer " + settings.judge_api_key}) as client:
            response = client.get(settings.judge_base_url.rstrip("/") + "/models")
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:
        raise ValueError(redact(f"Cannot read Lehmus model catalogue: {type(exc).__name__}: {exc}",
                                settings.secret_values())) from None
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip()
        for row in rows
    ):
        raise ValueError("Lehmus model catalogue must contain a data list with nonempty model IDs")
    return [{"id": row["id"],
             "name": next((row[key].strip() for key in ("display_name", "name")
                           if isinstance(row.get(key), str) and row[key].strip()), row["id"])}
            for row in rows]


def resolve_judge(settings: Settings, *, allow_legacy: bool = False) -> Settings:
    """Check availability before creating or replacing any evaluation files."""
    selection = settings.judge_model or settings.judge_model_name
    if not selection:
        raise ValueError("Set JUDGE_MODEL to an actual Lehmus ID or JUDGE_MODEL_NAME to a catalogue display name")
    if _legacy_judge(selection) and not allow_legacy:
        raise ValueError("Legacy judges are disabled for new evaluations; choose a configured judge. "
                         "Run 'literature-eval models' to check the configured catalogue.")
    rows = list_judge_models(settings)
    matches = ([row for row in rows if row["id"] == settings.judge_model]
               if settings.judge_model else
               [row for row in rows if any(_normalized(value) == _normalized(selection)
                                           for value in (row["id"], row["name"]))])
    if len(matches) != 1:
        detail = "not available in" if not matches else "ambiguous in"
        raise ValueError(f"Selected judge {selection!r} is {detail} the configured Lehmus catalogue. "
                         "Run 'literature-eval models' and select an available judge ID or display name.")
    chosen = matches[0]
    if not allow_legacy and (_legacy_judge(chosen["id"]) or _legacy_judge(chosen["name"])):
        raise ValueError("Legacy judges are disabled for new evaluations; choose a configured judge. "
                         "Run 'literature-eval models' to check the configured catalogue.")
    return replace(settings, judge_model=chosen["id"], judge_model_name=chosen["name"],
                   resolved_judge_model_name=chosen["name"])


def validate_judge_output(output_dir: Path, model: str) -> None:
    """A different judge gets a different run, including failed checkpoints."""
    path = output_dir / "evaluation.json"
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    model_ids = {row["model"] for row in read_jsonl(output_dir / "metric_scores.jsonl")
                 if row.get("model")}
    if previous.get("judge_model"):
        model_ids.add(previous["judge_model"])
    if model_ids - {model}:
        raise ValueError("This output directory contains results from a different judge. "
                         "Use a separate --output-dir to preserve those observations.")


def default_judge_output(root: Path, settings: Settings) -> Path:
    """Leave the submitted historical evaluation intact when changing judges."""
    current = root / "results"
    path = current / "evaluation.json"
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if previous.get("judge_model") == settings.judge_model:
        return current
    label = re.sub(r"[^A-Za-z0-9._-]+", "-", settings.judge_model_name).strip(".-")[:60] or "judge"
    return current / "judge-runs" / f"{label}-{fingerprint(settings.judge_model)[:8]}"
