import json
from unittest.mock import MagicMock

import planner
import setup_profile as sp
from tests.test_planner import RSS


def draft(**over):
    data = {
        "name": "Sam",
        "location": "Takapuna, Auckland, New Zealand",
        "country_code": "nz",
        "free_days": ["Thursday", "Friday"],
        "outdoors": ["Swimming"],
        "social": ["Board games"],
        "quests": ["Find a marketing job"],
        "transportation": "Bus and bike",
        "budget": "NZ$60",
        "dietary": "Vegetarian",
        "language": "English",
        "tone": "Warm",
        "message_length": "Short",
        "notes": "",
        "news_searches": ["Takapuna events"],
        "news_language": "en-NZ",
        "feeds": [{"name": "Good", "url": "https://ok.example/rss"}, {"name": "Bad", "url": "https://bad.example"}],
        "assumptions": ["Tone"],
    }
    data.update(over)
    return sp.ProfileDraft(**data)


def fake_get(url, params=None, **kwargs):
    r = MagicMock(ok=True, status_code=200)
    r.raise_for_status = lambda: None
    if "geocoding" in url:
        found = params["name"] == "Auckland"
        r.json.return_value = (
            {
                "results": [
                    {
                        "latitude": -36.84851,
                        "longitude": 174.76334,
                        "timezone": "Pacific/Auckland",
                        "name": "Auckland",
                        "country": "New Zealand",
                    }
                ]
            }
            if found
            else {}
        )
    elif "getUpdates" in url:
        r.json.return_value = {
            "result": [
                {"message": {"chat": {"id": 1, "first_name": "Old"}}},
                {"message": {"chat": {"id": 2, "first_name": "Sam", "last_name": "Lee"}}},
                {"message": {"chat": {"id": 1, "first_name": "Old"}}},
            ]
        }
    elif "bad.example" in url:
        r.content = b"<html>not a feed"
    else:
        r.content = RSS
    return r


def test_schema_is_accepted_by_gemini_sdk():
    from google.genai import _transformers

    _transformers.t_schema(MagicMock(vertexai=False), sp.ProfileDraft)


def test_geocode_tries_parts_until_one_is_found(monkeypatch):
    monkeypatch.setattr(sp.requests, "get", fake_get)
    place = sp.geocode("Takapuna, Auckland, New Zealand", "nz")
    assert place == {"lat": -36.8485, "lon": 174.7633, "timezone": "Pacific/Auckland", "found": "Auckland, New Zealand"}
    assert sp.geocode("Nowhere", "nz") is None


def test_working_feeds_drops_broken(monkeypatch):
    monkeypatch.setattr(sp.requests, "get", fake_get)
    good, bad = sp.working_feeds(
        [{"name": "Good", "url": "https://ok.example/rss"}, {"name": "Bad", "url": "https://bad.example"}]
    )
    assert good == [{"name": "Good", "url": "https://ok.example/rss"}] and bad == ["Bad"]


def test_telegram_chats_newest_first_unique(monkeypatch):
    monkeypatch.setattr(sp.requests, "get", fake_get)
    assert sp.telegram_chats("t") == [{"id": 1, "title": "Old"}, {"id": 2, "title": "Sam Lee"}]


def test_to_profile_is_a_valid_planner_profile():
    place = {"lat": -36.8, "lon": 174.7, "timezone": "Pacific/Auckland", "found": "Auckland"}
    profile = sp.to_profile(draft(), place, [{"name": "Good", "url": "https://ok.example/rss"}])
    assert profile["user"]["coordinates"] == {"lat": -36.8, "lon": 174.7}
    assert profile["data_sources"]["news_country"] == "NZ"
    assert planner.free_weekdays(profile) == {3, 4}
    assert planner.feed_sources(profile)[0] == ("Good", "https://ok.example/rss")
    prompt = planner.build_prompt(profile, {}, [], [], [])
    assert "Board games" in prompt and "Vegetarian" in prompt


def test_to_profile_update_keeps_id_chat_lead_and_place():
    old = {
        "id": "sam",
        "user": {
            "location": "Takapuna, Auckland, New Zealand",
            "coordinates": {"lat": 1, "lon": 2},
            "timezone": "Pacific/Auckland",
        },
        "telegram": {"chat_id": 9},
        "schedule": {"send_days_before": 3},
        "preferences": {"model": "m"},
    }
    profile = sp.to_profile(draft(), None, [], old)
    assert profile["id"] == "sam" and profile["telegram"] == {"chat_id": 9}
    assert profile["schedule"]["send_days_before"] == 3
    assert profile["user"]["coordinates"] == {"lat": 1, "lon": 2}
    assert profile["preferences"]["model"] == "m"


def test_merge_replaces_same_profile_or_appends():
    a, b = {"user": {"name": "A"}}, {"user": {"name": "B"}}
    assert sp.merge([a], b) == [a, b]
    a2 = {"user": {"name": "A"}, "quests": ["new"]}
    assert sp.merge([a, b], a2) == [a2, b]


def run_main(monkeypatch, tmp_path, argv, result):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setattr(sp.requests, "get", fake_get)
    prompts = []
    monkeypatch.setattr(planner, "ask_structured", lambda prompt, *a, **k: prompts.append(prompt) or result)
    monkeypatch.setattr(sp.sys.stdin, "isatty", lambda: False, raising=False)
    config = tmp_path / "config.json"
    code = sp.main([*argv, "--config", str(config), "--yes"])
    return code, config, prompts


def test_main_new_profile_appends_to_existing_file(monkeypatch, tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"user": {"name": "Jorge"}}))
    code, config, prompts = run_main(monkeypatch, tmp_path, ["--about", "I'm Sam in Takapuna"], draft())
    assert code == 0
    data = json.loads(config.read_text(encoding="utf-8"))
    assert [p["user"]["name"] for p in data] == ["Jorge", "Sam"]
    sam = data[1]
    assert sam["telegram"]["chat_id"] == "1"  # newest chat that messaged the bot
    assert sam["user"]["timezone"] == "Pacific/Auckland"
    assert [f["name"] for f in sam["data_sources"]["feeds"]] == ["Good"]
    assert "I'm Sam in Takapuna" in prompts[0]


def test_main_update_replaces_profile_and_sends_current_one(monkeypatch, tmp_path):
    old = {
        "user": {"name": "Sam", "location": "Takapuna, Auckland, New Zealand", "coordinates": {"lat": 1, "lon": 2}},
        "telegram": {"chat_id": 5},
        "quests": ["Buy a couch"],
    }
    (tmp_path / "config.json").write_text(json.dumps([old, {"user": {"name": "Jorge"}}]))
    code, config, prompts = run_main(monkeypatch, tmp_path, ["--update", "sam", "bought the couch"], draft())
    assert code == 0
    data = json.loads(config.read_text(encoding="utf-8"))
    assert data[0]["quests"] == ["Find a marketing job"] and data[0]["telegram"] == {"chat_id": 5}
    assert data[0]["user"]["coordinates"] == {"lat": 1, "lon": 2}  # same location: not looked up again
    assert "Buy a couch" in prompts[0] and "bought the couch" in prompts[0]


def test_main_update_unknown_profile(monkeypatch, tmp_path):
    code, _, _ = run_main(monkeypatch, tmp_path, ["--update", "nobody", "x"], draft())
    assert code == 1
