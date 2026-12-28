# soul-search

A Telegram bot for finding music on [Soulseek](https://www.slsknet.org/).
Search for a track or download a whole album as a ZIP.

## Using the bot

Send a message like `Portishead - Roads` to search for a track.
For an album, send `/album Portishead - Dummy`.

You can filter results by audio format or set a preferred format in `/settings`.
Send `/help` for a reminder of the search syntax.

## Running with Docker Compose

The [Compose file](compose.yaml) runs the bot, [slskd](https://github.com/slskd/slskd)
and a local Telegram Bot API server on the host network.

Create these files in the repository root, with one `KEY=value` per line.

| File | Settings |
| --- | --- |
| `.env` | `APP_UID` and `APP_GID` from `id -u` and `id -g` |
| `api.env` | `SLSKD_API_KEY`, shared by slskd and the bot |
| `slskd.env` | `SLSKD_SLSK_USERNAME` and `SLSKD_SLSK_PASSWORD` for Soulseek |
| `telegram-api.env` | `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` from [my.telegram.org](https://my.telegram.org) |
| `bot.env` | `TELEGRAM_BOT_TOKEN` from [@BotFather](https://t.me/BotFather), `TELEGRAM_USER_ID` and `TELEGRAM_LOCAL_API_URL=http://127.0.0.1:8083` |

`TELEGRAM_USER_ID` identifies the admin who can run `/reconnect`.
Other users can still search and download music.

Create the data directories as the user specified in `.env`, then start the services.

```sh
mkdir -p data/downloads data/mtproto data/slskd data/telegram-api
docker compose up -d --build
```

## Tests

From the repository root, run the following in a Python virtual environment.

```sh
python -m pip install -r requirements.txt
PYTHONPATH=src python -m unittest discover -s tests
```

## License

[MIT](LICENSE)
