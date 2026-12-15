# 🧠 AI Life Planner

[![CI](https://github.com/jorgeafonsoblandez/ai-life-planner/actions/workflows/ci.yml/badge.svg)](https://github.com/jorgeafonsoblandez/ai-life-planner/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Your own proactive AI life planner. Instead of waiting for you to ask, it wakes up every Thursday, reads your life profile (hobbies, free days, goals), checks the local weather and community news, and sends a weekend plan to your Telegram.

## How it works

```mermaid
flowchart LR
    A[config.json<br/>life profile] --> P[planner.py]
    B[Open-Meteo<br/>7-day forecast] --> P
    C[RSS / Atom feeds<br/>events, news, searches] --> P
    M[(memory.json<br/>items already sent)] <--> P
    P -- prompt + JSON schema --> G[Gemini]
    G -- structured Plan --> P
    P -- escaped HTML, split to 4096 chars --> T[Telegram]
```

1. **Life profile.** One `config.json` holds who and where you are, free days, hobbies, logistics (car, budget, diet), your current **quests** ("buy a used couch under $100") and the tone, language and length of the message.
2. **Live context.** A free, hyper-local forecast from [Open-Meteo](https://open-meteo.com/) and new items from the RSS or Atom feeds you choose: local events, news sites, blogs, and Google News searches for any topic. No accounts or API keys.
3. **Memory.** Every item sent is remembered for 60 days, so you never get the same one twice, and the file never grows without limit. Items older than 14 days are ignored.
4. **Structured AI output.** Gemini answers in JSON that matches a [Pydantic](https://docs.pydantic.dev/) schema (days, quest steps, news). The script renders the Telegram HTML itself and escapes every value, so a stray `<` or `&` cannot break the message.
5. **Reliable delivery.** Long plans are split under Telegram's 4096-character limit. Gemini errors such as `503` are retried. Memory is saved only after the message has been delivered.

The message has this shape (content is illustrative):

> **Sunny weekend ahead ☀️**
>
> **🗓️ Weekend**
> - **Saturday** *(clear, 21°C)*: an outdoor hike reachable by public transport
> - **Sunday** *(rain)*: a free indoor activity in the city
>
> **🎯 Used couch under $100**
> - concrete steps for this weekend
>
> **📰 News**
> - linked events and news that match your quests, hobbies or free days

## Setup

### News and event sources

Set them in `data_sources` in `config.json`:

```json
"data_sources": {
  "feeds": [
    {"name": "Eventfinda Auckland", "url": "https://www.eventfinda.co.nz/feed/events/auckland/whatson/upcoming.rss"},
    {"name": "RNZ National", "url": "https://www.rnz.co.nz/rss/national.xml"}
  ],
  "news_searches": ["Auckland events this weekend", "junior developer jobs Auckland"],
  "news_language": "en-NZ",
  "news_country": "NZ"
}
```

- `feeds`: any RSS 2.0 or Atom feed (event listings, local news, blogs, job boards).
- `news_searches`: each query becomes a [Google News](https://news.google.com/) RSS search, so any topic works without finding a feed. `news_language` and `news_country` pick the edition.
- A feed that fails or returns invalid XML is skipped; the plan is still sent.
- With no feeds and no searches, the planner searches for events in your `user.location`.

### Option 1: run locally

```bash
cp .env.example .env                # add your Gemini key and Telegram bot credentials
cp config.example.json config.json  # describe your life
pip install -r requirements.txt
python planner.py --dry-run         # print the plan without sending or saving memory
python planner.py                   # send it to Telegram
```

| Flag | What it does |
| --- | --- |
| `--dry-run` | Print the plan. Nothing is sent and `memory.json` is not changed. |
| `--config PATH` | Use another profile file instead of `config.json`. |

Set `GEMINI_MODEL` (env) or `preferences.model` (config) to use another model. The default is `gemini-3.6-flash`.

### Option 2: run in the cloud with GitHub Actions

1. Fork or push this repository to your GitHub account.
2. In **Settings > Secrets and variables > Actions**, add these secrets:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
   - `GEMINI_API_KEY`
   - `CONFIG_JSON` (optional, recommended): the full contents of your `config.json`. Without it, the run uses `config.example.json`.
3. Optional: add a repository **variable** `GEMINI_MODEL` to change the model.
4. The planner runs every Thursday at 05:00 UTC. To run it now, open **Actions > AI Life Planner > Run workflow**.

## Development

```bash
pip install -r requirements-dev.txt
ruff check . && ruff format --check .
pytest
```

The tests mock every network call, so they need no API keys. CI runs lint and tests on Python 3.12 and 3.13 for every push.

## License

[MIT](LICENSE)
