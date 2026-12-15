import json
from datetime import UTC, date, datetime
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
    assert memory == {"seen_items": {"a": "2026-12-01", "b": "2026-12-01"}}


def test_load_memory_migrates_reddit_dict(tmp_path):
    path = tmp_path / "memory.json"
    path.write_text(json.dumps({"seen_reddit_posts": {"a": "2026-11-01"}, "seen_items": {"b": "2026-12-01"}}))
    assert planner.load_memory(path) == {"seen_items": {"a": "2026-11-01", "b": "2026-12-01"}}


def test_load_memory_missing_file(tmp_path):
    assert planner.load_memory(tmp_path / "none.json") == {"seen_items": {}}


def test_prune_memory_drops_old_items():
    memory = {"seen_items": {"old": "2026-01-01", "new": "2026-12-01"}}
    planner.prune_memory(memory, today=date(2026, 12, 14), days=60)
    assert memory["seen_items"] == {"new": "2026-12-01"}


# ---- feeds

RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>Events</title>
<item><title>Night &amp; Day Market</title><link>https://ev.example/1</link><guid>ev-1</guid>
  <description><![CDATA[<p>Food trucks <b>and</b> music</p>]]></description>
  <pubDate>Sat, 12 Dec 2026 09:00:00 +1300</pubDate></item>
<item><title>Old gig</title><link>https://ev.example/2</link><pubDate>Mon, 02 Nov 2026 09:00:00 +1300</pubDate></item>
<item><title>Undated</title><link>https://ev.example/3</link></item>
<item><link>https://ev.example/no-title</link></item>
</channel></rss>"""

ATOM_FEED = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Blog</title>
<entry><title>New release</title><id>tag:blog,1</id>
  <link rel="alternate" href="https://blog.example/post"/><link rel="self" href="https://blog.example/self"/>
  <updated>2026-12-13T08:00:00Z</updated><content type="html">&lt;p&gt;Details&lt;/p&gt;</content></entry>
</feed>"""


def test_parse_feed_rss():
    items = planner.parse_feed(RSS, "Events")
    assert [i["title"] for i in items] == ["Night & Day Market", "Old gig", "Undated"]
    first = items[0]
    assert first["id"] == "ev-1" and first["url"] == "https://ev.example/1" and first["source"] == "Events"
    assert first["summary"] == "Food trucks and music"
    assert first["published"].isoformat() == "2026-12-12T09:00:00+13:00"
    assert items[1]["id"] == "https://ev.example/2"  # no guid: the link is the id
    assert items[2]["published"] is None


def test_parse_feed_atom():
    [entry] = planner.parse_feed(ATOM_FEED, "Blog")
    assert entry["url"] == "https://blog.example/post"
    assert entry["id"] == "tag:blog,1"
    assert entry["summary"] == "Details"
    assert entry["published"].year == 2026


def test_news_search_url():
    url = planner.news_search_url("Auckland events", "en-NZ", "NZ")
    assert url == "https://news.google.com/rss/search?q=Auckland+events&hl=en-NZ&gl=NZ&ceid=NZ%3Aen"


def test_feed_sources_combines_feeds_and_searches():
    config = {
        "data_sources": {"feeds": [{"name": "RNZ", "url": "https://rnz.example/rss"}], "news_searches": ["padel"]}
    }
    sources = planner.feed_sources(config)
    assert sources[0] == ("RNZ", "https://rnz.example/rss")
    assert sources[1][0] == "News: padel" and "q=padel" in sources[1][1]


def test_feed_sources_falls_back_to_local_events_for_old_configs():
    config = {"user": {"location": "Auckland, New Zealand"}, "data_sources": {"subreddits": ["auckland"]}}
    [(name, url)] = planner.feed_sources(config)
    assert name == "News: Auckland events this weekend"
    assert "q=Auckland+events+this+weekend" in url


def test_fetch_feeds_filters_seen_old_and_survives_errors(monkeypatch):
    replies = iter([response(status=500), MagicMock(status_code=200, content=RSS), response(payload={})])

    def fake_get(url, **kwargs):
        reply = next(replies)
        if url == "https://bad.example":
            reply.raise_for_status.side_effect = planner.requests.HTTPError("500")
        else:
            reply.raise_for_status.side_effect = None
        return reply

    monkeypatch.setattr(planner.requests, "get", fake_get)
    memory = {"seen_items": {"https://ev.example/3": "2026-12-01"}}
    now = datetime(2026, 12, 14, tzinfo=UTC)

    items = planner.fetch_feeds([("Bad", "https://bad.example"), ("Events", "https://ev.example/rss")], memory, now)

    assert [i["title"] for i in items] == ["Night & Day Market"]  # old gig too old, undated one already seen
    assert items[0]["published"] == "2026-12-12"
    assert memory["seen_items"]["ev-1"] == "2026-12-14"


def test_fetch_feeds_skips_invalid_xml(monkeypatch):
    monkeypatch.setattr(planner.requests, "get", lambda *a, **k: MagicMock(status_code=200, content=b"<html>"))
    assert planner.fetch_feeds([("Broken", "https://x.example")], {"seen_items": {}}) == []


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
                "data_sources": {"feeds": []},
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
