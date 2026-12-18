import json
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import MagicMock

import planner
from planner import DayPlan, NewsItem, Plan, QuestAdvice


def make_plan(**overrides):
    data = {
        "headline": "Sunny weekend ahead",
        "days": [DayPlan(day="Saturday", weather="18°C, sun", suggestion="Hike Rangitoto", cost="Free", url="")],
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
    assert memory == {"profiles": {}, "legacy_seen_items": {"a": "2026-12-01", "b": "2026-12-01"}}


def test_load_memory_migrates_v2_into_first_profile(tmp_path):
    path = tmp_path / "memory.json"
    path.write_text(json.dumps({"seen_reddit_posts": {"a": "2026-11-01"}, "seen_items": {"b": "2026-12-01"}}))
    memory = planner.load_memory(path)
    first = planner.profile_state(memory, "jorge")
    assert first["seen_items"] == {"a": "2026-11-01", "b": "2026-12-01"}
    assert planner.profile_state(memory, "emma")["seen_items"] == {}
    assert "legacy_seen_items" not in memory


def test_load_memory_missing_file(tmp_path):
    assert planner.load_memory(tmp_path / "none.json") == {"profiles": {}}


def test_prune_state_drops_old_items_and_history():
    state = {
        "seen_items": {"old": "2026-01-01", "new": "2026-12-01"},
        "last_cycle": None,
        "history": [{"cycle": str(i)} for i in range(9)],
    }
    planner.prune_state(state, today=date(2026, 12, 14), days=60)
    assert state["seen_items"] == {"new": "2026-12-01"}
    assert [h["cycle"] for h in state["history"]] == ["5", "6", "7", "8"]


def test_profile_key():
    assert planner.profile_key({"user": {"name": "Emma Rose"}}) == "emma-rose"
    assert planner.profile_key({"id": "Me", "user": {"name": "X"}}) == "me"
    assert planner.profile_key({}) == "default"


def test_load_profiles_accepts_object_or_list(tmp_path):
    one, many = tmp_path / "one.json", tmp_path / "many.json"
    one.write_text(json.dumps({"user": {"name": "A"}}))
    many.write_text(json.dumps([{"user": {"name": "B"}}, {"user": {"name": "C"}}]))
    names = [p["user"]["name"] for p in planner.load_profiles([one, many])]
    assert names == ["A", "B", "C"]


# ---- dates

WEEKEND = {"schedule": {"free_days": ["Saturday", "Sunday"]}}
THU_FRI = {"schedule": {"free_days": ["Thursday", "Friday"], "send_days_before": 1}}


def test_next_block_weekend_from_thursday_and_during_it():
    thu = date(2026, 12, 17)
    assert planner.next_block(WEEKEND, thu) == [date(2026, 12, 19), date(2026, 12, 20)]
    sunday = date(2026, 12, 20)
    assert planner.next_block(WEEKEND, sunday) == [date(2026, 12, 19), date(2026, 12, 20)]


def test_is_due_window_and_once_per_block():
    state = planner.empty_state()
    assert planner.is_due(WEEKEND, state, date(2026, 12, 16))[0] is False  # Wednesday: 3 days ahead
    due, days = planner.is_due(WEEKEND, state, date(2026, 12, 17))  # Thursday
    assert due and days == [date(2026, 12, 19), date(2026, 12, 20)]
    state["last_cycle"] = "2026-12-19"
    assert planner.is_due(WEEKEND, state, date(2026, 12, 18))[0] is False  # already sent
    assert planner.is_due(WEEKEND, state, date(2026, 12, 20))[0] is False  # Sunday, same block
    assert planner.is_due(WEEKEND, state, date(2026, 12, 24))[0] is True  # next Thursday


def test_is_due_late_run_plans_only_remaining_days():
    due, days = planner.is_due(WEEKEND, planner.empty_state(), date(2026, 12, 20))  # dropped runs until Sunday
    assert due and days == [date(2026, 12, 20)]


def test_is_due_custom_free_days_and_lead():
    assert planner.is_due(THU_FRI, planner.empty_state(), date(2026, 12, 15))[0] is False  # Tuesday
    due, days = planner.is_due(THU_FRI, planner.empty_state(), date(2026, 12, 16))  # Wednesday
    assert due and days == [date(2026, 12, 17), date(2026, 12, 18)]


def test_last_chance():
    assert planner.last_chance([date(2026, 12, 19)], date(2026, 12, 17)) is False
    assert planner.last_chance([date(2026, 12, 19)], date(2026, 12, 18)) is True


def test_local_today_uses_weather_timezone():
    assert planner.local_today({"timezone": "Pacific/Kiritimati"}, {}) >= datetime.now(UTC).date()
    assert planner.local_today({"timezone": "Bad/Zone", "utc_offset_seconds": 0}, {}) == datetime.now(UTC).date()


WEATHER = {
    "timezone": "Pacific/Auckland",
    "daily": {
        "time": ["2026-12-18", "2026-12-19", "2026-12-20"],
        "weather_code": [0, 63, 2],
        "temperature_2m_max": [24.1, 19.6, 22.0],
        "temperature_2m_min": [15.0, 14.2, 13.9],
        "precipitation_sum": [0, 12.5, 0.1],
        "precipitation_probability_max": [5, 90, 20],
        "wind_speed_10m_max": [12, 30, 15],
        "uv_index_max": [9.1, 3.0, 8.0],
        "sunrise": ["2026-12-18T05:58", "2026-12-19T05:58", "2026-12-20T05:59"],
        "sunset": ["2026-12-18T20:36", "2026-12-19T20:37", "2026-12-20T20:37"],
    },
}


def test_forecast_for_only_requested_days_readable():
    f = planner.forecast_for(WEATHER, [date(2026, 12, 19), date(2026, 12, 20)])
    assert list(f) == ["2026-12-19", "2026-12-20"]
    assert f["2026-12-19"]["conditions"] == "rain" and f["2026-12-19"]["wet"] is True
    assert f["2026-12-20"]["sunset"] == "20:37"
    assert planner.forecast_for(None, [date(2026, 12, 19)]) == {}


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
    seen = {"https://ev.example/3": "2026-12-01"}
    now = datetime(2026, 12, 14, tzinfo=UTC)

    items = planner.fetch_feeds([("Bad", "https://bad.example"), ("Events", "https://ev.example/rss")], seen, now)

    assert [i["title"] for i in items] == ["Night & Day Market"]  # old gig too old, undated one already seen
    assert items[0]["published"] == "2026-12-12"
    assert seen["ev-1"] == "2026-12-14"


def test_fetch_feeds_cache_downloads_shared_feed_once(monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return MagicMock(status_code=200, content=RSS, raise_for_status=lambda: None)

    monkeypatch.setattr(planner.requests, "get", fake_get)
    cache, now = {}, datetime(2026, 12, 14, tzinfo=UTC)
    a = planner.fetch_feeds([("Events", "https://ev.example/rss")], {}, now, cache)
    b = planner.fetch_feeds([("Events", "https://ev.example/rss")], {}, now, cache)
    assert calls == ["https://ev.example/rss"]
    assert [i["title"] for i in a] == [i["title"] for i in b]


def test_get_feed_spaces_requests_and_retries_429(monkeypatch):
    replies = iter([MagicMock(status_code=429, headers={"Retry-After": "7"}), MagicMock(status_code=200)])
    monkeypatch.setattr(planner.requests, "get", lambda *a, **k: next(replies))
    monkeypatch.setattr(planner, "_last_request", {})
    waits, now = [], [100.0]
    r = planner.get_feed("https://news.example/rss?q=a", sleep=waits.append, clock=lambda: now[0])
    assert r.status_code == 200
    assert waits == [7, 2.0]  # Retry-After, then the 2 s gap to the same host
    monkeypatch.setattr(planner.requests, "get", lambda *a, **k: MagicMock(status_code=429, headers={}))
    now[0] = 200.0
    assert planner.get_feed("https://other.example/x", sleep=waits.append, clock=lambda: now[0]).status_code == 429


def test_clean_url_drops_tracking():
    assert planner._clean_url("https://x.example/a?utm_medium=rss&id=3&utm_source=f") == "https://x.example/a?id=3"
    assert planner._clean_url("https://x.example/a?utm_medium=rss") == "https://x.example/a"


def test_fetch_feeds_skips_invalid_xml(monkeypatch):
    monkeypatch.setattr(planner.requests, "get", lambda *a, **k: MagicMock(status_code=200, content=b"<html>"))
    assert planner.fetch_feeds([("Broken", "https://x.example")], {}) == []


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


def test_render_plan_links_day_suggestion_and_cost():
    day = DayPlan(
        day="Saturday 19 Dec", weather="sun", suggestion="Night market", cost="Free", url="https://ev.example/1"
    )
    text = planner.render_plan(make_plan(days=[day]))
    assert '<a href="https://ev.example/1">Night market</a> (Free)' in text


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
    assert planner.send_telegram("hi", "token", "chat", sleep=lambda s: None) is False


def test_send_telegram_waits_out_rate_limit(monkeypatch):
    replies = iter([response(status=429, payload={"parameters": {"retry_after": 7}}), response()])
    monkeypatch.setattr(planner.requests, "post", lambda *a, **k: next(replies))
    waits = []
    assert planner.send_telegram("hi", "token", "chat", sleep=waits.append) is True
    assert waits == [7]


def test_send_telegram_does_not_retry_client_errors(monkeypatch):
    calls = []
    monkeypatch.setattr(
        planner.requests, "post", lambda *a, **k: calls.append(1) or response(400, text="chat not found")
    )
    assert planner.send_telegram("hi", "token", "chat", sleep=lambda s: None) is False
    assert len(calls) == 1


# ---- gemini


class FakeModels:
    def __init__(self, outcomes):
        self.outcomes, self.calls = outcomes, []

    def generate_content(self, model, contents, config):
        self.calls.append(model)
        outcome = self.outcomes.get(model, "503 UNAVAILABLE")
        if isinstance(outcome, str):
            raise RuntimeError(outcome)
        return MagicMock(parsed=outcome)


def test_generate_plan_falls_back_to_the_next_model():
    models = FakeModels({"b": make_plan()})
    client = MagicMock(models=models)
    waits = []
    plan = planner.generate_plan("p", ["a", "b"], "k", sleep=waits.append, client=client)
    assert plan.headline == "Sunny weekend ahead"
    assert models.calls == ["a", "a", "b"]
    assert waits == [planner.BACKOFF[0]]


def test_generate_plan_skips_missing_model_at_once_and_gives_up():
    models = FakeModels({"gone": "404 NOT_FOUND models/gone"})
    plan = planner.generate_plan("p", ["gone", "busy"], "k", sleep=lambda s: None, client=MagicMock(models=models))
    assert plan is None
    assert models.calls == ["gone", "busy", "busy"]


def test_generate_plan_stops_at_once_on_an_invalid_request():
    class Bad(FakeModels):
        def generate_content(self, model, contents, config):
            self.calls.append(model)
            raise ValueError("Default value is not supported in the response schema for the Gemini API.")

    models = Bad({})
    assert planner.generate_plan("p", ["a", "b"], "k", sleep=lambda s: None, client=MagicMock(models=models)) is None
    assert models.calls == ["a"]


def test_generate_plan_retries_a_malformed_answer():
    class Garbled(FakeModels):
        def generate_content(self, model, contents, config):
            self.calls.append(model)
            if len(self.calls) == 1:
                return MagicMock(parsed=None, text='{"headline": "x"}')  # missing fields
            return MagicMock(parsed=make_plan())

    models = Garbled({})
    plan = planner.generate_plan("p", ["a"], "k", sleep=lambda s: None, client=MagicMock(models=models))
    assert plan is not None and models.calls == ["a", "a"]


def test_plan_schema_is_accepted_by_gemini_sdk():
    """The SDK refuses some pydantic features (defaults); build the real request config offline."""
    from google.genai import _transformers, types

    config = types.GenerateContentConfig(response_mime_type="application/json", response_schema=planner.Plan)
    _transformers.t_schema(MagicMock(vertexai=False), config.response_schema)


def test_model_chain_dedupes_and_respects_overrides(monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "x")
    chain = planner.model_chain({"preferences": {"model": "gemini-3.6-flash"}})
    assert chain[:2] == ["x", "gemini-3.6-flash"] and chain.count("gemini-3.6-flash") == 1
    monkeypatch.delenv("GEMINI_MODEL")
    assert planner.model_chain({"preferences": {"fallback_models": ["m1"]}}) == ["m1"]


def test_basic_plan_follows_the_weather():
    config = {"interests": {"outdoors": ["Hiking"], "social": ["Live music"]}}
    days = [date(2026, 12, 19), date(2026, 12, 20)]
    items = [{"title": "Gig", "source": "Events", "url": "https://ev.example/1"}]
    plan = planner.basic_plan(config, days, planner.forecast_for(WEATHER, days), items)
    assert [d.suggestion for d in plan.days] == ["Live music", "Hiking"]  # rain Saturday, dry Sunday
    assert plan.days[0].weather == "rain, 14-20°C"
    assert plan.news[0].url == "https://ev.example/1"


# ---- prompt & main


def test_build_prompt_includes_profile_dates_and_history():
    config = json.loads((Path(__file__).parent.parent / "config.example.json").read_text(encoding="utf-8"))
    days = [date(2026, 12, 19)]
    history = [{"cycle": "2026-12-12", "suggestions": ["Hike Rangitoto"]}]
    prompt = planner.build_prompt(config, {}, [], days, history, today=date(2026, 12, 17))
    assert "Auckland" in prompt and "Unavailable." in prompt and "None." in prompt
    assert "Saturday 19 Dec 2026 (2026-12-19)" in prompt
    assert "Hike Rangitoto" in prompt


def setup_main(monkeypatch, tmp_path, profiles, plan=None, today=date(2026, 12, 17)):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.json").write_text(json.dumps(profiles))
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "default-chat")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(planner, "fetch_weather", lambda lat, lon: None)
    monkeypatch.setattr(planner, "local_today", lambda weather, profile: today)
    monkeypatch.setattr(planner, "fetch_feeds", lambda *a, **k: [])
    monkeypatch.setattr(planner, "generate_plan", lambda *a, **k: plan)
    sent = []
    monkeypatch.setattr(planner, "send_telegram", lambda msg, token, chat: sent.append((chat, msg)) or True)
    return sent


PROFILE = {"user": {"name": "Jorge", "coordinates": {"lat": 0, "lon": 0}}, "data_sources": {"feeds": []}}
EMMA = {
    "user": {"name": "Emma", "coordinates": {"lat": 0, "lon": 0}},
    "schedule": {"free_days": ["Thursday", "Friday"]},
    "telegram": {"chat_id": 42},
}


def test_main_dry_run_never_sends_or_saves(monkeypatch, tmp_path, capsys):
    sent = setup_main(monkeypatch, tmp_path, PROFILE, make_plan(), today=date(2026, 12, 14))  # Monday: not due
    assert planner.main(["--dry-run"]) == 0
    assert "Sunny weekend ahead" in capsys.readouterr().out
    assert sent == []
    assert not (tmp_path / "memory.json").exists()


def test_main_sends_each_due_profile_once_to_its_own_chat(monkeypatch, tmp_path):
    sent = setup_main(monkeypatch, tmp_path, [PROFILE, EMMA], make_plan(), today=date(2026, 12, 17))
    assert planner.main([]) == 0
    assert [chat for chat, _ in sent] == ["default-chat", "42"]  # Jorge: Sat-Sun ahead; Emma: Thu-Fri under way
    memory = json.loads((tmp_path / "memory.json").read_text())
    assert memory["profiles"]["jorge"]["last_cycle"] == "2026-12-19"
    assert memory["profiles"]["jorge"]["history"][0]["suggestions"] == ["Hike Rangitoto"]
    assert planner.main([]) == 0
    assert len(sent) == 2  # second run the same day sends nothing


def test_main_profile_filter_and_force(monkeypatch, tmp_path):
    sent = setup_main(monkeypatch, tmp_path, [PROFILE, EMMA], make_plan(), today=date(2026, 12, 14))
    assert planner.main(["--profile", "emma", "--force"]) == 0
    assert [chat for chat, _ in sent] == ["42"]
    assert planner.main(["--profile", "nobody"]) == 1


def test_main_gemini_down_waits_then_sends_basic_plan_on_last_chance(monkeypatch, tmp_path):
    sent = setup_main(monkeypatch, tmp_path, PROFILE, plan=None, today=date(2026, 12, 17))  # Thursday
    assert planner.main([]) == 1  # Friday's run can still try
    assert sent == []
    setup_main(monkeypatch, tmp_path, PROFILE, plan=None, today=date(2026, 12, 18))  # Friday: last chance
    sent = []
    monkeypatch.setattr(planner, "send_telegram", lambda msg, token, chat: sent.append(msg) or True)
    assert planner.main([]) == 0
    assert "Gemini was unavailable" in sent[0]


def test_main_writes_actions_summary(monkeypatch, tmp_path):
    setup_main(monkeypatch, tmp_path, PROFILE, make_plan())
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert planner.main([]) == 0
    assert "## Jorge: Sat 19 Dec" in summary.read_text(encoding="utf-8")


def test_main_needs_api_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert planner.main([]) == 1
