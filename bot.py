 import asyncio
import io
import logging
import os
import re
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, BufferedInputFile, InputSticker
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from dotenv import load_dotenv
from PIL import Image, ImageOps

load_dotenv("bot.env")
TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing. Put it in the .env file.")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("sticker-to-emoji")
bot = Bot(TOKEN)
dp = Dispatcher()

PACK_RE = re.compile(r"(?:https?://)?t\.me/addstickers/([A-Za-z0-9_]+)", re.I)
MAX_EMOJI = 200
BATCH_SIZE = 50


def make_static_emoji(data: bytes) -> bytes:
    """Convert a static sticker image into a transparent 100x100 PNG."""
    with Image.open(io.BytesIO(data)) as source:
        image = source.convert("RGBA")
        image.thumbnail((100, 100), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
        x = (100 - image.width) // 2
        y = (100 - image.height) // 2
        canvas.alpha_composite(image, (x, y))
        out = io.BytesIO()
        canvas.save(out, format="PNG", optimize=True)
        result = out.getvalue()
        if len(result) > 512 * 1024:
            raise ValueError("Converted emoji image exceeds Telegram's upload limit")
        return result


def safe_pack_name(source_name: str, user_id: int, bot_username: str) -> str:
    base = re.sub(r"[^a-zA-Z0-9_]+", "_", source_name).strip("_").lower()
    suffix = f"_u{user_id}_by_{bot_username.lower()}"
    base = base[: max(1, 64 - len(suffix))].strip("_") or "converted"
    if base[0].isdigit():
        base = "p_" + base
        base = base[: max(1, 64 - len(suffix))]
    return base + suffix


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "Пришли ссылку на обычный Telegram-стикерпак вида:\n"
        "https://t.me/addstickers/PackName\n\n"
        "Пока конвертирую статические стикеры. Анимированные TGS и видео WEBM "
        "пока пропускаю, чтобы не портить их качество и анимацию."
    )


@dp.message(F.text)
async def convert_pack(message: Message):
    match = PACK_RE.search(message.text.strip())
    if not match:
        await message.answer("Не вижу ссылку addstickers. Пришли ссылку на обычный стикерпак.")
        return

    source_name = match.group(1)
    status = await message.answer("Получаю стикерпак…")

    try:
        source_set = await bot.get_sticker_set(source_name)
        static_stickers = [s for s in source_set.stickers if not s.is_animated and not s.is_video]
        if not static_stickers:
            await status.edit_text("В этом паке нет статических стикеров. Анимированные TGS/WEBM пока не поддерживаются.")
            return

        selected = static_stickers[:MAX_EMOJI]
        if len(static_stickers) > MAX_EMOJI:
            await status.edit_text(f"В паке больше {MAX_EMOJI} статических стикеров. Возьму первые {MAX_EMOJI}.")

        me = await bot.get_me()
        if not me.username:
            await status.edit_text("Не удалось определить username бота. Проверь настройки бота в BotFather.")
            return

        pack_name = safe_pack_name(source_name, message.from_user.id, me.username)
        title = (source_set.title + " · Emoji")[:64]
        input_stickers = []
        skipped = 0

        for index, sticker in enumerate(selected, start=1):
            try:
                tg_file = await bot.get_file(sticker.file_id)
                if not tg_file.file_path:
                    skipped += 1
                    continue
                raw = io.BytesIO()
                await bot.download_file(tg_file.file_path, destination=raw)
                png = make_static_emoji(raw.getvalue())
                input_stickers.append(
                    InputSticker(
                        sticker=BufferedInputFile(png, filename=f"emoji_{index}.png"),
                        emoji_list=[sticker.emoji or "🙂"],
                        format="static",
                    )
                )
            except Exception as exc:
                log.warning("Skipping sticker %s: %s", index, exc)
                skipped += 1

        if not input_stickers:
            await status.edit_text("Не получилось подготовить ни одного статического стикера.")
            return

        await status.edit_text(f"Подготовлено эмодзи: {len(input_stickers)}. Создаю набор…")
        first_batch = input_stickers[:BATCH_SIZE]
        await bot.create_new_sticker_set(
            user_id=message.from_user.id,
            name=pack_name,
            title=title,
            stickers=first_batch,
            sticker_type="custom_emoji",
            needs_repainting=False,
        )

        added = len(first_batch)
        for item in input_stickers[BATCH_SIZE:]:
            await bot.add_sticker_to_set(
                user_id=message.from_user.id,
                name=pack_name,
                sticker=item,
            )
            added += 1

        link = f"https://t.me/addemoji/{pack_name}"
        await status.edit_text(
            f"Готово! Создал набор из {added} пользовательских эмодзи.\n\n"
            f"{link}\n\n"
            f"Пропущено стикеров: {skipped}.\n"
            "Для использования пользовательских эмодзи в сообщениях обычно требуется Telegram Premium."
        )

    except TelegramBadRequest as exc:
        log.exception("Telegram API error")
        await status.edit_text(
            "Telegram отклонил создание набора. Возможные причины: такое имя уже занято, "
            "ограничение аккаунта/пакета или неподходящий исходный стикер.\n\n"
            f"Ответ Telegram: {str(exc)[:700]}"
        )
    except TelegramNetworkError:
        await status.edit_text("Проблема с соединением с Telegram. Попробуй ещё раз чуть позже.")
    except Exception as exc:
        log.exception("Unexpected error")
        await status.edit_text(f"Неожиданная ошибка: {str(exc)[:500]}")


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
