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
    C[Reddit API<br/>top posts of the week] --> P
    M[(memory.json<br/>posts already sent)] <--> P
    P -- prompt + JSON schema --> G[Gemini]
    G -- structured Plan --> P
    P -- escaped HTML, split to 4096 chars --> T[Telegram]
```

1. **Life profile.** One `config.json` holds who and where you are, free days, hobbies, logistics (car, budget, diet), your current **quests** ("buy a used couch under $100") and the tone, language and length of the message.
2. **Live context.** A free, hyper-local forecast from [Open-Meteo](https://open-meteo.com/) and the week's top posts from the subreddits you choose, read through Reddit's official API with an app-only OAuth token.
3. **Memory.** Every post sent is remembered for 60 days, so you never get the same post twice, and the file never grows without limit.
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
> - linked Reddit posts that match your quests or hobbies

## Setup

### Reddit access (for the News section)

Reddit no longer serves anonymous requests: the public JSON returns `403` and RSS feeds return `429` with no quota. The planner therefore uses the official API with app-only OAuth, which needs no Reddit login.

1. Open <https://www.reddit.com/prefs/apps> and click **create another app**.
2. Choose **script**, give it any name, and use `http://localhost:8080` as the redirect URI.
3. Copy the ID under the app name to `REDDIT_CLIENT_ID` and the **secret** to `REDDIT_CLIENT_SECRET`.
4. Optional: set `REDDIT_USERNAME`, which Reddit asks for in the User-Agent.

Without these values the planner still runs: it skips community posts and the plan has no News section.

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
   - `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET` (optional, for the News section)
   - `CONFIG_JSON` (optional, recommended): the full contents of your `config.json`. Without it, the run uses `config.example.json`.
3. Optional: add repository **variables** `GEMINI_MODEL` (to change the model) and `REDDIT_USERNAME`.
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
