"""AI Life Planner.

Runs every day. For each life profile (config.json) it works out the next block of free days, and when that
block is close (``schedule.send_days_before``) and has not been planned yet, it pulls the forecast for those
exact dates and fresh items from the news and event feeds you choose, asks Gemini for a plan and sends it to
that profile's Telegram chat.

Gemini returns structured JSON (see ``Plan``) and this script renders the Telegram HTML itself, so every
value is escaped and the message can never contain a tag Telegram rejects. If every Gemini model is down on
the last day before the free days, a basic plan built from the forecast and the feeds is sent instead.
"""

from __future__ import annotations

import argparse
import contextlib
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
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from dotenv import load_dotenv
from pydantic import BaseModel, Field, ValidationError

load_dotenv()

# Tried in order; each model gets ATTEMPTS_PER_MODEL tries. Different models rarely run out of capacity together.
DEFAULT_MODELS = ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash", "gemini-2.5-flash"]
ATTEMPTS_PER_MODEL = 2
BACKOFF = (20, 60)  # seconds to wait after the 1st and 2nd failure of a model
GEMINI_TIMEOUT_MS = 300_000  # per request; under load a good answer has taken almost 4 minutes
MEMORY_FILE = Path("memory.json")
MEMORY_DAYS = 60  # forget seen feed items after this many days
HISTORY_CYCLES = 4  # remember this many past plans so suggestions do not repeat
SEND_DAYS_BEFORE = 2  # default: plan arrives two days before the first free day
TELEGRAM_LIMIT = 4096  # Telegram's hard cap on one message
USER_AGENT = "ai-life-planner/3.0 (+https://github.com/jorgeafonsoblandez/ai-life-planner)"
ITEMS_PER_FEED = 10  # newest items read from each feed
MAX_ITEM_AGE_DAYS = 14  # ignore older items when the feed gives a date
MAX_ITEMS = 40  # cap on items sent to Gemini, to keep the prompt small
ATOM = "{http://www.w3.org/2005/Atom}"
DAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

# WMO weather interpretation codes, as used by Open-Meteo.
WMO = {
    0: "clear sky",
    1: "mainly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "fog",
    48: "freezing fog",
    51: "light drizzle",
    53: "drizzle",
    55: "heavy drizzle",
    56: "freezing drizzle",
    57: "freezing drizzle",
    61: "light rain",
    63: "rain",
    65: "heavy rain",
    66: "freezing rain",
    67: "freezing rain",
    71: "light snow",
    73: "snow",
    75: "heavy snow",
    77: "snow grains",
    80: "light showers",
    81: "showers",
    82: "violent showers",
    85: "snow showers",
    86: "heavy snow showers",
    95: "thunderstorm",
    96: "thunderstorm with hail",
    99: "thunderstorm with heavy hail",
}
WET_CODES = {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 71, 73, 75, 77, 80, 81, 82, 85, 86, 95, 96, 99}


# ---------------------------------------------------------------- plan schema


class DayPlan(BaseModel):
    day: str = Field(description="Day name and date, e.g. 'Saturday 19 Dec'.")
    weather: str = Field(description="Short weather summary for that day, from the forecast given.")
    suggestion: str = Field(description="One concrete activity that fits that day's weather, logistics and budget.")
    # No defaults: Gemini's response schema rejects them. basic_plan and the model fill both, "" when unknown.
    cost: str = Field(description="Rough cost, e.g. 'Free' or '~$15'.")
    url: str = Field(description="Link when the suggestion is one of the feed items, copied exactly; else empty.")


class QuestAdvice(BaseModel):
    quest: str = Field(description="The user's quest, shortened.")
    steps: list[str] = Field(description="Specific actions for these free days: real sites, companies, tactics.")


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


def load_profiles(paths: list[Path] | None = None) -> list[dict]:
    """Every profile from the given files (default config.json, else config.example.json).

    A file holds one profile object or a list of them, so one CONFIG_JSON secret can carry a whole household.
    """
    candidates = paths or [Path("config.json"), Path("config.example.json")]
    profiles: list[dict] = []
    for candidate in candidates:
        if not candidate.exists():
            if paths:
                sys.exit(f"❌ Config not found: {candidate}")
            continue
        if candidate.name == "config.example.json" and not paths:
            print("⚠️ config.json not found, using config.example.json")
        data = json.loads(candidate.read_text(encoding="utf-8"))
        profiles += data if isinstance(data, list) else [data]
        if not paths:
            break
    if not profiles:
        sys.exit(f"❌ Config not found: {', '.join(str(c) for c in candidates)}")
    return profiles


def profile_key(profile: dict) -> str:
    """Stable id for a profile's memory: its "id", else the user's name."""
    raw = profile.get("id") or profile.get("user", {}).get("name") or "default"
    return re.sub(r"[^a-z0-9]+", "-", str(raw).lower()).strip("-") or "default"


def empty_state() -> dict:
    return {"seen_items": {}, "last_cycle": None, "history": []}


def load_memory(path: Path = MEMORY_FILE, today: date | None = None) -> dict:
    """Load memory as {"profiles": {key: state}}, migrating older single-profile formats."""
    today = today or date.today()
    if not path.exists():
        return {"profiles": {}}
    memory = json.loads(path.read_text(encoding="utf-8"))
    if "profiles" in memory:
        return memory
    seen = memory.pop("seen_reddit_posts", None)  # v1/v2 only read Reddit
    if isinstance(seen, list):  # v1 stored a bare list of ids
        seen = {item_id: today.isoformat() for item_id in seen}
    legacy = {**(seen or {}), **memory.get("seen_items", {})}
    return {"profiles": {}, "legacy_seen_items": legacy} if legacy else {"profiles": {}}


def profile_state(memory: dict, key: str) -> dict:
    """The profile's memory. The first profile to ask inherits what a v2 single-profile memory had seen."""
    if key not in memory["profiles"]:
        state = empty_state()
        state["seen_items"] = memory.pop("legacy_seen_items", {})
        memory["profiles"][key] = state
    state = memory["profiles"][key]
    for field, value in empty_state().items():
        state.setdefault(field, value)
    return state


def prune_state(state: dict, today: date | None = None, days: int = MEMORY_DAYS) -> dict:
    """Drop items seen more than ``days`` ago and old plans, so memory.json stays small."""
    cutoff = ((today or date.today()) - timedelta(days=days)).isoformat()
    state["seen_items"] = {item_id: seen for item_id, seen in state["seen_items"].items() if seen >= cutoff}
    state["history"] = state["history"][-HISTORY_CYCLES:]
    return state


def save_memory(memory: dict, path: Path = MEMORY_FILE) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(memory, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- dates


def free_weekdays(profile: dict) -> set[int]:
    names = profile.get("schedule", {}).get("free_days") or ["Saturday", "Sunday"]
    days = {DAY_NAMES.index(n.strip().lower()) for n in names if n.strip().lower() in DAY_NAMES}
    return days or {5, 6}


def next_block(profile: dict, today: date) -> list[date]:
    """The next run of consecutive free days that has not ended, from its first day.

    On a Sunday with Saturday and Sunday free, that is yesterday and today: the block already under way.
    """
    free = free_weekdays(profile)
    if len(free) == 7:  # every day free: plan the next seven days, week by week from Monday
        start = today - timedelta(days=today.weekday())
        return [start + timedelta(days=i) for i in range(7)]
    first = next(today + timedelta(days=i) for i in range(7) if (today + timedelta(days=i)).weekday() in free)
    start = first
    while (start - timedelta(days=1)).weekday() in free:
        start -= timedelta(days=1)
    block, day = [], start
    while day.weekday() in free:
        block.append(day)
        day += timedelta(days=1)
    return block


def is_due(profile: dict, state: dict, today: date) -> tuple[bool, list[date]]:
    """(due, days to plan). Due from ``send_days_before`` days ahead until the block ends, once per block."""
    block = next_block(profile, today)
    lead = int(profile.get("schedule", {}).get("send_days_before", SEND_DAYS_BEFORE))
    remaining = [d for d in block if d >= today]
    due = (block[0] - today).days <= lead and state.get("last_cycle") != block[0].isoformat()
    return due, remaining


def last_chance(days: list[date], today: date) -> bool:
    """True when no later daily run would still arrive before the free days start."""
    return (days[0] - today).days <= 1


def local_today(weather: dict | None, profile: dict) -> date:
    tz_name = profile.get("user", {}).get("timezone") or (weather or {}).get("timezone")
    if tz_name:
        try:
            return datetime.now(ZoneInfo(tz_name)).date()
        except (ZoneInfoNotFoundError, ValueError):
            pass
    if weather and "utc_offset_seconds" in weather:
        return (datetime.now(UTC) + timedelta(seconds=weather["utc_offset_seconds"])).date()
    return date.today()


# ---------------------------------------------------------------- data sources


def fetch_weather(lat: float, lon: float) -> dict | None:
    """8-day daily forecast from Open-Meteo (free, no key), in the location's time zone."""
    print("🌤️ Fetching weather...")
    try:
        response = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat,
                "longitude": lon,
                "daily": ",".join(
                    [
                        "weather_code",
                        "temperature_2m_max",
                        "temperature_2m_min",
                        "precipitation_sum",
                        "precipitation_probability_max",
                        "wind_speed_10m_max",
                        "uv_index_max",
                        "sunrise",
                        "sunset",
                    ]
                ),
                "timezone": "auto",
                "forecast_days": 8,
            },
            timeout=10,
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as e:
        print(f"⚠️ Weather failed: {e}")
        return None


def forecast_for(weather: dict | None, days: list[date]) -> dict[str, dict]:
    """Readable forecast per ISO date, only for the given days."""
    daily = (weather or {}).get("daily") or {}
    times = daily.get("time") or []
    wanted = {d.isoformat() for d in days}
    out = {}
    for i, day in enumerate(times):
        if day not in wanted:
            continue

        def value(field, i=i):
            series = daily.get(field) or []
            return series[i] if i < len(series) else None

        code = value("weather_code")
        out[day] = {
            "conditions": WMO.get(code, "unknown") if code is not None else "unknown",
            "wet": code in WET_CODES,
            "max_c": value("temperature_2m_max"),
            "min_c": value("temperature_2m_min"),
            "rain_mm": value("precipitation_sum"),
            "rain_chance_pct": value("precipitation_probability_max"),
            "wind_kmh": value("wind_speed_10m_max"),
            "uv_max": value("uv_index_max"),
            "sunrise": (value("sunrise") or "")[-5:],
            "sunset": (value("sunset") or "")[-5:],
        }
    return out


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


def _clean_url(url: str) -> str:
    """Drop utm_* tracking parameters."""
    if "utm_" not in url:
        return url
    base, _, query = url.partition("?")
    kept = [p for p in query.split("&") if p and not p.startswith("utm_")]
    return base + ("?" + "&".join(kept) if kept else "")


_last_request: dict[str, float] = {}


def get_feed(url: str, sleep=time.sleep, gap: float = 2.0, clock=time.monotonic):
    """GET a feed politely: ``gap`` seconds between requests to one host, one retry after a 429.

    Google News answers 429 when GitHub's shared runners send several searches in a row.
    """
    host = url.split("/")[2] if "//" in url else url
    for attempt in range(2):
        wait = _last_request.get(host, -gap) + gap - clock()
        if wait > 0:
            sleep(wait)
        _last_request[host] = clock()
        response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=15)
        if response.status_code != 429 or attempt:
            return response
        retry_after = response.headers.get("Retry-After", "")
        sleep(min(int(retry_after), 60) if retry_after.isdigit() else 15)
    return response


def fetch_feeds(
    sources: list[tuple[str, str]],
    seen: dict,
    now: datetime | None = None,
    cache: dict | None = None,
    sleep=time.sleep,
) -> list[dict]:
    """New, recent items from every feed, marked in ``seen``. A broken feed is skipped, never fatal.

    ``cache`` maps url to parsed items, so profiles sharing a feed download it once per run.
    """
    print("📰 Fetching news and event feeds...")
    now = now or datetime.now(UTC)
    cache = {} if cache is None else cache
    oldest = now - timedelta(days=MAX_ITEM_AGE_DAYS)
    new_items = []
    for name, url in sources:
        if url not in cache:
            try:
                response = get_feed(url, sleep)
                response.raise_for_status()
                cache[url] = parse_feed(response.content, name)
            except (requests.RequestException, ET.ParseError) as e:
                print(f"⚠️ Feed '{name}' failed: {e}")
                cache[url] = []
        fresh = [i for i in cache[url] if i["id"] not in seen and (not i["published"] or i["published"] >= oldest)]
        for item in fresh[:ITEMS_PER_FEED]:
            seen[item["id"]] = now.date().isoformat()
            new_items.append(
                {
                    "source": name,
                    "title": item["title"],
                    "summary": item["summary"][:400],
                    "url": _clean_url(item["url"]),
                    "published": item["published"].date().isoformat() if item["published"] else None,
                }
            )
    return new_items[:MAX_ITEMS]


# ---------------------------------------------------------------- AI


def build_prompt(
    config: dict,
    forecast: dict[str, dict],
    items: list[dict],
    days: list[date] | None = None,
    history: list[dict] | None = None,
    today: date | None = None,
) -> str:
    today = today or date.today()
    days = days or []
    user = config.get("user", {})
    interests = config.get("interests", {})
    prefs = config.get("preferences", {})
    hobbies = [h for group in interests.values() if isinstance(group, list) for h in group]
    day_lines = [f"{d:%A %d %b %Y} ({d.isoformat()})" for d in days]
    past = [s for h in (history or []) for s in h.get("suggestions", [])]
    return f"""Today is {today:%A, %d %B %Y}.

You are a proactive personal life planner for {user.get("name", "the user")}.
Look at their free days, constraints, the forecast and local news, and give them an actionable plan.

=== USER PROFILE ===
Location: {user.get("location", "Unknown")}
Free days to plan: {"; ".join(day_lines) or "the coming weekend"}
Hobbies: {", ".join(hobbies)}
Quests: {"; ".join(config.get("quests", []))}
Logistics: {json.dumps(config.get("logistics", {}), ensure_ascii=False)}
Notes: {config.get("notes") or "None."}

=== FORECAST FOR THOSE DAYS (local time) ===
{json.dumps(forecast, ensure_ascii=False) if forecast else "Unavailable."}

=== NEW NEWS & EVENTS (from feeds) ===
{json.dumps(items, ensure_ascii=False) if items else "None."}

=== SUGGESTED IN RECENT WEEKS (do not repeat) ===
{"; ".join(past) if past else "Nothing yet."}

=== RULES ===
1. One entry in "days" per free day listed above, in order, named like "Saturday 19 Dec".
   Dry: an outdoor hobby. Wet ("wet": true or high rain chance): indoor. Strong UV or wind: say so briefly.
   Respect transport and budget, and give a rough cost.
2. When a feed item is an event on one of those days, prefer it for that day and copy its URL into "url".
3. For each quest, give specific steps for these days: real websites, companies, tactics. Never repeat the goal back.
4. "news": 2-3 items relevant to their quests, hobbies or free days (events first), with the URL
   exactly as given. Do not list an item already used in "days". Empty list if none is relevant.
5. Do not repeat anything from the recent-weeks list. Suggest something new.
6. Length: {prefs.get("message_length", "Keep it short.")}
7. Tone: {prefs.get("tone", "Friendly and concise.")}
8. Language: {prefs.get("language", "English")}
9. This is a one-way notification. No questions, no "let me know".
10. Plain text in every field. No HTML or Markdown.
"""


def model_chain(config: dict) -> list[str]:
    """GEMINI_MODEL or preferences.model first, then the defaults, without duplicates."""
    prefs = config.get("preferences", {})
    first = [m for m in (os.getenv("GEMINI_MODEL"), prefs.get("model")) if m]
    extra = prefs.get("fallback_models") or DEFAULT_MODELS
    chain = []
    for m in first + list(extra):
        if m not in chain:
            chain.append(m)
    return chain


def ask_structured(
    prompt: str,
    schema: type[BaseModel],
    models: list[str],
    api_key: str,
    sleep=time.sleep,
    client=None,
    temperature: float = 0.7,
) -> BaseModel | None:
    """Ask Gemini for JSON matching ``schema``, moving down ``models`` when one keeps failing (e.g. 503)."""
    from google.genai import types

    if client is None:
        from google import genai

        # Without a timeout one stuck request can hold the whole run; a timeout counts as a failed attempt.
        client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS))
    config = types.GenerateContentConfig(
        temperature=temperature,
        response_mime_type="application/json",
        response_schema=schema,
    )
    for model in models:
        print(f"🧠 Asking {model}...")
        for attempt in range(1, ATTEMPTS_PER_MODEL + 1):
            try:
                response = client.models.generate_content(model=model, contents=prompt, config=config)
                if isinstance(response.parsed, schema):
                    return response.parsed
                return schema.model_validate_json(response.text)
            except Exception as e:  # SDK raises several error types; most are worth another try
                message = str(e).splitlines()[0][:200]
                print(f"⚠️ {model} attempt {attempt}/{ATTEMPTS_PER_MODEL} failed: {message}")
                # A malformed answer (ValidationError, a ValueError) is worth a retry; a request the SDK
                # refuses to build, or Gemini calls invalid, fails the same way on every model.
                invalid_request = isinstance(e, (ValueError, TypeError)) and not isinstance(e, ValidationError)
                if invalid_request or "INVALID_ARGUMENT" in message:
                    print("❌ The request itself is invalid, so no model can answer it.")
                    return None
                if re.search(r"\b(404|NOT_FOUND)\b", message):
                    break  # model retired or misspelt: go straight to the next one
                if attempt < ATTEMPTS_PER_MODEL:
                    sleep(BACKOFF[min(attempt - 1, len(BACKOFF) - 1)])
    print("❌ Every Gemini model failed.")
    return None


def generate_plan(prompt: str, models: list[str], api_key: str, sleep=time.sleep, client=None) -> Plan | None:
    """Ask Gemini for a ``Plan``."""
    return ask_structured(prompt, Plan, models, api_key, sleep, client)


def basic_plan(config: dict, days: list[date], forecast: dict[str, dict], items: list[dict]) -> Plan:
    """A plan without AI, from the forecast and the feeds: better than no message when Gemini is down."""
    interests = config.get("interests", {})
    outdoor = interests.get("outdoors") or ["a walk"]
    indoor = interests.get("social") or interests.get("indoors") or ["something indoors"]
    plans = []
    for i, d in enumerate(days):
        f = forecast.get(d.isoformat())
        if f:
            has_temps = f["min_c"] is not None and f["max_c"] is not None
            temps = f"{f['min_c']:.0f}-{f['max_c']:.0f}°C" if has_temps else ""
            weather = ", ".join(x for x in (f["conditions"], temps) if x)
            pick = (indoor if f["wet"] else outdoor)[i % len(indoor if f["wet"] else outdoor)]
        else:
            weather, pick = "forecast unavailable", outdoor[i % len(outdoor)]
        plans.append(DayPlan(day=f"{d:%A %d %b}", weather=weather, suggestion=pick, cost="", url=""))
    news = [NewsItem(title=it["title"], why=it["source"], url=it["url"]) for it in items[:3]]
    return Plan(
        headline="Gemini was unavailable, so here is the basic outlook.",
        days=plans,
        quests=[],
        news=news,
        sign_off="Full plan next time.",
    )


# ---------------------------------------------------------------- rendering & delivery


def _safe_url(url: str) -> str | None:
    return url if url.startswith(("https://", "http://")) else None


def render_plan(plan: Plan) -> str:
    """Telegram HTML: only <b>, <i> and <a>, every value escaped."""
    e = html.escape
    parts = [f"<b>{e(plan.headline)}</b>"]
    if plan.days:
        lines = ["<b>🗓️ Free days</b>"]
        for d in plan.days:
            url = _safe_url(d.url)
            suggestion = f'<a href="{e(url)}">{e(d.suggestion)}</a>' if url else e(d.suggestion)
            cost = f" ({e(d.cost)})" if d.cost else ""
            lines.append(f"- <b>{e(d.day)}</b> <i>({e(d.weather)})</i>: {suggestion}{cost}")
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


def _post(url: str, payload: dict, sleep=time.sleep, tries: int = 3):
    """POST to Telegram, waiting out 429 (retry_after) and retrying 5xx and network errors."""
    response = None
    for attempt in range(tries):
        try:
            response = requests.post(url, json=payload, timeout=15)
        except requests.RequestException as e:
            print(f"⚠️ Telegram network error: {e}")
            response = None
        if response is not None and response.status_code < 500 and response.status_code != 429:
            return response
        if attempt < tries - 1:
            wait = 5 * (attempt + 1)
            if response is not None and response.status_code == 429:
                with contextlib.suppress(ValueError, AttributeError):
                    wait = int(response.json().get("parameters", {}).get("retry_after", wait))
            sleep(min(wait, 60))
    return response


def send_telegram(message: str, token: str, chat_id: str, sleep=time.sleep) -> bool:
    """Send the message, split to fit Telegram's limit."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for chunk in split_message(message):
        payload = {"chat_id": chat_id, "text": chunk, "parse_mode": "HTML", "disable_web_page_preview": True}
        response = _post(url, payload, sleep)
        if response is not None and response.status_code == 400 and "parse entities" in response.text:
            payload.pop("parse_mode")  # cut mid-tag: send that chunk as plain text
            response = _post(url, payload, sleep)
        if response is None or response.status_code != 200:
            print(f"❌ Telegram failed: {response.text if response is not None else 'no response'}")
            return False
    print("📨 Plan sent to Telegram.")
    return True


def write_summary(title: str, message: str) -> None:
    """Show the plan on the GitHub Actions run page, when running there."""
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if not path:
        return
    body = "<br>\n".join(message.split("\n"))
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"## {html.escape(title)}\n\n{body}\n\n")


# ---------------------------------------------------------------- main


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Plan each profile's next free days and send it to Telegram.")
    parser.add_argument(
        "--config",
        type=Path,
        action="append",
        help="Profile file (one object or a list). Repeat for several. Default: config.json.",
    )
    parser.add_argument("--profile", help="Only this profile (its id or user name).")
    parser.add_argument("--dry-run", action="store_true", help="Print the plans; do not send or save memory.")
    parser.add_argument("--force", action="store_true", help="Plan now even if not due or already sent.")
    return parser.parse_args(argv)


def run_profile(profile: dict, memory: dict, args, api_key: str, feed_cache: dict) -> bool:
    """Plan, send and record one profile. Returns False only on a failure worth a red run."""
    key = profile_key(profile)
    name = profile.get("user", {}).get("name") or key
    coords = profile.get("user", {}).get("coordinates") or {}
    weather = fetch_weather(coords["lat"], coords["lon"]) if "lat" in coords and "lon" in coords else None
    today = local_today(weather, profile)
    state = prune_state(profile_state(memory, key), today)
    due, days = is_due(profile, state, today)
    if not due and not (args.force or args.dry_run):
        print(f"⏭️ {name}: next free days start {days[0]:%a %d %b}; nothing to send today.")
        return True

    print(f"🗓️ {name}: planning {', '.join(f'{d:%a %d %b}' for d in days)}")
    seen = dict(state["seen_items"]) if args.dry_run else state["seen_items"]
    items = fetch_feeds(feed_sources(profile), seen, cache=feed_cache)
    forecast = forecast_for(weather, days)
    prompt = build_prompt(profile, forecast, items, days, state["history"], today)
    plan = generate_plan(prompt, model_chain(profile), api_key)
    if plan is None:
        if not (last_chance(days, today) or args.force or args.dry_run):
            print(f"⚠️ {name}: Gemini is down; tomorrow's run will try again.")
            return False
        plan = basic_plan(profile, days, forecast, items)
    message = render_plan(plan)
    write_summary(f"{name}: {days[0]:%a %d %b}", message)

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = str(profile.get("telegram", {}).get("chat_id") or os.getenv("TELEGRAM_CHAT_ID") or "")
    if args.dry_run or not token or not chat_id:
        if not args.dry_run:
            print("⚠️ Telegram credentials missing, printing instead (memory not saved).")
        print("\n" + message + "\n")
        return True
    if not send_telegram(message, token, chat_id):
        print("⚠️ Memory not saved because delivery failed.")
        return False
    state["last_cycle"] = next_block(profile, today)[0].isoformat()
    state["history"].append(
        {"cycle": state["last_cycle"], "suggestions": [d.suggestion for d in plan.days if d.suggestion]}
    )
    prune_state(state, today)
    save_memory(memory)  # after each successful send, so a later failure cannot cause a duplicate
    return True


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    print("🚀 Starting AI Life Planner...")

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        print("❌ GEMINI_API_KEY is missing.")
        return 1

    profiles = load_profiles(args.config)
    if args.profile:
        wanted = re.sub(r"[^a-z0-9]+", "-", args.profile.lower()).strip("-")
        profiles = [p for p in profiles if profile_key(p) == wanted]
        if not profiles:
            print(f"❌ No profile named {args.profile}.")
            return 1
    memory = load_memory()
    feed_cache: dict = {}
    ok = True
    for profile in profiles:
        ok = run_profile(profile, memory, args, api_key, feed_cache) and ok
    print("✅ Done." if ok else "❌ Finished with errors.")
    return 0 if ok else 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):  # emoji in the log must not crash a cp1252 Windows console
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
