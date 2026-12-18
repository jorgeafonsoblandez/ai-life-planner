"""Make or change a planner profile by describing yourself in plain words.

    python setup_profile.py                       # asks you to describe yourself, then builds the profile
    python setup_profile.py --about "I'm Emma, I live in Takapuna, free Thursdays and Fridays..."
    python setup_profile.py --update jorge "bought the couch; now looking for a road bike under $300"
    python setup_profile.py --upload              # also store config.json as the CONFIG_JSON GitHub secret

Gemini turns the description into a profile. The location is looked up on Open-Meteo (coordinates and time
zone), every suggested feed is downloaded and kept only if it works, and the Telegram chat is detected from
the last message sent to your bot. Nothing is saved until you confirm.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import requests
from pydantic import BaseModel, Field

import planner

CONFIG = Path("config.json")


class Feed(BaseModel):
    name: str
    url: str = Field(description="A real, public RSS or Atom feed URL you are confident exists.")


class ProfileDraft(BaseModel):
    """Everything the planner needs. Each field is required: Gemini's schema does not allow defaults."""

    name: str = Field(description="First name.")
    location: str = Field(description="Suburb or city, region, country, e.g. 'Takapuna, Auckland, New Zealand'.")
    country_code: str = Field(description="ISO 3166-1 alpha-2 code, e.g. 'NZ'.")
    free_days: list[str] = Field(description="English day names, e.g. ['Saturday', 'Sunday'].")
    outdoors: list[str] = Field(description="Outdoor hobbies.")
    social: list[str] = Field(description="Indoor or social hobbies.")
    quests: list[str] = Field(description="Current goals, each one sentence, first person.")
    transportation: str
    budget: str = Field(description="Budget for free days, with currency.")
    dietary: str
    language: str = Field(description="Language the plan should be written in.")
    tone: str
    message_length: str
    notes: str = Field(description="Anything else useful for planning, or ''.")
    news_searches: list[str] = Field(
        description="3-6 Google News searches: local events, each hobby with the city, each quest with the city."
    )
    news_language: str = Field(description="Google News edition language, e.g. 'en-NZ'.")
    feeds: list[Feed] = Field(description="0-4 well-known local event or news feeds. Empty when unsure.")
    assumptions: list[str] = Field(description="What you guessed because the description did not say.")


SETUP_PROMPT = """You set up a weekend and free-day planner. Turn the person's description into a profile.

Rules:
- Use only what they said. When something is missing, choose a sensible default and list it in "assumptions".
- Defaults: free days Saturday and Sunday; language English; tone "Friendly, concise and actionable. Use emojis.";
  message length "Keep it short: at most 3 bullet points per section."; dietary "No restrictions".
- Quests are concrete goals ("Find a junior developer job"). Hobbies split into outdoors and social/indoor.
- Only suggest feeds you are sure exist (for example a city's official events RSS). Otherwise leave "feeds" empty:
  the news searches already cover local events.
"""

UPDATE_PROMPT = """You maintain a planner profile. Apply the person's change to the current profile and return the
whole profile. Keep everything they did not mention exactly as it is. A finished quest is removed; a new goal
becomes a quest. List anything you had to guess in "assumptions"; otherwise return an empty list.

Current profile:
{current}

Change:
{change}
"""


# ---------------------------------------------------------------- building blocks


def geocode(location: str, country_code: str) -> dict | None:
    """Coordinates and time zone for the most specific part of the location that Open-Meteo knows."""
    parts = [p.strip() for p in location.split(",") if p.strip()]
    for part in parts:
        try:
            response = requests.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": part, "count": 1, "countryCode": country_code.upper()},
                timeout=10,
            )
            response.raise_for_status()
            results = response.json().get("results") or []
        except requests.RequestException:
            continue
        if results:
            r = results[0]
            return {
                "lat": round(r["latitude"], 4),
                "lon": round(r["longitude"], 4),
                "timezone": r.get("timezone"),
                "found": ", ".join(x for x in (r.get("name"), r.get("admin1"), r.get("country")) if x),
            }
    return None


def working_feeds(feeds: list[dict]) -> tuple[list[dict], list[str]]:
    """Feeds that download and parse with at least one item, and the names of those that do not."""
    good, bad = [], []
    for feed in feeds:
        try:
            response = requests.get(feed["url"], headers={"User-Agent": planner.USER_AGENT}, timeout=15)
            response.raise_for_status()
            if planner.parse_feed(response.content, feed["name"]):
                good.append({"name": feed["name"], "url": feed["url"]})
                continue
        except (requests.RequestException, ET.ParseError):
            pass
        bad.append(feed["name"])
    return good, bad


def telegram_chats(token: str) -> list[dict]:
    """Chats that recently messaged the bot, newest first: [{id, title}]."""
    try:
        response = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=15)
        updates = response.json().get("result", []) if response.ok else []
    except (requests.RequestException, ValueError):
        return []
    chats: dict = {}
    for update in reversed(updates):
        message = update.get("message") or update.get("edited_message") or update.get("channel_post") or {}
        chat = message.get("chat")
        if chat and chat["id"] not in chats:
            title = chat.get("title") or " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x)
            chats[chat["id"]] = {"id": chat["id"], "title": title or chat.get("username") or str(chat["id"])}
    return list(chats.values())


def to_profile(draft: ProfileDraft, place: dict | None, feeds: list[dict], old: dict | None = None) -> dict:
    """Planner config for the draft. Keeps the old profile's id, chat and schedule lead when updating."""
    old = old or {}
    user = {"name": draft.name, "location": draft.location}
    if place:
        user["coordinates"] = {"lat": place["lat"], "lon": place["lon"]}
        if place.get("timezone"):
            user["timezone"] = place["timezone"]
    elif old.get("user", {}).get("coordinates"):
        user["coordinates"] = old["user"]["coordinates"]
        if old["user"].get("timezone"):
            user["timezone"] = old["user"]["timezone"]
    profile = {}
    if old.get("id"):
        profile["id"] = old["id"]
    profile["user"] = user
    profile["telegram"] = old.get("telegram", {"chat_id": ""})
    profile["schedule"] = {
        "free_days": draft.free_days,
        "send_days_before": old.get("schedule", {}).get("send_days_before", planner.SEND_DAYS_BEFORE),
    }
    profile["interests"] = {"outdoors": draft.outdoors, "social": draft.social}
    profile["quests"] = draft.quests
    profile["data_sources"] = {
        "feeds": feeds,
        "news_searches": draft.news_searches,
        "news_language": draft.news_language,
        "news_country": draft.country_code.upper(),
    }
    profile["preferences"] = {
        **{k: v for k, v in old.get("preferences", {}).items() if k in ("model", "fallback_models")},
        "language": draft.language,
        "tone": draft.tone,
        "message_length": draft.message_length,
    }
    profile["logistics"] = {
        "transportation": draft.transportation,
        "budget": draft.budget,
        "dietary": draft.dietary,
    }
    profile["notes"] = draft.notes
    return profile


def read_profiles(path: Path = CONFIG) -> list[dict]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, list) else [data]


def merge(profiles: list[dict], profile: dict, replace_key: str | None = None) -> list[dict]:
    """Replace the profile with the same key (or ``replace_key``), else append it."""
    key = replace_key or planner.profile_key(profile)
    out, replaced = [], False
    for p in profiles:
        if planner.profile_key(p) == key:
            out.append(profile)
            replaced = True
        else:
            out.append(p)
    return out if replaced else out + [profile]


def write_profiles(profiles: list[dict], path: Path = CONFIG) -> None:
    data = profiles[0] if len(profiles) == 1 else profiles
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def summary(profile: dict, assumptions: list[str], place: dict | None, bad_feeds: list[str]) -> str:
    u, s = profile["user"], profile["schedule"]
    lines = [
        f"Name:        {u['name']}",
        f"Location:    {u['location']}" + (f"  (found: {place['found']}, {place.get('timezone')})" if place else ""),
        f"Free days:   {', '.join(s['free_days'])}  (plan arrives {s['send_days_before']} days before)",
        f"Outdoors:    {', '.join(profile['interests']['outdoors']) or '-'}",
        f"Social:      {', '.join(profile['interests']['social']) or '-'}",
        "Quests:      " + ("\n             ".join(profile["quests"]) or "-"),
        f"Getting around: {profile['logistics']['transportation']}",
        f"Budget:      {profile['logistics']['budget']}",
        f"Searches:    {'; '.join(profile['data_sources']['news_searches'])}",
        f"Feeds:       {', '.join(f['name'] for f in profile['data_sources']['feeds']) or '-'}",
        f"Telegram:    {profile['telegram'].get('chat_id') or 'TELEGRAM_CHAT_ID default'}",
    ]
    if not place and not u.get("coordinates"):
        lines.append("⚠️ Location not found: add user.coordinates by hand, or describe it differently.")
    if bad_feeds:
        lines.append(f"Dropped feeds that did not work: {', '.join(bad_feeds)}")
    if assumptions:
        lines.append("Guessed:     " + "\n             ".join(assumptions))
    return "\n".join(lines)


def ask(question: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    answer = input(f"{question} [{hint}] ").strip().lower()
    return default if not answer else answer.startswith("y")


def read_description() -> str:
    print("Describe yourself in a few sentences: where you live, your free days, hobbies, current goals,")
    print("how you get around and your budget. Finish with an empty line.\n")
    lines = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if not line.strip():
            break
        lines.append(line)
    return "\n".join(lines).strip()


def pick_chat(token: str, interactive: bool) -> str:
    chats = telegram_chats(token)
    if not chats and interactive:
        input("Send any message to your Telegram bot from the chat that should get the plans, then press Enter...")
        chats = telegram_chats(token)
    if not chats:
        print("No Telegram chat found; the profile will use TELEGRAM_CHAT_ID.")
        return ""
    if len(chats) == 1 or not interactive:
        print(f"Telegram chat: {chats[0]['title']} ({chats[0]['id']})")
        return str(chats[0]["id"])
    for i, c in enumerate(chats, 1):
        print(f"  {i}. {c['title']} ({c['id']})")
    choice = input("Which chat gets the plans? [1] ").strip() or "1"
    return str(chats[int(choice) - 1]["id"]) if choice.isdigit() and 0 < int(choice) <= len(chats) else ""


def upload(path: Path, repo: str | None) -> bool:
    cmd = ["gh", "secret", "set", "CONFIG_JSON"] + (["-R", repo] if repo else [])
    try:
        result = subprocess.run(cmd, input=path.read_text(encoding="utf-8"), text=True, encoding="utf-8")
    except FileNotFoundError:
        print("gh is not installed (https://cli.github.com); paste config.json into the CONFIG_JSON secret by hand.")
        return False
    return result.returncode == 0


# ---------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Make or change a planner profile from a plain description.")
    p.add_argument("--about", help="Your description, instead of typing it when asked.")
    p.add_argument("--about-file", type=Path, help="Read the description from a text file.")
    p.add_argument("--update", nargs=2, metavar=("PROFILE", "CHANGE"), help="Change an existing profile.")
    p.add_argument("--config", type=Path, default=CONFIG, help="Profiles file (default config.json).")
    p.add_argument("--no-telegram", action="store_true", help="Do not look for the Telegram chat.")
    p.add_argument("--upload", action="store_true", help="Store the file as the CONFIG_JSON GitHub secret.")
    p.add_argument("--repo", help="Repository for --upload, OWNER/NAME (default: this checkout's).")
    p.add_argument("--yes", action="store_true", help="Save without asking.")
    args = p.parse_args(argv)

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        print("❌ GEMINI_API_KEY is missing (put it in .env).")
        return 1
    interactive = sys.stdin.isatty() and not args.yes
    profiles = read_profiles(args.config)
    old, replace_key = None, None

    if args.update:
        wanted = planner.profile_key({"id": args.update[0]})
        old = next((x for x in profiles if planner.profile_key(x) == wanted), None)
        if old is None:
            names = ", ".join(planner.profile_key(x) for x in profiles) or "none"
            print(f"❌ No profile {args.update[0]} in {args.config} (profiles: {names}).")
            return 1
        replace_key = wanted
        prompt = UPDATE_PROMPT.format(current=json.dumps(old, ensure_ascii=False, indent=2), change=args.update[1])
    else:
        text = args.about or (args.about_file.read_text(encoding="utf-8") if args.about_file else None)
        text = text or (read_description() if sys.stdin.isatty() else sys.stdin.read().strip())
        if not text:
            print("❌ No description given.")
            return 1
        prompt = SETUP_PROMPT + "\nDescription:\n" + text

    draft = planner.ask_structured(prompt, ProfileDraft, planner.model_chain({}), api_key, temperature=0.2)
    if draft is None:
        return 1
    location_changed = not old or draft.location != old.get("user", {}).get("location")
    place = geocode(draft.location, draft.country_code) if location_changed else None
    feeds, bad = working_feeds([f.model_dump() for f in draft.feeds])
    profile = to_profile(draft, place, feeds, old)

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if token and not args.no_telegram and not profile["telegram"].get("chat_id"):
        profile["telegram"]["chat_id"] = pick_chat(token, interactive)

    print("\n" + summary(profile, draft.assumptions, place, bad) + "\n")
    if interactive and not ask(f"Save to {args.config}?"):
        print("Nothing saved.")
        return 0
    profiles = merge(profiles, profile, replace_key)
    write_profiles(profiles, args.config)
    print(
        f"✅ Saved {len(profiles)} profile(s) to {args.config}. Try it: python planner.py --dry-run --profile "
        f"{planner.profile_key(profile)}"
    )

    if args.upload or (interactive and ask("Also store it as the CONFIG_JSON secret on GitHub?", default=False)):
        if upload(args.config, args.repo):
            print("✅ CONFIG_JSON updated: the next scheduled run uses it.")
        else:
            return 1
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
