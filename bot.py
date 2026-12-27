import os
import re
import io
import uuid
import logging
from urllib.parse import urlparse

from aiohttp import web
from PIL import Image

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import (
    Message,
    BufferedInputFile,
    InputSticker
)
from aiogram.enums import StickerFormat, StickerType
from aiogram.webhook.aiohttp_server import (
    SimpleRequestHandler,
    setup_application
)

# ---------------- CONFIG ----------------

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


# ---------------- IMAGE CONVERSION ----------------

def convert_image(data: bytes) -> bytes:
    image = Image.open(io.BytesIO(data)).convert("RGBA")
    image.thumbnail((100, 100), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    x = (100 - image.width) // 2
    y = (100 - image.height) // 2
    canvas.alpha_composite(image, (x, y))

    output = io.BytesIO()
    canvas.save(output, format="PNG", optimize=True)
    return output.getvalue()


# ---------------- LINK PARSER ----------------

def get_pack_name(text: str):
    match = re.search(
        r"(?:https?://)?t\.me/addstickers/([A-Za-z0-9_]+)",
        text
    )
    return match.group(1) if match else None


# ---------------- BOT COMMANDS ----------------

@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "Привет! Я превращаю обычные стикерпаки "
        "в Telegram Custom Emoji.\n\n"
        "Отправь ссылку на стикерпак."
    )


@dp.message(F.text)
async def process_pack(message: Message):
    pack_name = get_pack_name(message.text)

    if not pack_name:
        await message.answer(
            "Не вижу ссылку на стикерпак.\n"
            "Пример: https://t.me/addstickers/Название"
        )
        return

    status = await message.answer("Получаю стикерпак...")

    try:
        sticker_set = await bot.get_sticker_set(pack_name)

        stickers = sticker_set.stickers

        if not stickers:
            await status.edit_text("В этом паке нет стикеров.")
            return

        if len(stickers) > 200:
            await status.edit_text(
                "В паке больше 200 стикеров. "
                "Telegram ограничивает emoji-паки 200 элементами."
            )
            return

        prepared = []

        await status.edit_text(
            f"Найдено стикеров: {len(stickers)}\n"
            "Начинаю обработку..."
        )

        for index, sticker in enumerate(stickers, start=1):

            # Первая версия поддерживает только статические стикеры
            if sticker.is_animated or sticker.is_video:
                continue

            file_info = await bot.get_file(sticker.file_id)

            if not file_info.file_path:
                continue

            downloaded = io.BytesIO()
            await bot.download_file(
                file_info.file_path,
                destination=downloaded
            )

            try:
                png_data = convert_image(downloaded.getvalue())
            except Exception:
                logger.exception("Image conversion failed")
                continue

            emoji = sticker.emoji or "🙂"

            prepared.append(
                InputSticker(
                    sticker=BufferedInputFile(
                        png_data,
                        filename=f"emoji_{index}.png"
                    ),
                    format=StickerFormat.STATIC,
                    emoji_list=[emoji]
                )
            )

            await status.edit_text(
                f"Обработано: {index}/{len(stickers)}"
            )

        if not prepared:
            await status.edit_text(
                "Не удалось подготовить статические стикеры."
            )
            return

        me = await bot.get_me()
        username = me.username

        if not username:
            await status.edit_text("Не удалось определить username бота.")
            return

        suffix = f"_by_{username}"
        unique = uuid.uuid4().hex[:6]

        prefix = re.sub(
            r"[^A-Za-z0-9_]",
            "_",
            pack_name
        ).strip("_")

        if not prefix or not prefix[0].isalpha():
            prefix = "Emoji_" + prefix

        available_length = 64 - len(suffix) - len(unique) - 1
        prefix = prefix[:available_length].rstrip("_")

        new_name = f"{prefix}_{unique}{suffix}"
        title = f"{sticker_set.title[:52]} Emoji"

        owner_id = message.from_user.id

        # Создаём набор первыми 50 эмодзи
        await bot.create_new_sticker_set(
            user_id=owner_id,
            name=new_name,
            title=title[:64],
            stickers=prepared[:50],
            sticker_type=StickerType.CUSTOM_EMOJI
        )

        # Добавляем оставшиеся эмодзи
        for index, sticker in enumerate(prepared[50:], start=51):
            await bot.add_sticker_to_set(
                user_id=owner_id,
                name=new_name,
                sticker=sticker
            )

            if index % 10 == 0:
                await status.edit_text(
                    f"Создание emoji-пака: {index}/{len(prepared)}"
                )

        link = f"https://t.me/addemoji/{new_name}"

        await status.edit_text(
            "Готово!\n\n"
            f"Исходных стикеров: {len(stickers)}\n"
            f"Добавлено эмодзи: {len(prepared)}\n\n"
            f"Твой новый Premium Emoji пак:\n{link}"
        )

    except Exception as error:
        logger.exception("Pack processing failed")
        await status.edit_text(
            "Произошла ошибка при обработке пака.\n"
            f"Причина: {str(error)[:700]}"
        )


# ---------------- WEBHOOK SERVER ----------------

async def health(request):
    return web.Response(text="Sticker to Emoji Bot is running!")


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
