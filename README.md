# BA reward flight alerts

Watches for British Airways reward seats on the routes you choose and sends you an alert (phone push, Telegram or email) the moment new seats appear, including the new dates BA releases each day at the 355-day mark.

## How it works

BA has no public API for reward availability. This app reads [seats.aero](https://seats.aero), which tracks BA-operated flights through the American AAdvantage and Qantas programmes. BA releases the same saver seats to these partners, so this closely tracks what you can book with Avios. It is not a perfect mirror: BA sometimes holds extra seats back for its own members, so occasionally BA.com shows seats that this app doesn't.

Each check, the app compares what's open now with what it saw last time and alerts you only to seats that are **new** (or where more seats opened up). The very first run just records the current picture, so you aren't flooded.

## Setup (about 15 minutes)

1. **Get a seats.aero Pro key.** Subscribe to Pro on seats.aero, then go to Settings > API and generate a key. It allows 1,000 calls a day for personal use.
2. **Choose how to be alerted** (any or all):
   - **ntfy (easiest phone push, free):** install the ntfy app (iOS/Android), subscribe to a hard-to-guess topic such as `ba-alerts-7f3k9q2`, and set `NTFY_TOPIC_URL=https://ntfy.sh/ba-alerts-7f3k9q2`.
   - **Telegram:** create a bot with @BotFather, then set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
   - **Email:** set `SMTP_HOST`, `SMTP_PORT` (587), `SMTP_USER`, `SMTP_PASSWORD` (for Gmail, an app password) and `ALERT_EMAIL_TO`.
   - List the ones you use in `notifiers` in `config.toml`.
3. **Edit `config.toml`** with your routes (see below).

### Run it on GitHub (no computer needs to stay on)

Put this folder in a private GitHub repository, add the key and alert settings under Settings > Secrets and variables > Actions, and the included workflow checks every 15 minutes. Use "Run workflow" on the Actions tab to try it straight away; tick "Only send a test alert to your phone" to check notifications reach you. The ntfy topic is set in the workflow file (the repo is private); a `NTFY_TOPIC_URL` secret overrides it.

### Or run it on your own computer

Requires Python 3.11 or newer, nothing else to install.

```bash
export SEATS_AERO_API_KEY=...
export NTFY_TOPIC_URL=https://ntfy.sh/your-topic
python3 ba_alerts.py --test-alert   # check alerts reach you
python3 ba_alerts.py --dry-run      # see what's open now, sends nothing
python3 ba_alerts.py --loop 15      # keep checking every 15 minutes
```

## Filtering by route or destination

Every `[[watch]]` block in `config.toml` is one filter. You only get alerts that match a watch.

```toml
[[watch]]
name = "Japan in business"
destinations = ["JAPAN"]        # a group, or airports like ["HND", "NRT"]
cabins = ["business", "first"]
end_date = "release"            # up to BA's booking horizon: catches new releases
min_seats = 2                   # need 2 seats together
both_directions = true          # also watch the way home

[[watch]]
name = "Barbados at half term"
origins = ["LGW"]               # leave out for any London airport
destinations = ["BGI"]
cabins = ["premium", "business"]
start_date = "2027-10-22"
end_date = "2027-10-31"
weekdays = ["fri", "sat"]       # optional
```

- **origins**: airports or groups. Defaults to `LON` (Heathrow, Gatwick, City).
- **destinations**: airports or groups. Built-in groups: `LON`, `NYC`, `TYO`. Add your own under `[settings.groups]`, e.g. `CARIBBEAN = ["BGI", "ANU", "UVF"]`.
- **cabins**: `economy`, `premium`, `business`, `first`.
- **start_date / end_date**: `"today"`, `"2027-06-01"`, `"+30"` (30 days from now) or `"release"`.

## API budget

Each watch costs one call per check (two with `both_directions`). Checking every 15 minutes is 96 checks a day, so up to about 10 one-way watches fit in the 1,000-call daily limit. Group several destinations in one watch to save calls.

## Tests

```bash
python3 -m unittest discover -s tests
```
