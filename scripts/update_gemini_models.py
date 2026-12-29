"""
Autonomous Gemini Model Scanner.
Discovers, validates, and updates the best operational free-tier Gemini model in config.py.
"""

from __future__ import annotations

import os
import re

import requests
from dotenv import load_dotenv

load_dotenv()

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

if not GEMINI_API_KEY:
    print("[error] GEMINI_API_KEY is not set.")
    exit(1)

# Explicit priority order for the latest free-tier general-purpose models
PRIORITY_MODELS = (
    "gemini-helium",
    "gemini-4-helium",
    "gemini-4-hydrogen",
)


def _headers() -> dict[str, str]:
    return {
        "x-goog-api-key": GEMINI_API_KEY,
        "Content-Type": "application/json",
    }


def test_model(session: requests.Session, model_name: str) -> bool:
    """Validate that a model candidate responds with HTTP 200."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
    payload = {"contents": [{"parts": [{"text": "ping"}]}]}
    try:
        res = session.post(url, json=payload, headers=_headers(), timeout=25)
        if res.status_code == 200:
            return True
        print(f"[warning] Health-check for {model_name} returned HTTP {res.status_code}")
        return False
    except Exception as err:
        print(f"[warning] Health-check for {model_name} failed: {type(err).__name__}")
        return False


def get_ranked_candidates(session: requests.Session) -> list[str]:
    """Fetch available models and rank modern free-tier candidates ahead of legacy flash versions."""
    url = "https://generativelanguage.googleapis.com/v1beta/models"
    res = session.get(url, headers={"x-goog-api-key": GEMINI_API_KEY}, timeout=12)
    if not res.ok:
        print(f"[warning] Failed to fetch remote models list (HTTP {res.status_code}).")
        return []

    available: set[str] = set()
    flash_candidates: list[tuple[float, str]] = []

    for m in res.json().get("models", []):
        if "generateContent" not in m.get("supportedGenerationMethods", []):
            continue
        raw_name = m.get("name", "")
        clean_name = raw_name.replace("models/", "")
        available.add(clean_name)

        match_flash = re.match(r"^gemini-(\d+\.\d+)-flash$", clean_name)
        if match_flash:
            flash_candidates.append((float(match_flash.group(1)), clean_name))

    flash_candidates.sort(key=lambda x: x[0], reverse=True)

    ranked = [m for m in PRIORITY_MODELS if m in available]
    ranked.extend(name for _, name in flash_candidates if name not in ranked)
    return ranked


def get_latest_working_model(session: requests.Session) -> str | None:
    """Return the highest-ranked model that passes a live health-check."""
    try:
        candidates = get_ranked_candidates(session)
        for model_name in candidates:
            print(f"[info] Testing candidate {model_name}...")
            if test_model(session, model_name):
                print(f"[success] Model verified: {model_name}")
                return model_name
        return None
    except Exception as err:
        print(f"[error] Model discovery failed: {type(err).__name__}")
        return None


def update_config(filepath: str, latest_model: str) -> bool:
    """Update MODEL constant in config.py."""
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            content = f.read()

        new_content = re.sub(
            r'^MODEL\s*=\s*"[^"]+"',
            f'MODEL = "{latest_model}"',
            content,
            flags=re.MULTILINE,
        )

        if new_content != content:
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(new_content)
            print(f"[success] Updated {filepath} -> MODEL={latest_model}")
            return True
        return False
    except FileNotFoundError:
        print(f"[error] Target config file not found: {filepath}")
        return False


def main() -> None:
    print("[start] Checking for latest operational Gemini model...")
    with requests.Session() as session:
        latest = get_latest_working_model(session)
        if not latest:
            print("[warning] No candidate passed health-check; keeping current MODEL.")
            return

        print(f"[info] Selected Model: {latest}")
        if update_config("scripts/config.py", latest):
            print("[success] MODELS_UPDATED=true")
        else:
            print("[info] Model is already up to date.")


if __name__ == "__main__":
    main()
