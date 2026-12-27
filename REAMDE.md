# Sticker to Custom Emoji bot

Converts static stickers from a public Telegram sticker set into a Telegram custom-emoji set owned by the user who sends the link.

## Local / server setup

1. Install Python 3.12+.
2. Copy `.env.example` to `.env` and set `BOT_TOKEN` from @BotFather.
3. Install dependencies: `pip install -r requirements.txt`.
4. Run: `python bot.py`.

The bot currently converts static stickers only. Animated TGS and video WEBM are skipped rather than flattened or damaged. It processes at most 200 static stickers because Telegram custom-emoji sets have a 200-item limit.

The Telegram Bot API requires the bot to create the set for the interacting user's Telegram ID. The resulting set name ends with `_by_<bot_username>`.
