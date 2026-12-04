# advent-bot

A Discord bot that runs a personal advent calendar. From 1 to 24 December, each
receiver gets a closed "door" every day, by DM or in a server channel, with a button
to open it. Opening it reveals the content you prepared for that day: images, a link
and/or a text. The admin is told when a door is opened and is reminded about days that
have no content yet.

Every receiver has their own content for each day and their own delivery time.

> The bot's messages to users are in **French**. Commands and options are in English.
> To translate, edit the strings in `advent_bot/bot.py`.

## How it works

- **Daily doors:** on December N (UTC date), at each receiver's delivery time (UTC), the
  bot sends door N, with the image `images/doors/day-NN.png` if it exists. If the bot was
  offline at that time, the door is sent as soon as it is back, as long as it is still the
  same day; doors of missed days are not caught up, but `/day send` sends any door.
- **Opening:** only the receiver can open their door. The content is read when the door
  is opened, so you can still fill in a day after its door was sent.
- **Admin channel:** door openings (in DMs), failed deliveries, empty doors and receivers
  changing their time are posted there. Every day, it also lists the days that will be
  delivered within a week and still have no content.
- **Import from threads:** instead of setting each day by hand, you can collect images in
  a channel with one thread per day ("Jour 3", "24 - Noël"…) and import them all at once.

## Setup

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

1. **Create the bot** at <https://discord.com/developers/applications>: create an
   application, then on the *Bot* page copy the token and enable **Message Content
   Intent** (needed by `/day import` to see other people's attachments).
2. **Invite it** (OAuth2 → URL Generator, scopes `bot` and `applications.commands`) with
   the permissions *View Channels*, *Send Messages*, *Attach Files* and *Read Message
   History*, to:
   - your **admin server**, which holds the notification channel and the admin commands;
   - a server shared with each receiver. Discord bots can only DM people they share a
     server with, and receivers must allow DMs from that server's members.
3. **Configure:** `cp .env.example .env` and fill it in (see below).
4. **Door images (optional):** put `day-01.png` … `day-24.png` in `images/doors/`. Without
   them, doors are sent as text with the button. `prompts.example.yaml` is a template for
   generating a consistent series with an image model.
5. **Run:** `uv sync`, then `uv run --env-file .env python -m advent_bot.bot`.

### Configuration (`.env`)

| Variable | Meaning |
|---|---|
| `DISCORD_TOKEN` | bot token |
| `ADMIN_USER_ID` | the only user allowed to run admin commands |
| `ADMIN_GUILD_ID` | admin server; admin commands are only registered there |
| `ADMIN_CHANNEL_ID` | channel for notifications and reminders |
| `DEFAULT_SEND_TIME` | default delivery time for new receivers, `HH:MM` UTC (default `15:00`) |
| `REMINDER_TIME` | time of the daily missing-content reminder, UTC (default `15:00`) |
| `DATA_DIR` | SQLite database and downloaded images (default `data`) |
| `DOORS_DIR` | door images (default `images/doors`) |
| `IMPORT_CHANNEL_ID` | default channel for `/day import` (optional) |
| `IMPORT_SKIP_THREAD_IDS` | comma-separated thread IDs that `/day import` ignores (optional) |

Find IDs by enabling *Developer Mode* in Discord's settings, then right-click → *Copy ID*.

## Commands

**Admin** (admin server only; hidden from members without the Administrator permission,
and refused for anyone but `ADMIN_USER_ID`):

| Command | What it does |
|---|---|
| `/receiver add user [time] [channel]` | add a receiver (@mention or ID), optionally with a delivery time and a channel |
| `/receiver channel receiver [channel]` | deliver this receiver's doors in a server channel with a ping (link, #mention or ID); leave `channel` empty to go back to DMs |
| `/receiver time receiver time` | change a receiver's delivery time (`HH:MM` UTC) |
| `/receiver list`, `/receiver remove receiver` | list or remove receivers |
| `/day set receiver day [image] [url] [text] [replace_images]` | set a day's content. Fields left out keep their value; an image is *added* to the day's images, and `replace_images:True` removes the existing ones first |
| `/day import [receiver] [channel]` | import the images of every thread of a channel (default: `IMPORT_CHANNEL_ID`), one thread per day: the day is the first number 1–24 in the thread name. Takes attachments, images posted as links and forwarded messages. `receiver` can be left out when there is only one. Safe to rerun: only new images are added |
| `/day preview receiver day` | show a day's content privately |
| `/day send receiver day` | send a door right now (to test, or to resend) |
| `/day clear receiver day` | empty a day |
| `/status` | grid of filled-in days and sent/opened doors per receiver |

**Receivers** (anywhere, including DMs with the bot): `/mytime [HH:MM]` shows or changes
their own delivery time (UTC). The admin channel is told about changes.

## Deployment

Any machine that stays online works. With systemd:

```ini
# /etc/systemd/system/advent-bot.service
[Unit]
Description=Discord advent calendar bot
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/path/to/advent-bot
ExecStart=/usr/local/bin/uv run --frozen --no-dev --env-file .env python -m advent_bot.bot
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Then `systemctl enable --now advent-bot`. Run a single instance: two instances would
both deliver every door.

## Development

```sh
uv run ruff check && uv run ruff format --check && uv run pyright && uv run pytest
```

The scheduling and storage logic lives in `advent_bot/store.py` (plain SQLite, no
Discord), which is what the tests cover. The Discord side is `advent_bot/bot.py`.

## License

[MIT](LICENSE)
