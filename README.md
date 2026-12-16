# Push-up Challenge Bot

A live scoreboard in your Discord channel. Log push-ups with buttons; the leaderboard updates in place.

## 1. Create the bot (5 min)
1. Go to https://discord.com/developers/applications and click **New Application**.
2. **Bot** tab → **Reset Token** → copy the token.
3. **OAuth2 → URL Generator**: tick `bot` + `applications.commands`. Under bot permissions, tick
  *Send Messages*, *Embed Links* and *Read Message History*.
   Open the generated URL and add the bot to your server.

## 2. Run it
```bash
cp .env.example .env        # paste your token into .env
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python bot.py
```
Tip: put your server ID in `GUILD_ID` so the slash commands show up right away
(right-click the server icon → Copy Server ID, with Developer Mode on).
Set `CHALLENGE_TIMEZONE` in `.env` to the challenge's IANA timezone, for example
`CHALLENGE_TIMEZONE=America/New_York`. It defaults to `UTC`, so the host machine's timezone
does not affect when challenge days change.

## 3. Use it
- `/pushups setup title:"January Challenge" days:30 start:2027-01-05`: starts the challenge and posts the
  scoreboard in the current channel. All options are optional: the default is 30 days starting today. Running it
  again replaces the previous scoreboard and keeps the settings you leave out.
- Buttons: **+10 / +25 / +50 / Custom…** to log · **🎯 Goals · My stats · Undo**
- `/pushups log amount:40` · `/pushups stats @friend` · `/pushups reset confirm:True` (deletes the challenge, logs, goals, and scoreboard)

### Goals (personal)
Everyone sets and edits their own **daily**, **weekly** and **total** goals with the 🎯 Goals button,
or with `/pushups goal daily:50 weekly:300 total:1500`. Set any of them to 0 to clear it. All three are optional.
Weeks count from the challenge start date (days 1–7, 8–14, …), so a 30-day challenge has 4 full weeks plus 2 days.
The bot gives a public shout-out when someone hits one of their goals.

### Scoreboard
Shows the challenge day (e.g. "Day 12 of 30"), days left, the group total, and each person's total, progress
toward their goals, and how many days they've hit their daily goal. Everyone who has logged during the challenge
or opened/saved goals is listed, including people with zero push-ups. The top three are separated from the rest;
large scoreboards continue in additional messages. Each update posts a new scoreboard and deletes the previous one.
Logging opens on day 1 and closes after the last day.
At the end the bot posts the final standings in the channel.

Challenge days and logging follow `CHALLENGE_TIMEZONE`. The scoreboard's button state refreshes
within about one minute after midnight in that timezone.

## Keeping it online
The bot only works while `bot.py` is running. Options: leave it running on a PC that's always on,
use a Raspberry Pi, or use a cheap host (e.g. a small VPS, Railway or fly.io).
