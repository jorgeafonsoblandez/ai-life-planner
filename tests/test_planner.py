import json
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import planner
from planner import DayPlan, NewsItem, Plan, QuestAdvice


def make_plan(**overrides):
    data = {
        "headline": "Sunny weekend ahead",
        "days": [DayPlan(day="Saturday", weather="18°C, sun", suggestion="Hike Rangitoto")],
        "quests": [QuestAdvice(quest="Used couch", steps=["Check Marketplace"])],
        "news": [],
        "sign_off": "Enjoy!",
    }
    data.update(overrides)
    return Plan(**data)


def response(status=200, payload=None, text=""):
    r = MagicMock(status_code=status, text=text)
    r.json.return_value = payload or {}
    r.raise_for_status.side_effect = None if status == 200 else planner.requests.HTTPError(str(status))
    return r


# ---- memory


def test_load_memory_migrates_old_list(tmp_path):
    path = tmp_path / "memory.json"
    path.write_text(json.dumps({"seen_reddit_posts": ["a", "b"]}))
    memory = planner.load_memory(path, today=date(2026, 12, 1))
    assert memory["seen_reddit_posts"] == {"a": "2026-12-01", "b": "2026-12-01"}


def test_load_memory_missing_file(tmp_path):
    assert planner.load_memory(tmp_path / "none.json") == {"seen_reddit_posts": {}}


def test_prune_memory_drops_old_posts():
    memory = {"seen_reddit_posts": {"old": "2026-01-01", "new": "2026-12-01"}}
    planner.prune_memory(memory, today=date(2026, 12, 14), days=60)
    assert memory["seen_reddit_posts"] == {"new": "2026-12-01"}


# ---- reddit


def test_fetch_reddit_skips_seen_and_survives_errors(monkeypatch):
    listing = {
        "data": {
            "children": [
                {"data": {"id": "seen", "title": "Old", "score": 1, "permalink": "/r/x/1"}},
                {"data": {"id": "fresh", "title": "New", "selftext": "x" * 900, "score": 5, "permalink": "/r/x/2"}},
            ]
        }
    }
    calls = iter([response(payload=listing), response(status=429)])
    monkeypatch.setattr(planner.requests, "get", lambda *a, **k: next(calls))
    memory = {"seen_reddit_posts": {"seen": "2026-12-01"}}

    posts = planner.fetch_reddit(["auckland", "blocked"], memory, today=date(2026, 12, 14))

    assert [p["title"] for p in posts] == ["New"]
    assert len(posts[0]["text"]) == 500
    assert posts[0]["url"] == "https://reddit.com/r/x/2"
    assert memory["seen_reddit_posts"]["fresh"] == "2026-12-14"


# ---- rendering


def test_render_plan_escapes_everything():
    plan = make_plan(headline="<script> & co", quests=[QuestAdvice(quest="Job < $100k", steps=["a > b"])])
    text = planner.render_plan(plan)
    assert "&lt;script&gt; &amp; co" in text
    assert "Job &lt; $100k" in text and "a &gt; b" in text
    assert "<script>" not in text


def test_render_plan_links_only_http_urls():
    plan = make_plan(
        news=[
            NewsItem(title="Good", why="w", url="https://reddit.com/r/a"),
            NewsItem(title="Bad", why="w", url="javascript:alert(1)"),
        ]
    )
    text = planner.render_plan(plan)
    assert '<a href="https://reddit.com/r/a">Good</a>' in text
    assert "javascript" not in text


def test_render_plan_omits_empty_news():
    assert "News" not in planner.render_plan(make_plan())


# ---- splitting


def test_split_message_short_is_one_chunk():
    assert planner.split_message("hello\nworld") == ["hello\nworld"]


def test_split_message_respects_limit_and_keeps_lines():
    text = "\n".join(f"line {i:03}" for i in range(100))  # 8 chars a line
    chunks = planner.split_message(text, limit=50)
    assert all(len(c) <= 50 for c in chunks)
    assert "\n".join(chunks).split("\n") == text.split("\n")


def test_split_message_hard_cuts_huge_line():
    chunks = planner.split_message("x" * 120, limit=50)
    assert [len(c) for c in chunks] == [50, 50, 20]


# ---- telegram


def test_send_telegram_retries_plain_text_on_parse_error(monkeypatch):
    posted = []

    def fake_post(url, json, timeout):
        posted.append(dict(json))
        if "parse_mode" in json:
            return response(status=400, text="can't parse entities")
        return response()

    monkeypatch.setattr(planner.requests, "post", fake_post)
    assert planner.send_telegram("hi", "token", "chat") is True
    assert "parse_mode" not in posted[-1]


def test_send_telegram_reports_failure(monkeypatch):
    monkeypatch.setattr(planner.requests, "post", lambda *a, **k: response(status=500, text="boom"))
    assert planner.send_telegram("hi", "token", "chat") is False


# ---- prompt & main


def test_build_prompt_includes_profile():
    config = json.loads((Path(__file__).parent.parent / "config.example.json").read_text(encoding="utf-8"))
    prompt = planner.build_prompt(config, None, [])
    assert "Auckland" in prompt and "Unavailable." in prompt and "None." in prompt


def test_main_dry_run_never_sends_or_saves(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "user": {"name": "T", "coordinates": {"lat": 0, "lon": 0}},
                "data_sources": {"subreddits": []},
            }
        )
    )
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "c")
    monkeypatch.setattr(planner, "fetch_weather", lambda lat, lon: None)
    monkeypatch.setattr(planner, "generate_plan", lambda *a, **k: make_plan())
    monkeypatch.setattr(planner, "send_telegram", lambda *a: pytest.fail("sent during dry run"))

    assert planner.main(["--dry-run"]) == 0
    assert "Sunny weekend ahead" in capsys.readouterr().out
    assert not (tmp_path / "memory.json").exists()


def test_main_needs_api_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert planner.main([]) == 1
