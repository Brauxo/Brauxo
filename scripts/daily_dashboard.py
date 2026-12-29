"""
Daily Signal Engine.
Fetches top HackerNews engineering discussions concurrently, deduplicates against
the previous README snapshot, and uses Gemini structured JSON output to curate
three high-signal, clickable links into a minimal README.md.
"""

from __future__ import annotations

import datetime
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Optional
from urllib.parse import quote

import requests
from dotenv import load_dotenv

from config import FALLBACK_MODELS, MODEL

load_dotenv()

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
README_PATH = "README.md"
ASK_URL = "https://github.com/Brauxo/Brauxo/issues/new?template=ask-ai.yml"
HN_API = "https://hacker-news.firebaseio.com/v0"
PARIS_WEATHER_URL = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude=48.8566&longitude=2.3522"
    "&current=temperature_2m,weather_code"
    "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
    "&timezone=Europe%2FParis"
)
PARIS_AQI_URL = (
    "https://air-quality-api.open-meteo.com/v1/air-quality"
    "?latitude=48.8566&longitude=2.3522"
    "&current=european_aqi"
    "&timezone=Europe%2FParis"
)

WMO_LABELS: dict[int, str] = {
    0: "Clear",
    1: "Mostly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Rime fog",
    51: "Drizzle",
    53: "Drizzle",
    55: "Heavy drizzle",
    61: "Light rain",
    63: "Rain",
    65: "Heavy rain",
    71: "Light snow",
    73: "Snow",
    75: "Heavy snow",
    80: "Showers",
    81: "Showers",
    82: "Heavy showers",
    95: "Thunderstorm",
}

if not GEMINI_API_KEY:
    print("[error] GEMINI_API_KEY is not set.")
    exit(1)


@dataclass(frozen=True)
class Story:
    title: str
    url: str
    score: int
    comments: int


@dataclass(frozen=True)
class DigestItem:
    title: str
    url: str
    summary: str


def _extract_previous_urls(path: str = README_PATH) -> set[str]:
    """Read URLs already shown in the current README dashboard to avoid daily repeats."""
    if not os.path.exists(path):
        return set()
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    match = re.search(r"<!--AI_DASHBOARD_START-->(.*?)<!--AI_DASHBOARD_END-->", content, re.DOTALL)
    if not match:
        return set()
    return set(re.findall(r"\]\((https?://[^)\s]+)\)", match.group(1)))


def _fetch_hn_item(story_id: int) -> Optional[Story]:
    try:
        resp = requests.get(f"{HN_API}/item/{story_id}.json", timeout=5)
        if not resp.ok:
            return None
        item = resp.json()
        if not item or item.get("type") != "story" or not item.get("title"):
            return None
        url = item.get("url") or f"https://news.ycombinator.com/item?id={story_id}"
        return Story(
            title=item["title"].strip(),
            url=url.strip(),
            score=int(item.get("score") or 0),
            comments=int(item.get("descendants") or 0),
        )
    except Exception:
        return None


def fetch_hn_stories(limit: int = 25, excluded_urls: set[str] | None = None) -> list[Story]:
    """Fetch top HackerNews stories concurrently and drop previously featured URLs."""
    excluded = excluded_urls or set()
    try:
        resp = requests.get(f"{HN_API}/topstories.json", timeout=8)
        if not resp.ok:
            return []
        story_ids = resp.json()[:limit]
    except Exception as err:
        print(f"[warning] HackerNews index fetch failed: {err}")
        return []

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_fetch_hn_item, story_ids))

    fresh = [s for s in results if s is not None and s.url not in excluded]
    if len(fresh) >= 3:
        return fresh
    return [s for s in results if s is not None]


def call_gemini_json(session: requests.Session, prompt: str) -> tuple[Optional[list[dict]], str]:
    """Call Gemini with JSON response mode and cascading model fallback."""
    candidates = [MODEL] + [m for m in FALLBACK_MODELS if m != MODEL]
    headers = {
        "x-goog-api-key": GEMINI_API_KEY,
        "Content-Type": "application/json",
    }
    for model_name in candidates:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        gen_config: dict = {
            "responseMimeType": "application/json",
            "temperature": 0.2,
        }
        if any(tag in model_name for tag in ("helium", "hydrogen", "gemini-4")):
            gen_config["thinkingConfig"] = {"thinkingLevel": "LOW"}

        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": gen_config,
        }
        try:
            print(f"[info] Calling {model_name}...", flush=True)
            resp = session.post(url, json=payload, headers=headers, timeout=120)
            if not resp.ok:
                print(f"[warning] Model {model_name} returned HTTP {resp.status_code}: {resp.text[:160]}", flush=True)
                continue
            parts = resp.json()["candidates"][0]["content"]["parts"]
            text_parts = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
            raw_text = "\n".join(text_parts).strip()
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE).strip()
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError:
                match = re.search(r"\[.*\]", raw_text, re.DOTALL)
                if not match:
                    print(f"[warning] Model {model_name} non-JSON preview: {raw_text[:160]!r}", flush=True)
                    continue
                parsed = json.loads(match.group(0))
            if isinstance(parsed, list) and len(parsed) >= 1:
                print(f"[success] Structured digest received from {model_name}", flush=True)
                return parsed, model_name
            print(f"[warning] Model {model_name} returned unexpected JSON shape", flush=True)
        except Exception as err:
            print(f"[warning] Model {model_name} failed: {type(err).__name__}", flush=True)

    return None, MODEL


def curate_digest(session: requests.Session, stories: list[Story]) -> tuple[list[DigestItem], str]:
    """Select the 3 most relevant engineering/AI/data/infra stories with one-line summaries."""
    if not stories:
        return [], MODEL

    valid_urls = {s.url for s in stories}
    feed_lines = "\n".join(
        f"- [{s.score} pts | {s.comments} comments] {s.title} | {s.url}"
        for s in stories
    )

    prompt = f"""Select the 3 most valuable HackerNews stories for a software/data/AI systems engineer from the list below.
Prefer: distributed systems, databases, AI/ML engineering, developer tooling, cloud/infra, security, performance, Linux/hardware.
Avoid: politics, lifestyle, clickbait, drama, funding gossip.

Return ONLY a JSON array of exactly 3 objects with these keys:
- "title": concise, clean title (max 80 chars, no clickbait)
- "url": exact URL copied verbatim from the list below
- "summary": one crisp, factual English sentence (max 20 words) explaining what it is or why it matters. No buzzwords, no hype, no first person.

Stories:
{feed_lines}
"""

    parsed, used_model = call_gemini_json(session, prompt)
    items: list[DigestItem] = []

    if parsed:
        for entry in parsed:
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("title", "")).strip()
            url = str(entry.get("url", "")).strip()
            summary = str(entry.get("summary", "")).strip().replace("\n", " ")
            if title and url in valid_urls and summary:
                items.append(DigestItem(title=title, url=url, summary=summary))
            if len(items) == 3:
                break

    if not items:
        # Deterministic fallback: top 3 stories by score when Gemini is unreachable
        top = sorted(stories, key=lambda s: s.score, reverse=True)[:3]
        items = [
            DigestItem(title=s.title, url=s.url, summary=f"{s.score} points · {s.comments} comments on HackerNews.")
            for s in top
        ]
        used_model = "hn-top"

    return items, used_model


def _temp_color(temp_c: float) -> str:
    """Return hex badge color from cold blue to hot red."""
    if temp_c < 5:
        return "2563eb"  # Cold blue
    if temp_c < 12:
        return "0284c7"  # Cool blue
    if temp_c < 18:
        return "0d9488"  # Mild teal
    if temp_c < 24:
        return "d97706"  # Warm orange
    return "dc2626"      # Hot red


def _aqi_status_and_color(aqi: int) -> tuple[str, str]:
    """Return (label, hex_color) from European AQI (green -> orange -> red)."""
    if aqi <= 40:
        return ("Good" if aqi <= 20 else "Fair"), "16a34a"
    if aqi <= 60:
        return "Moderate", "ea580c"
    return ("Poor" if aqi <= 80 else "Bad"), "dc2626"


def fetch_weather(session: requests.Session) -> Optional[tuple[str, str]]:
    """Fetch concise Paris weather summary and temperature-based hex color."""
    try:
        resp = session.get(PARIS_WEATHER_URL, timeout=6)
        if not resp.ok:
            return None
        data = resp.json()
        current = data.get("current", {})
        daily = data.get("daily", {})

        temp = round(current["temperature_2m"])
        t_min = round(daily["temperature_2m_min"][0])
        t_max = round(daily["temperature_2m_max"][0])
        rain = int(daily.get("precipitation_probability_max", [0])[0] or 0)
        condition = WMO_LABELS.get(int(current.get("weather_code", 0)), "Cloudy")

        parts = [f"{temp}°C ({t_min}–{t_max}°C)", condition]
        if rain >= 20:
            parts.append(f"Rain {rain}%")
        return " · ".join(parts), _temp_color(current["temperature_2m"])
    except Exception as err:
        print(f"[warning] Open-Meteo fetch failed: {type(err).__name__}")
        return None


def fetch_air_quality(session: requests.Session) -> Optional[tuple[str, str]]:
    """Fetch Paris European AQI and semantic color (green / orange / red)."""
    try:
        resp = session.get(PARIS_AQI_URL, timeout=6)
        if not resp.ok:
            return None
        aqi_val = resp.json().get("current", {}).get("european_aqi")
        if aqi_val is None:
            return None
        aqi = int(round(aqi_val))
        label, color = _aqi_status_and_color(aqi)
        return f"{label} ({aqi})", color
    except Exception as err:
        print(f"[warning] Open-Meteo AQI fetch failed: {type(err).__name__}")
        return None


def _badge_escape(text: str) -> str:
    """Escape text for shields.io static badge path segments."""
    doubled = text.replace("-", "--").replace("_", "__")
    return quote(doubled, safe="")


def render_dashboard(
    items: list[DigestItem],
    used_model: str,
    weather: Optional[tuple[str, str]] = None,
    air_quality: Optional[tuple[str, str]] = None,
) -> str:
    current_date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    badge_date = _badge_escape(current_date)
    badge_model = _badge_escape(used_model)

    lines = [
        '<div align="center">',
        f'  <img src="https://img.shields.io/badge/Daily%20Signal-{badge_date}-0f172a?style=flat-square" alt="Date" />',
        f'  <img src="https://img.shields.io/badge/model-{badge_model}-6366f1?style=flat-square" alt="Model" />',
    ]
    if weather:
        w_text, w_color = weather
        lines.append(
            f'  <img src="https://img.shields.io/badge/Paris-{_badge_escape(w_text)}-{w_color}?style=flat-square" alt="Paris Weather" />'
        )
    if air_quality:
        a_text, a_color = air_quality
        lines.append(
            f'  <img src="https://img.shields.io/badge/Air-{_badge_escape(a_text)}-{a_color}?style=flat-square" alt="Paris Air Quality" />'
        )
    lines.extend([
        f'  <a href="{ASK_URL}"><img src="https://img.shields.io/badge/Q%26A-Open%20Issue-475569?style=flat-square&logo=github&logoColor=white" alt="Ask a question" /></a>',
        "</div>",
        "",
        "<br>",
        "",
    ])

    if not items:
        lines.append("> *HackerNews feed temporarily unavailable — weather and air quality updated.*")
    else:
        for idx, item in enumerate(items, 1):
            lines.append(f"> **{idx}. [{item.title}]({item.url})**  ")
            lines.append(f"> {item.summary}")
            if idx < len(items):
                lines.append(">")

    return "\n".join(lines)


def update_readme(dashboard_md: str, path: str = README_PATH) -> None:
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()

    pattern = re.compile(r"<!--AI_DASHBOARD_START-->.*?<!--AI_DASHBOARD_END-->", re.DOTALL)
    replacement = f"<!--AI_DASHBOARD_START-->\n{dashboard_md}\n<!--AI_DASHBOARD_END-->"

    if pattern.search(content):
        updated = pattern.sub(replacement, content)
    else:
        updated = replacement + "\n\n" + content

    with open(path, "w", encoding="utf-8") as f:
        f.write(updated)


def main() -> None:
    print("[start] Daily Signal synchronization...")
    previous_urls = _extract_previous_urls()
    stories = fetch_hn_stories(limit=25, excluded_urls=previous_urls)
    print(f"[info] Fetched {len(stories)} candidate HN stories ({len(previous_urls)} excluded).")

    with requests.Session() as session:
        weather = fetch_weather(session)
        air_quality = fetch_air_quality(session)
        items, used_model = curate_digest(session, stories)

    dashboard = render_dashboard(items, used_model, weather, air_quality)
    update_readme(dashboard)
    print(f"[success] README updated with {len(items)} items using {used_model}.")


if __name__ == "__main__":
    main()
