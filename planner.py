"""AI Life Planner.

Wakes up on a schedule, reads your life profile (config.json), pulls the local
weather and fresh items from the news and event feeds you choose (RSS or Atom),
asks Gemini for a weekend plan and sends it to Telegram.

Gemini returns structured JSON (see ``Plan``) and this script renders the
Telegram HTML itself, so every value is escaped and the message can never
contain a tag Telegram rejects.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlencode

import requests
from dotenv import load_dotenv
from pydantic import BaseModel, Field

load_dotenv()

DEFAULT_MODEL = "gemini-3.6-flash"
MEMORY_FILE = Path("memory.json")
MEMORY_DAYS = 60  # forget seen feed items after this many days
TELEGRAM_LIMIT = 4096  # Telegram's hard cap on one message
MAX_RETRIES = 5
RETRY_DELAY = 60  # seconds between Gemini retries
USER_AGENT = "ai-life-planner/2.2 (+https://github.com/jorgeafonsoblandez/ai-life-planner)"
ITEMS_PER_FEED = 10  # newest items read from each feed
MAX_ITEM_AGE_DAYS = 14  # ignore older items when the feed gives a date
MAX_ITEMS = 40  # cap on items sent to Gemini, to keep the prompt small
ATOM = "{http://www.w3.org/2005/Atom}"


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
    news: list[NewsItem] = Field(description="Empty when there are no new feed items.")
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
    """Load seen items as {item_id: iso_date}, migrating older formats."""
    today = today or date.today()
    if not path.exists():
        return {"seen_items": {}}
    memory = json.loads(path.read_text(encoding="utf-8"))
    seen = memory.pop("seen_reddit_posts", None)  # v1/v2 only read Reddit
    if isinstance(seen, list):  # v1 stored a bare list of ids
        seen = {item_id: today.isoformat() for item_id in seen}
    memory["seen_items"] = {**(seen or {}), **memory.get("seen_items", {})}
    return memory


def prune_memory(memory: dict, today: date | None = None, days: int = MEMORY_DAYS) -> dict:
    """Drop items seen more than ``days`` ago so memory.json stays small."""
    cutoff = ((today or date.today()) - timedelta(days=days)).isoformat()
    memory["seen_items"] = {item_id: seen for item_id, seen in memory["seen_items"].items() if seen >= cutoff}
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


def _text(element: ET.Element | None) -> str:
    """Plain text of an element: tags stripped, entities decoded, spaces collapsed."""
    raw = "".join(element.itertext()) if element is not None else ""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw))).strip()


def _parse_date(value: str) -> datetime | None:
    """RSS (RFC 822) or Atom (ISO 8601) date, as an aware datetime."""
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def parse_feed(content: bytes, source: str) -> list[dict]:
    """Items of an RSS 2.0 or Atom feed as dicts (id, source, title, summary, url, published)."""
    root = ET.fromstring(content)
    items = []
    for node in root.iter("item"):  # RSS 2.0
        link = _text(node.find("link"))
        items.append(
            {
                "id": _text(node.find("guid")) or link,
                "title": _text(node.find("title")),
                "summary": _text(node.find("description")),
                "url": link,
                "published": _parse_date(_text(node.find("pubDate"))),
            }
        )
    for node in root.iter(f"{ATOM}entry"):  # Atom
        links = node.findall(f"{ATOM}link")
        link = next((a.get("href") for a in links if a.get("rel", "alternate") == "alternate"), None)
        link = link or (links[0].get("href") if links else "")
        items.append(
            {
                "id": _text(node.find(f"{ATOM}id")) or link,
                "title": _text(node.find(f"{ATOM}title")),
                "summary": _text(node.find(f"{ATOM}summary")) or _text(node.find(f"{ATOM}content")),
                "url": link,
                "published": _parse_date(_text(node.find(f"{ATOM}published")) or _text(node.find(f"{ATOM}updated"))),
            }
        )
    return [{**item, "source": source} for item in items if item["title"] and item["id"]]


def news_search_url(query: str, language: str = "en-NZ", country: str = "NZ") -> str:
    """Google News RSS for a search query: any topic becomes a feed."""
    lang = language.split("-")[0]
    params = {"q": query, "hl": language, "gl": country, "ceid": f"{country}:{lang}"}
    return "https://news.google.com/rss/search?" + urlencode(params)


def feed_sources(config: dict) -> list[tuple[str, str]]:
    """(name, url) for every feed and news search in the config's data_sources."""
    sources = config.get("data_sources", {})
    feeds = [(f.get("name") or f["url"], f["url"]) for f in sources.get("feeds", []) if f.get("url")]
    searches = sources.get("news_searches", [])
    if not feeds and not searches:  # older configs: fall back to local events news
        city = config.get("user", {}).get("location", "").split(",")[0].strip()
        searches = [f"{city} events this weekend"] if city else []
    language, country = sources.get("news_language", "en-NZ"), sources.get("news_country", "NZ")
    return feeds + [(f"News: {q}", news_search_url(q, language, country)) for q in searches]


def fetch_feeds(sources: list[tuple[str, str]], memory: dict, now: datetime | None = None) -> list[dict]:
    """New, recent items from every feed. A broken feed is skipped, never fatal."""
    print("📰 Fetching news and event feeds...")
    now = now or datetime.now(UTC)
    oldest = now - timedelta(days=MAX_ITEM_AGE_DAYS)
    seen = memory["seen_items"]
    new_items = []
    for name, url in sources:
        try:
            response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=15)
            response.raise_for_status()
            items = parse_feed(response.content, name)
        except (requests.RequestException, ET.ParseError) as e:
            print(f"⚠️ Feed '{name}' failed: {e}")
            continue
        fresh = [i for i in items if i["id"] not in seen and (not i["published"] or i["published"] >= oldest)]
        for item in fresh[:ITEMS_PER_FEED]:
            seen[item["id"]] = now.date().isoformat()
            new_items.append(
                {
                    "source": item["source"],
                    "title": item["title"],
                    "summary": item["summary"][:400],
                    "url": item["url"],
                    "published": item["published"].date().isoformat() if item["published"] else None,
                }
            )
    return new_items[:MAX_ITEMS]


# ---------------------------------------------------------------- AI


def build_prompt(config: dict, weather: dict | None, items: list[dict], now: datetime | None = None) -> str:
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

=== NEW NEWS & EVENTS (from feeds) ===
{json.dumps(items) if items else "None."}

=== RULES ===
1. One entry in "days" per free day. Sunny: outdoor hobby. Rain: indoor. Respect transport and budget.
2. For each quest, give specific steps for this weekend: real websites, companies, tactics. Never repeat the goal back.
3. "news": 2-3 items relevant to their quests, hobbies or free days (events first), with the URL
   exactly as given. Empty list if there are no items or none is relevant.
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
    items = fetch_feeds(feed_sources(config), memory)

    model = os.getenv("GEMINI_MODEL") or config.get("preferences", {}).get("model") or DEFAULT_MODEL
    plan = generate_plan(build_prompt(config, weather, items), model, api_key)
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
