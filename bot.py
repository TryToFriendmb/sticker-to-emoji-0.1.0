
import os
import re
import uuid
import logging

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, InputSticker
from aiogram.enums import StickerFormat, StickerType
from aiogram.webhook.aiohttp_server import (
    SimpleRequestHandler,
    setup_application
)

# ---------- SETTINGS ----------

TOKEN = os.getenv("BOT_TOKEN")
PORT = int(os.getenv("PORT", "10000"))
BASE_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", uuid.uuid4().hex)
WEBHOOK_PATH = "/telegram/webhook"

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=TOKEN)
dp = Dispatcher()


# ---------- HELPERS ----------

def get_pack_name(text):
    match = re.search(
        r"(?:https?://)?t\.me/addstickers/([A-Za-z0-9_]+)",
        text
    )
    return match.group(1) if match else None


def get_format(sticker):
    if sticker.is_video:
        return StickerFormat.VIDEO
    if sticker.is_animated:
        return StickerFormat.ANIMATED
    return StickerFormat.STATIC


def make_set_name(pack_name, username):
    prefix = re.sub(r"[^A-Za-z0-9]+", "_", pack_name)
    prefix = re.sub(r"_+", "_", prefix).strip("_")

    if not prefix or not prefix[0].isalpha():
        prefix = "Emoji_" + prefix

    unique = uuid.uuid4().hex[:6]
    suffix = f"_{unique}_by_{username}"

    prefix = prefix[:64 - len(suffix)].rstrip("_")

    return prefix + suffix


# ---------- COMMANDS ----------

@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "Привет! Я превращаю стикерпаки "
        "в Telegram Custom Emoji.\n\n"
        "Поддерживаются статические, "
        "анимированные и видео-стикеры.\n\n"
        "Отправь ссылку на стикерпак."
    )


@dp.message(F.text)
async def process_pack(message: Message):
    pack_name = get_pack_name(message.text)

    if not pack_name:
        await message.answer(
            "Отправь ссылку такого вида:\n"
            "https://t.me/addstickers/Название"
        )
        return

    status = await message.answer("Получаю стикерпак...")

    try:
        source = await bot.get_sticker_set(pack_name)
        stickers = source.stickers

        if not stickers:
            await status.edit_text("В наборе нет стикеров.")
            return

        total = len(stickers)
        selected = stickers[:200]
        skipped_limit = max(0, total - len(selected))

        static_count = 0
        animated_count = 0
        video_count = 0

        prepared = []

        await status.edit_text(
            f"Найдено стикеров: {total}\n"
            "Определяю форматы..."
        )

        for sticker in selected:
            sticker_format = get_format(sticker)

            if sticker_format == StickerFormat.STATIC:
                static_count += 1
            elif sticker_format == StickerFormat.ANIMATED:
                animated_count += 1
            elif sticker_format == StickerFormat.VIDEO:
                video_count += 1

            prepared.append(
                InputSticker(
                    sticker=sticker.file_id,
                    format=sticker_format,
                    emoji_list=[sticker.emoji or "🙂"]
                )
            )

        if not prepared:
            await status.edit_text("Не удалось подготовить стикеры.")
            return

        me = await bot.get_me()
        username = me.username

        if not username:
            await status.edit_text("У бота нет username.")
            return

        new_name = make_set_name(pack_name, username)
        title = (source.title[:57] + " Emoji")[:64]

        owner_id = message.from_user.id

        await status.edit_text(
            "Форматы определены!\n\n"
            f"Статические: {static_count}\n"
            f"Анимированные: {animated_count}\n"
            f"Видео: {video_count}\n\n"
            "Создаю Custom Emoji набор..."
        )

        # Создаём набор первыми 50 элементами
        await bot.create_new_sticker_set(
            user_id=owner_id,
            name=new_name,
            title=title,
            stickers=prepared[:50],
            sticker_type=StickerType.CUSTOM_EMOJI
        )

        added = min(50, len(prepared))
        failed = 0

        # Добавляем остальные элементы
        for index, sticker in enumerate(prepared[50:], start=51):
            try:
                await bot.add_sticker_to_set(
                    user_id=owner_id,
                    name=new_name,
                    sticker=sticker
                )
                added += 1

            except Exception:
                failed += 1
                logger.exception("Could not add sticker %s", index)

            if index % 10 == 0:
                await status.edit_text(
                    f"Создание emoji-пака...\n"
                    f"Добавлено: {added}/{len(prepared)}"
                )

        link = f"https://t.me/addemoji/{new_name}"

        result = (
            "Готово!\n\n"
            f"Всего в исходном паке: {total}\n"
            f"Статические: {static_count}\n"
            f"Анимированные: {animated_count}\n"
            f"Видео: {video_count}\n\n"
            f"Добавлено: {added}\n"
            f"Ошибок добавления: {failed}\n"
        )

        if skipped_limit:
            result += f"Не обработано из-за лимита: {skipped_limit}\n"

        result += f"\nТвой Custom Emoji пак:\n{link}"

        await status.edit_text(result)

    except Exception as error:
        logger.exception("Pack processing failed")

        await status.edit_text(
            "Ошибка обработки.\n\n"
            f"{str(error)[:700]}"
        )


# ---------- WEBHOOK ----------

async def health(request):
    return web.Response(text="Bot is running!")


async def on_startup(app):
    if not BASE_URL:
        raise RuntimeError("RENDER_EXTERNAL_URL is missing")

    await bot.set_webhook(
        url=f"{BASE_URL}{WEBHOOK_PATH}",
        secret_token=WEBHOOK_SECRET
    )

    logger.info("Webhook configured")


async def on_shutdown(app):
    await bot.session.close()


def main():
    app = web.Application()

    app.router.add_get("/", health)

    SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=WEBHOOK_SECRET
    ).register(app, path=WEBHOOK_PATH)

    setup_application(app, dp, bot=bot)

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_shutdown)

    web.run_app(
        app,
        host="0.0.0.0",
        port=PORT
    )


if __name__ == "__main__":
    main()
