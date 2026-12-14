"""AI Life Planner.

Wakes up on a schedule, reads your life profile (config.json), pulls the local
weather and fresh community posts, asks Gemini for a weekend plan and sends it
to Telegram.

Gemini returns structured JSON (see ``Plan``) and this script renders the
Telegram HTML itself, so every value is escaped and the message can never
contain a tag Telegram rejects.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv
from pydantic import BaseModel, Field

load_dotenv()

DEFAULT_MODEL = "gemini-3.6-flash"
MEMORY_FILE = Path("memory.json")
MEMORY_DAYS = 60  # forget seen posts after this many days
TELEGRAM_LIMIT = 4096  # Telegram's hard cap on one message
MAX_RETRIES = 5
RETRY_DELAY = 60  # seconds between Gemini retries
# Reddit's API rules ask for "<platform>:<app id>:<version> (by /u/<user>)".
USER_AGENT = "python:ai-life-planner:v2.1 (personal weekend planner)"
REDDIT_TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
REDDIT_API = "https://oauth.reddit.com"


# ---------------------------------------------------------------- plan schema


class DayPlan(BaseModel):
    day: str = Field(description="Day name, e.g. 'Saturday'.")
    weather: str = Field(description="Short weather summary for that day.")
    suggestion: str = Field(description="One concrete activity that fits the weather and logistics.")


class QuestAdvice(BaseModel):
    quest: str = Field(description="The user's quest, shortened.")
    steps: list[str] = Field(description="Specific actions for this weekend: real sites, companies, tactics.")


class NewsItem(BaseModel):
    title: str
    why: str = Field(description="One line on why it matters to this user.")
    url: str


class Plan(BaseModel):
    headline: str = Field(description="One-line opener for the message.")
    days: list[DayPlan]
    quests: list[QuestAdvice]
    news: list[NewsItem] = Field(description="Empty when there is no new community data.")
    sign_off: str = Field(description="Closing line. No questions, no offers of help.")


# ---------------------------------------------------------------- config & memory


def load_config(path: Path | None = None) -> dict:
    """Load the life profile, falling back to the example config."""
    candidates = [path] if path else [Path("config.json"), Path("config.example.json")]
    for candidate in candidates:
        if candidate.exists():
            if candidate.name == "config.example.json" and not path:
                print("⚠️ config.json not found, using config.example.json")
            return json.loads(candidate.read_text(encoding="utf-8"))
    sys.exit(f"❌ Config not found: {', '.join(str(c) for c in candidates)}")


def load_memory(path: Path = MEMORY_FILE, today: date | None = None) -> dict:
    """Load seen posts as {post_id: iso_date}, migrating the old list format."""
    today = today or date.today()
    if not path.exists():
        return {"seen_reddit_posts": {}}
    memory = json.loads(path.read_text(encoding="utf-8"))
    seen = memory.get("seen_reddit_posts", {})
    if isinstance(seen, list):  # v1 stored a bare list of ids
        seen = {post_id: today.isoformat() for post_id in seen}
    memory["seen_reddit_posts"] = seen
    return memory


def prune_memory(memory: dict, today: date | None = None, days: int = MEMORY_DAYS) -> dict:
    """Drop posts seen more than ``days`` ago so memory.json stays small."""
    cutoff = ((today or date.today()) - timedelta(days=days)).isoformat()
    memory["seen_reddit_posts"] = {
        post_id: seen for post_id, seen in memory["seen_reddit_posts"].items() if seen >= cutoff
    }
    return memory


def save_memory(memory: dict, path: Path = MEMORY_FILE) -> None:
    path.write_text(json.dumps(memory, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- data sources


def fetch_weather(lat: float, lon: float) -> dict | None:
    """7-day forecast from Open-Meteo (free, no key)."""
    print("🌤️ Fetching weather...")
    try:
        response = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat,
                "longitude": lon,
                "daily": "weathercode,temperature_2m_max,temperature_2m_min,precipitation_sum",
                "timezone": "auto",
            },
            timeout=10,
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as e:
        print(f"⚠️ Weather failed: {e}")
        return None


def reddit_user_agent() -> str:
    username = os.getenv("REDDIT_USERNAME")
    return f"python:ai-life-planner:v2.1 (by /u/{username})" if username else USER_AGENT


def get_reddit_token(client_id: str, client_secret: str) -> str | None:
    """App-only OAuth token (client credentials): no Reddit login needed.

    Reddit no longer serves anonymous requests (JSON gets 403, RSS gets 429
    with a zero quota), so the API needs a token from a free "script" app.
    """
    try:
        response = requests.post(
            REDDIT_TOKEN_URL,
            auth=(client_id, client_secret),
            data={"grant_type": "client_credentials"},
            headers={"User-Agent": reddit_user_agent()},
            timeout=10,
        )
        response.raise_for_status()
        return response.json()["access_token"]
    except (requests.RequestException, ValueError, KeyError) as e:
        print(f"⚠️ Reddit login failed, skipping community posts: {e}")
        return None


def fetch_reddit(subreddits: list[str], memory: dict, token: str, today: date | None = None) -> list[dict]:
    """Top posts of the week that we have not sent before."""
    print("📱 Fetching community posts...")
    stamp = (today or date.today()).isoformat()
    seen = memory["seen_reddit_posts"]
    headers = {"Authorization": f"bearer {token}", "User-Agent": reddit_user_agent()}
    new_posts = []
    for sub in subreddits:
        try:
            response = requests.get(
                f"{REDDIT_API}/r/{sub}/top",
                params={"t": "week", "limit": 15, "raw_json": 1},
                headers=headers,
                timeout=10,
            )
            response.raise_for_status()
            children = response.json().get("data", {}).get("children", [])
        except (requests.RequestException, ValueError) as e:
            print(f"⚠️ r/{sub} failed: {e}")
            continue
        for child in children:
            post = child["data"]
            if post["id"] in seen:
                continue
            seen[post["id"]] = stamp
            new_posts.append(
                {
                    "subreddit": sub,
                    "title": post["title"],
                    "text": post.get("selftext", "")[:500],
                    "score": post["score"],
                    "url": f"https://reddit.com{post['permalink']}",
                }
            )
    return new_posts


def fetch_community_posts(subreddits: list[str], memory: dict) -> list[dict]:
    """Reddit posts when REDDIT_CLIENT_ID/SECRET are set, otherwise none."""
    if not subreddits:
        return []
    client_id, client_secret = os.getenv("REDDIT_CLIENT_ID"), os.getenv("REDDIT_CLIENT_SECRET")
    if not client_id or not client_secret:
        print("ℹ️ No REDDIT_CLIENT_ID/REDDIT_CLIENT_SECRET: skipping community posts.")
        return []
    token = get_reddit_token(client_id, client_secret)
    return fetch_reddit(subreddits, memory, token) if token else []


# ---------------------------------------------------------------- AI


def build_prompt(config: dict, weather: dict | None, posts: list[dict], now: datetime | None = None) -> str:
    now = now or datetime.now()
    user = config.get("user", {})
    interests = config.get("interests", {})
    prefs = config.get("preferences", {})
    hobbies = interests.get("outdoors", []) + interests.get("social", [])
    return f"""Today is {now:%A, %B %d, %Y}.

You are a proactive personal life planner for {user.get("name", "the user")}.
Look at their schedule, constraints, the weather and local news, and give them an actionable plan.

=== USER PROFILE ===
Location: {user.get("location", "Unknown")}
Free days: {", ".join(config.get("schedule", {}).get("free_days", []))}
Hobbies: {", ".join(hobbies)}
Quests: {"; ".join(config.get("quests", []))}
Logistics: {json.dumps(config.get("logistics", {}))}

=== WEATHER (daily) ===
{json.dumps(weather["daily"]) if weather else "Unavailable."}

=== NEW COMMUNITY POSTS ===
{json.dumps(posts) if posts else "None."}

=== RULES ===
1. One entry in "days" per free day. Sunny: outdoor hobby. Rain: indoor. Respect transport and budget.
2. For each quest, give specific steps for this weekend: real websites, companies, tactics. Never repeat the goal back.
3. "news": 2-3 posts relevant to their quests or hobbies, with the post URL exactly as given.
   Empty list if there are no posts.
4. Length: {prefs.get("message_length", "Keep it short.")}
5. Tone: {prefs.get("tone", "Friendly and concise.")}
6. Language: {prefs.get("language", "English")}
7. This is a one-way notification. No questions, no "let me know".
8. Plain text in every field. No HTML or Markdown.
"""


def generate_plan(prompt: str, model: str, api_key: str, sleep=time.sleep) -> Plan | None:
    """Ask Gemini for a ``Plan``. Retries on errors (e.g. 503 under load)."""
    from google import genai
    from google.genai import types

    print(f"🧠 Asking {model}...")
    client = genai.Client(api_key=api_key)
    config = types.GenerateContentConfig(
        temperature=0.7,
        response_mime_type="application/json",
        response_schema=Plan,
    )
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = client.models.generate_content(model=model, contents=prompt, config=config)
            if isinstance(response.parsed, Plan):
                return response.parsed
            return Plan.model_validate_json(response.text)
        except Exception as e:  # SDK raises several error types; all are retryable here
            print(f"⚠️ Attempt {attempt}/{MAX_RETRIES} failed: {e}")
            if attempt < MAX_RETRIES:
                sleep(RETRY_DELAY)
    print("❌ Gemini unavailable after all retries.")
    return None


# ---------------------------------------------------------------- rendering & delivery


def _safe_url(url: str) -> str | None:
    return url if url.startswith(("https://", "http://")) else None


def render_plan(plan: Plan) -> str:
    """Telegram HTML: only <b>, <i> and <a>, every value escaped."""
    e = html.escape
    parts = [f"<b>{e(plan.headline)}</b>"]
    if plan.days:
        lines = ["<b>🗓️ Weekend</b>"]
        for d in plan.days:
            lines.append(f"- <b>{e(d.day)}</b> <i>({e(d.weather)})</i>: {e(d.suggestion)}")
        parts.append("\n".join(lines))
    for q in plan.quests:
        lines = [f"<b>🎯 {e(q.quest)}</b>"] + [f"- {e(step)}" for step in q.steps]
        parts.append("\n".join(lines))
    if plan.news:
        lines = ["<b>📰 News</b>"]
        for n in plan.news:
            url = _safe_url(n.url)
            title = f'<a href="{e(url)}">{e(n.title)}</a>' if url else e(n.title)
            lines.append(f"- {title}: {e(n.why)}")
        parts.append("\n".join(lines))
    parts.append(f"<i>{e(plan.sign_off)}</i>")
    return "\n\n".join(parts)


def split_message(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Split into chunks under ``limit``, breaking between lines where possible."""
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:  # a single huge line: hard cut
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    chunks.append(current)
    return [c.strip("\n") for c in chunks if c.strip()]


def send_telegram(message: str, token: str, chat_id: str) -> bool:
    """Send the message, split to fit Telegram's limit."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for chunk in split_message(message):
        payload = {"chat_id": chat_id, "text": chunk, "parse_mode": "HTML", "disable_web_page_preview": True}
        response = requests.post(url, json=payload, timeout=15)
        if response.status_code == 400 and "parse entities" in response.text:
            payload.pop("parse_mode")  # cut mid-tag: send that chunk as plain text
            response = requests.post(url, json=payload, timeout=15)
        if response.status_code != 200:
            print(f"❌ Telegram failed: {response.text}")
            return False
    print("📨 Plan sent to Telegram.")
    return True


# ---------------------------------------------------------------- main


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build a weekend plan and send it to Telegram.")
    parser.add_argument("--config", type=Path, help="Path to a config file (default: config.json).")
    parser.add_argument("--dry-run", action="store_true", help="Print the plan; do not send it or save memory.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    print("🚀 Starting AI Life Planner...")

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        print("❌ GEMINI_API_KEY is missing.")
        return 1

    config = load_config(args.config)
    memory = prune_memory(load_memory())
    coords = config["user"]["coordinates"]
    weather = fetch_weather(coords["lat"], coords["lon"])
    posts = fetch_community_posts(config.get("data_sources", {}).get("subreddits", []), memory)

    model = os.getenv("GEMINI_MODEL") or config.get("preferences", {}).get("model") or DEFAULT_MODEL
    plan = generate_plan(build_prompt(config, weather, posts), model, api_key)
    if not plan:
        return 1
    message = render_plan(plan)

    token, chat_id = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if args.dry_run or not token or not chat_id:
        if not args.dry_run:
            print("⚠️ Telegram credentials missing, printing instead (memory not saved).")
        print("\n" + message)
        return 0

    if not send_telegram(message, token, chat_id):
        print("⚠️ Memory not saved because delivery failed.")
        return 1
    save_memory(memory)  # only after a successful send, so nothing is lost
    print("✅ Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
