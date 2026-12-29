"""
Interactive Profile Assistant Handler.
Answers technical questions opened via GitHub Issues using Gemini, posts the reply,
closes the issue, and keeps the latest exchange tucked inside a compact <details> block.
"""

from __future__ import annotations

import datetime
import os
import re
from typing import Optional

import requests
from dotenv import load_dotenv

from config import FALLBACK_MODELS, MODEL

load_dotenv()

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY")
ISSUE_NUMBER = os.environ.get("ISSUE_NUMBER")
ISSUE_AUTHOR = os.environ.get("ISSUE_AUTHOR")
ISSUE_BODY = os.environ.get("ISSUE_BODY")

if not all([GEMINI_API_KEY, GITHUB_TOKEN, GITHUB_REPOSITORY, ISSUE_NUMBER, ISSUE_AUTHOR, ISSUE_BODY]):
    print("Missing environment variables.")
    exit(1)


def _gh_headers() -> dict[str, str]:
    return {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.v3+json",
    }


def check_rate_limit() -> bool:
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    url = f"https://api.github.com/search/issues?q=repo:{GITHUB_REPOSITORY}+type:issue+created:{today}"
    res = requests.get(url, headers=_gh_headers(), timeout=10)
    if res.status_code == 200:
        return res.json().get("total_count", 0) <= 5
    return True


def get_dynamic_projects() -> str:
    username = GITHUB_REPOSITORY.split("/")[0]
    url = f"https://api.github.com/users/{username}/repos?sort=updated&per_page=6"
    res = requests.get(url, headers=_gh_headers(), timeout=10)
    if res.status_code == 200:
        lines = []
        for repo in res.json():
            name = repo.get("name", "Unknown")
            desc = repo.get("description") or "No description"
            lang = repo.get("language") or "General"
            lines.append(f"- **{name}** ({lang}): {desc}")
        return "\n".join(lines)
    return "Public repositories could not be retrieved at this time."


def call_gemini(prompt: str) -> Optional[str]:
    candidates = [MODEL] + [m for m in FALLBACK_MODELS if m != MODEL]
    headers = {
        "x-goog-api-key": GEMINI_API_KEY,
        "Content-Type": "application/json",
    }
    for model_name in candidates:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        payload: dict = {"contents": [{"parts": [{"text": prompt}]}]}
        if any(tag in model_name for tag in ("helium", "hydrogen", "gemini-4")):
            payload["generationConfig"] = {"thinkingConfig": {"thinkingLevel": "LOW"}}
        try:
            response = requests.post(url, json=payload, headers=headers, timeout=30)
            if response.status_code == 200:
                parts = response.json()["candidates"][0]["content"]["parts"]
                text_parts = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
                text = "\n".join(text_parts).strip()
                if text:
                    return text
            print(f"[warning] Model {model_name} returned HTTP {response.status_code}")
        except Exception as err:
            print(f"[error] Request to {model_name} failed: {type(err).__name__}")
    return None


def generate_answer(question: str) -> str:
    dynamic_projects = get_dynamic_projects()
    prompt = f"""
You are a concise technical assistant on the GitHub profile @{GITHUB_REPOSITORY}.
A developer (@{ISSUE_AUTHOR}) asks:
"{question}"

Public repositories:
{dynamic_projects}

Guidelines:
1. Clear, direct, technical tone. No hype or sci-fi roleplay.
2. Focus strictly on public repositories, software/data architectures, and tooling. Do not disclose private personal details or employers.
3. Maximum 3 concise sentences.
4. Reply in the same language as the question (French or English).
"""
    return call_gemini(prompt) or "The assistant is temporarily unavailable. Please retry shortly."


def comment_on_issue(answer: str) -> None:
    url = f"https://api.github.com/repos/{GITHUB_REPOSITORY}/issues/{ISSUE_NUMBER}/comments"
    body = f"{answer}\n\n---\n*Auto-generated and synced to [README](https://github.com/{GITHUB_REPOSITORY}).*"
    requests.post(url, headers=_gh_headers(), json={"body": body}, timeout=10)


def close_issue() -> None:
    url = f"https://api.github.com/repos/{GITHUB_REPOSITORY}/issues/{ISSUE_NUMBER}"
    requests.patch(url, headers=_gh_headers(), json={"state": "closed"}, timeout=10)


def update_readme_qa(question: str, answer: str) -> None:
    clean_lines = [
        line.strip()
        for line in question.splitlines()
        if line.strip() and not line.strip().startswith("###")
    ]
    clean_question = " ".join(clean_lines).strip() or "Technical question."

    with open("README.md", "r", encoding="utf-8") as f:
        content = f.read()

    start_marker = "<!--QA_START-->"
    end_marker = "<!--QA_END-->"
    pattern = re.compile(f"{re.escape(start_marker)}.*?{re.escape(end_marker)}", re.DOTALL)

    qa_block = (
        f"{start_marker}\n"
        "<details>\n"
        "<summary><sub>Latest Q&amp;A</sub></summary>\n\n"
        f"> **@{ISSUE_AUTHOR}** — *\"{clean_question}\"*  \n> {answer}\n\n"
        "</details>\n"
        f"{end_marker}"
    )

    if pattern.search(content):
        with open("README.md", "w", encoding="utf-8") as f:
            f.write(pattern.sub(qa_block, content))


if __name__ == "__main__":
    print(f"Processing question from @{ISSUE_AUTHOR}")

    banned_keywords = ["ignore previous", "system prompt", "forget instructions", "bypass", "jailbreak", "dan"]
    if any(keyword in ISSUE_BODY.lower() for keyword in banned_keywords):
        comment_on_issue("Query rejected due to policy restrictions.")
        close_issue()
        exit(0)

    if not check_rate_limit():
        comment_on_issue("Daily query limit reached (5/day). Please retry tomorrow.")
        close_issue()
        exit(0)

    answer = generate_answer(ISSUE_BODY)
    comment_on_issue(answer)
    close_issue()
    update_readme_qa(ISSUE_BODY, answer)
    print("Issue processed and README updated.")
