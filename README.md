# 🧠 AI Life Planner

[![CI](https://github.com/jorgeafonsoblandez/ai-life-planner/actions/workflows/ci.yml/badge.svg)](https://github.com/jorgeafonsoblandez/ai-life-planner/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Your own proactive AI life planner. Instead of waiting for you to ask, it reads your life profile (hobbies, free days, goals), checks the forecast for your exact free days and fresh local events and news, and sends a plan to your Telegram two days before your free days start. One run can plan for a whole household, each person on their own days and in their own chat.

## How it works

```mermaid
flowchart LR
    A[config.json<br/>one or more profiles] --> P[planner.py]
    B[Open-Meteo<br/>forecast for the free days] --> P
    C[RSS / Atom feeds<br/>events, news, searches] --> P
    M[(memory.json<br/>per profile: items sent,<br/>last plan, past suggestions)] <--> P
    P -- prompt + JSON schema --> G[Gemini<br/>model fallback chain]
    G -- structured Plan --> P
    P -- escaped HTML, split to 4096 chars --> T[Telegram]
```

1. **Life profiles.** A `config.json` holds one profile, or a list of them: who and where each person is, their free days, hobbies, logistics (car, budget, diet), current **quests** ("buy a used couch under $100"), free-form notes, and the tone, language and length of the message.
2. **Right days, right time.** The planner runs every day. For each profile it finds the next block of free days (Saturday and Sunday, or Thursday and Friday, or any other set) and sends the plan `send_days_before` days ahead, once per block. A run that GitHub delays or drops is caught up by the next one, and a plan is never sent twice.
3. **Live context.** The [Open-Meteo](https://open-meteo.com/) forecast for those exact dates, in the location's time zone: conditions in words, temperatures, rain chance, wind, UV, sunrise and sunset. Plus new items from the RSS or Atom feeds you choose: local events, news sites, blogs, and Google News searches for any topic. No accounts or API keys.
4. **Memory.** Per profile: every feed item sent is remembered for 60 days, so you never see one twice, and the last four plans are remembered, so the suggestions change from week to week.
5. **Structured AI output.** Gemini answers in JSON that matches a [Pydantic](https://docs.pydantic.dev/) schema (one entry per free day with a cost and, for events, the link; quest steps; news). The script renders the Telegram HTML itself and escapes every value, so a stray `<` or `&` cannot break the message.
6. **It always arrives.** When a model is overloaded (`503`), the next model in the chain is tried. If every model is down, the run waits for the next day; on the last day before your free days it sends a basic plan from the forecast and the feeds instead of nothing. Telegram rate limits and outages are retried, long plans are split under the 4096-character limit, and memory is saved only after delivery.

## Sample output

A real run on 19 Dec 2026 with [`config.example.json`](config.example.json) (Auckland, no car, $50 budget, free on Saturday and Sunday): live Open-Meteo forecast, live Eventfinda, RNZ and Google News feeds, and `gemini-3.8-flash`. This is the Telegram message as `--dry-run` printed it:

> **Your rainy Auckland weekend game plan: cheap laughs, indoor arts, and quest progress 🌧️🎭**
>
> **🗓️ Free days**\
> \- **Saturday 19 Dec** *(Light drizzle (90% rain), 24.8°C, very high UV (9.1).)*: [Head indoors to Ponsonby on the InnerLink bus for live laughs at The $10 Comedy Show.](https://www.eventfinda.co.nz/2026/the-10-comedy-show/auckland/ponsonby) (~$10)\
> \- **Sunday 20 Dec** *(Light drizzle (72% rain), 21.2°C, breezy (25 km/h), high UV (8.1).)*: Stay out of the damp weather and explore the free exhibitions at Auckland Art Gallery Toi o Tāmaki in the CBD. (Free)
>
> **🎯 Buy used couch under $100**\
> \- Set a Trade Me alert for couches with a max price of $100 located in Central Auckland.\
> \- Check the Salvation Army Family Store on New North Road for walk-in bargains.\
> \- Browse Facebook Marketplace with a 5km radius filter to minimize transit hurdles.
>
> **🎯 Find junior developer job**\
> \- Filter Seek NZ and Trade Me Jobs for junior or graduate developer positions in Auckland.\
> \- Join the NZ Tech Slack community and introduce yourself in the hiring channel.\
> \- Polish your GitHub README files on top personal projects to show clean code.
>
> **🎯 Find house to rent**\
> \- Enable instant notifications on Trade Me Property for rentals near OuterLink bus routes.\
> \- Review listings on Realestate.co.nz filtering within your weekly budget.\
> \- Post an ISO flatmate ad on Auckland Flatmates Wanted Facebook groups.
>
> **📰 News**\
> \- [New Zealand cybersecurity breaches: Tracking the hacks](https://www.rnz.co.nz/news/business/3233072/new-zealand-cybersecurity-breaches-tracking-the-hacks): Essential industry reading for your junior developer job quest and tech knowledge.\
> \- 5 Auckland walks that feel like a holiday cool down - OurAuckland: Great trail inspiration for your hiking hobby once the wet weather clears.\
> \- 10 Of The Best Things To Do In Auckland This Weekend - Urban List: Curated ideas for low-cost indoor entertainment across the city.
>
> *Have a fantastic, restful weekend around Auckland! 🚀*

(The last two news items link to long Google News URLs, left out here.) Both days are drizzly, so both suggestions are indoors. Saturday is a real $10 event from the Eventfinda feed, linked, reached by bus, and within the budget.

When every model was failing, the same run sent this basic plan instead:

```text
Gemini was unavailable, so here is the basic outlook.

🗓️ Free days
- Saturday 19 Dec (light drizzle, 16-25°C): Tech events
- Sunday 20 Dec (light drizzle, 16-21°C): Live music

📰 News
- Christmas Party: Eventfinda Auckland
- Ultimate Rage 42: Eventfinda Auckland
- Up My Xmas Tree: Eventfinda Auckland

Full plan next time.
```

## Setup

### Make your profile by describing yourself

No form to fill in. Say who you are in a few sentences and the setup writes the profile:

```bash
python setup_profile.py
```

```text
Describe yourself in a few sentences: where you live, your free days, hobbies, current goals,
how you get around and your budget. Finish with an empty line.

I'm Sam, I live in Takapuna on Auckland's North Shore. I work weekends so my days off are Tuesday and
Wednesday. I love swimming, paddleboarding and coastal walks, and indoors I like board game cafes and
pottery classes. I'm vegetarian. I don't drive, I take the bus or ferry. Keep it under 80 dollars. Right
now I'm trying to find a part-time marketing job and want to make some friends since I just moved here.

Name:        Sam
Location:    Takapuna, Auckland, New Zealand  (found: Takapuna, Auckland, New Zealand, Pacific/Auckland)
Free days:   Tuesday, Wednesday  (plan arrives 2 days before)
Outdoors:    Swimming, Paddleboarding, Coastal walks
Social:      Board game cafes, Pottery classes
Quests:      Find a part-time marketing job.
             Make new friends in Auckland after moving here.
Getting around: Bus or ferry
Budget:      Under $80 NZD
Searches:    Takapuna Auckland events; Auckland paddleboarding coastal walks events; Auckland board game cafes pottery workshops; Auckland part-time marketing jobs; Auckland social meetups make friends
Feeds:       -
Telegram:    TELEGRAM_CHAT_ID default
Guessed:     Assumed currency is NZD based on location.
             Defaulted language to English.
             Defaulted tone to friendly, concise and actionable with emojis.
             Defaulted message length to at most 3 bullet points per section.

Save to config.json? [Y/n]
```

(A real run, with a made-up person.) Gemini turns the description into a profile and lists what it had to
guess. [Open-Meteo](https://open-meteo.com/en/docs/geocoding-api) finds the coordinates and time zone. Any feed it
suggests is downloaded and dropped if it does not work. If `TELEGRAM_BOT_TOKEN` is set, it picks up the chat
from the last message sent to your bot, so every person gets their own chat. A second person is added to the
same `config.json`, and at the end it offers to store the file as the `CONFIG_JSON` GitHub secret (it uses
the [GitHub CLI](https://cli.github.com)).

Change a profile in the same way when life changes:

```bash
python setup_profile.py --update sam "got the marketing job; now I want to learn to surf"
```

Everything not mentioned stays as it was. Add `--upload` to update the GitHub secret straight away.

| Flag | What it does |
| --- | --- |
| `--about TEXT`, `--about-file FILE` | Give the description without being asked |
| `--update PROFILE CHANGE` | Change an existing profile in plain words |
| `--upload` | Store the profiles as the `CONFIG_JSON` secret (`--repo OWNER/NAME` for another repository) |
| `--no-telegram` | Do not look for the Telegram chat |
| `--yes` | Save without asking |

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
pip install -r requirements.txt
python setup_profile.py             # describe yourself; writes config.json
python planner.py --dry-run         # print the plan without sending or saving memory
python planner.py                   # send it to Telegram
```

| Flag | What it does |
| --- | --- |
| `--dry-run` | Plan every profile now and print it. Nothing is sent and `memory.json` is not changed. |
| `--force` | Plan and send now, even if the free days are not close yet or were already planned. |
| `--profile NAME` | Only this profile (its `id`, or `user.name`). |
| `--config PATH` | Use another profile file instead of `config.json`. Repeat it for several files. |

Without flags it sends only the profiles that are due, so it is safe to run as often as you like.

### Profile options

| Key | Meaning |
| --- | --- |
| `schedule.free_days` | Day names, e.g. `["Saturday", "Sunday"]` or `["Thursday", "Friday"]` |
| `schedule.send_days_before` | How many days ahead the plan arrives. Default `2` |
| `telegram.chat_id` | This person's chat. Empty: the `TELEGRAM_CHAT_ID` setting |
| `user.timezone` | IANA name such as `Pacific/Auckland`. Empty: taken from the forecast location |
| `notes` | Anything else the planner should know, in plain words |
| `preferences.model` | Model to try first |
| `preferences.fallback_models` | Models to try next, in order. Default `gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-3.5-flash`, `gemini-2.5-flash` |

For a household, put the profiles in a list: `[ {...jorge...}, {...emma...} ]`. Each one keeps its own memory.
To find a chat id, message your bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and read `message.chat.id`.

### Option 2: run in the cloud with GitHub Actions

1. Fork or push this repository to your GitHub account.
2. In **Settings > Secrets and variables > Actions**, add these secrets:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
   - `GEMINI_API_KEY`
   - `CONFIG_JSON` (optional, recommended): the full contents of your `config.json`, one profile or a list. Without it, the run uses `config.example.json`.
3. Optional: add a repository **variable** `GEMINI_MODEL` to change the first model tried.
4. The workflow runs every day and sends each plan once, when it is due. Each run's page shows the plans it made.
5. To try it, open **Actions > AI Life Planner > Run workflow**. `dry_run` is on by default: the plans appear on the run page and nothing is sent. Turn on `force` and off `dry_run` to send one now.

GitHub's own schedule is often hours late, and it is switched off in public repositories after 60 days without a commit. So the main clock is a [cron-dispatch](https://github.com/jorgeafonsoblandez/cron-dispatch) Cloudflare Worker with this target, and the workflow's `schedule` is only a once-a-day backup:

```jsonc
{ "repo": "you/ai-life-planner", "workflow": "planner_cron.yml", "inputs": { "dry_run": false } }
```

## Development

```bash
pip install -r requirements-dev.txt
ruff check . && ruff format --check .
pytest
```

The tests mock every network call, so they need no API keys. One test builds the real Gemini request schema offline, so a schema Gemini would reject fails CI instead of a scheduled run. CI runs lint and tests on Python 3.12 and 3.13 for every push.

## License

[MIT](LICENSE)
