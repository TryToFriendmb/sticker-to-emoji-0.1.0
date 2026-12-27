import os
import re
import io
import uuid
import gzip
import json
import asyncio
import logging
import tempfile
from pathlib import Path

from aiohttp import web
from PIL import Image

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message, InputSticker, BufferedInputFile
from aiogram.enums import StickerFormat, StickerType
from aiogram.exceptions import TelegramRetryAfter
from aiogram.webhook.aiohttp_server import (
    SimpleRequestHandler,
    setup_application
)

TOKEN = os.getenv("BOT_TOKEN")
PORT = int(os.getenv("PORT", "10000"))
BASE_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
WEBHOOK_PATH = "/telegram/webhook"

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")

if not WEBHOOK_SECRET:
    raise RuntimeError("WEBHOOK_SECRET is missing")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=TOKEN)
dp = Dispatcher(storage=MemoryStorage())


class PackStates(StatesGroup):
    waiting_title = State()
    waiting_link = State()


user_locks = {}


def get_pack_name(text):
    match = re.search(
        r"(?:https?://)?t\.me/addstickers/([A-Za-z0-9_]+)",
        text
    )
    return match.group(1) if match else None


def make_set_name(title, username):
    prefix = re.sub(r"[^A-Za-z0-9]+", "_", title)
    prefix = re.sub(r"_+", "_", prefix).strip("_")

    if not prefix or not prefix[0].isalpha():
        prefix = "Emoji_" + prefix

    suffix = f"_{uuid.uuid4().hex[:8]}_by_{username}"
    return prefix[:64 - len(suffix)].rstrip("_") + suffix


def convert_static(data):
    image = Image.open(io.BytesIO(data)).convert("RGBA")
    image.thumbnail((100, 100), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    x = (100 - image.width) // 2
    y = (100 - image.height) // 2
    canvas.alpha_composite(image, (x, y))

    output = io.BytesIO()
    canvas.save(output, "WEBP", lossless=True, method=6)
    return output.getvalue()


def validate_tgs(data):
    if len(data) > 64 * 1024:
        raise ValueError("TGS больше 64 КБ")

    if not data.startswith(b"\x1f\x8b"):
        raise ValueError("Файл не является корректным TGS")

    try:
        animation = json.loads(gzip.decompress(data))
    except Exception as exc:
        raise ValueError("Повреждённый TGS-файл") from exc

    width = animation.get("w")
    height = animation.get("h")
    fps = animation.get("fr", 0)

    if width != 512 or height != 512:
        raise ValueError("Неверный размер холста TGS")

    if fps <= 0:
        raise ValueError("Некорректная частота кадров TGS")

    duration = (
        animation.get("op", 0) - animation.get("ip", 0)
    ) / fps

    if duration > 3:
        raise ValueError("TGS длиннее 3 секунд")

    return data


async def convert_video(data):
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "source.webm"
        output = Path(directory) / "emoji.webm"
        source.write_bytes(data)

        command = [
            "ffmpeg", "-y",
            "-i", str(source),
            "-t", "3",
            "-an",
            "-vf",
            "scale=100:100:force_original_aspect_ratio=decrease,"
            "pad=100:100:(ow-iw)/2:(oh-ih)/2:color=black@0,"
            "fps=30,format=yuva420p",
            "-c:v", "libvpx-vp9",
            "-deadline", "good",
            "-cpu-used", "5",
            "-b:v", "0",
            "-crf", "35",
            "-auto-alt-ref", "0",
            "-metadata:s:v:0", "alpha_mode=1",
            str(output)
        ]

        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )

        _, stderr = await process.communicate()

        if process.returncode != 0 or not output.exists():
            raise ValueError(
                "Ошибка FFmpeg: "
                + stderr.decode(errors="ignore")[-300:]
            )

        result = output.read_bytes()

        if len(result) > 256 * 1024:
            raise ValueError("WEBM после сжатия больше 256 КБ")

        return result


async def prepare_sticker(sticker):
    file_info = await bot.get_file(sticker.file_id)

    if not file_info.file_path:
        raise ValueError("Telegram не вернул путь к файлу")

    downloaded = io.BytesIO()
    await bot.download_file(
        file_info.file_path,
        destination=downloaded
    )

    data = downloaded.getvalue()
    emoji = sticker.emoji or "🙂"

    if sticker.is_video:
        converted = await convert_video(data)
        return InputSticker(
            sticker=BufferedInputFile(
                converted, filename="emoji.webm"
            ),
            format=StickerFormat.VIDEO,
            emoji_list=[emoji]
        ), "video"

    if sticker.is_animated:
        converted = validate_tgs(data)
        return InputSticker(
            sticker=BufferedInputFile(
                converted, filename="emoji.tgs"
            ),
            format=StickerFormat.ANIMATED,
            emoji_list=[emoji]
        ), "animated"

    converted = convert_static(data)
    return InputSticker(
        sticker=BufferedInputFile(
            converted, filename="emoji.webp"
        ),
        format=StickerFormat.STATIC,
        emoji_list=[emoji]
    ), "static"


async def call_with_retry(action):
    try:
        return await action()
    except TelegramRetryAfter as exc:
        wait_time = int(exc.retry_after) + 1
        logger.warning("Flood control: waiting %s seconds", wait_time)
        await asyncio.sleep(wait_time)
        return await action()


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Привет! Я превращаю стикерпаки в Custom Emoji.\n\n"
        "Сначала отправь название нового эмодзи-пака."
    )
    await state.set_state(PackStates.waiting_title)


@dp.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Создание отменено. Напиши /start для нового пака.")


@dp.message(PackStates.waiting_title, F.text)
async def receive_title(message: Message, state: FSMContext):
    title = message.text.strip()

    if not title or len(title) > 64:
        await message.answer(
            "Название должно содержать от 1 до 64 символов."
        )
        return

    await state.update_data(pack_title=title)
    await state.set_state(PackStates.waiting_link)

    await message.answer(
        f"Название: {title}\n\n"
        "Теперь отправь ссылку на исходный стикерпак.\n"
        "Например: https://t.me/addstickers/Название\n\n"
        "Для отмены напиши /cancel."
    )


@dp.message(PackStates.waiting_link, F.text)
async def receive_link(message: Message, state: FSMContext):
    pack_name = get_pack_name(message.text)

    if not pack_name:
        await message.answer(
            "Не вижу ссылку на стикерпак.\n"
            "Отправь ссылку вида:\n"
            "https://t.me/addstickers/Название"
        )
        return

    data = await state.get_data()
    title = data.get("pack_title", "Мои эмодзи")
    await state.clear()

    user_id = message.from_user.id

    lock = user_locks.setdefault(user_id, asyncio.Lock())

    if lock.locked():
        await message.answer(
            "Твоя предыдущая сборка ещё выполняется. "
            "Дождись её завершения."
        )
        return

    async with lock:
        await process_pack(message, pack_name, title)


async def process_pack(message, pack_name, title):
    status = await message.answer("Получаю исходный стикерпак...")

    try:
        source = await bot.get_sticker_set(pack_name)
        stickers = source.stickers[:200]

        if not stickers:
            await status.edit_text("В наборе нет стикеров.")
            return

        prepared = []
        errors = []

        counts = {
            "static": 0,
            "animated": 0,
            "video": 0
        }

        for index, sticker in enumerate(stickers, start=1):
            try:
                item, kind = await prepare_sticker(sticker)
                prepared.append(item)
                counts[kind] += 1

            except Exception as exc:
                logger.exception("Sticker %s failed", index)
                errors.append(f"#{index}: {str(exc)[:100]}")

            if index % 5 == 0:
                await status.edit_text(
                    f"Подготовка: {index}/{len(stickers)}\n"
                    f"Успешно: {len(prepared)}"
                )

        if not prepared:
            await status.edit_text(
                "Не удалось подготовить ни одного стикера.\n\n"
                + "\n".join(errors[:10])
            )
            return

        me = await bot.get_me()
        name = make_set_name(title, me.username)
        owner_id = message.from_user.id

        await status.edit_text(
            f"Подготовлено: {len(prepared)}\n"
            "Создаю эмодзи-пак..."
        )

        # Создаём набор ровно один раз, с первым подготовленным стикером.
        await call_with_retry(
            lambda: bot.create_new_sticker_set(
                user_id=owner_id,
                name=name,
                title=title,
                stickers=[prepared[0]],
                sticker_type=StickerType.CUSTOM_EMOJI
            )
        )

        added = 1

        # Остальные стикеры добавляем в уже созданный набор.
        for index, item in enumerate(prepared[1:], start=2):
            try:
                await asyncio.sleep(1.2)

                await call_with_retry(
                    lambda item=item: bot.add_sticker_to_set(
                        user_id=owner_id,
                        name=name,
                        sticker=item
                    )
                )
                added += 1

            except Exception as exc:
                logger.exception("Adding sticker %s failed", index)
                errors.append(f"Добавление #{index}: {str(exc)[:100]}")

            if index % 5 == 0:
                await status.edit_text(
                    f"Добавлено: {added}/{len(prepared)}"
                )

        result = (
            "Готово!\n\n"
            f"Название: {title}\n"
            f"Статические: {counts['static']}\n"
            f"Анимированные: {counts['animated']}\n"
            f"Видео: {counts['video']}\n"
            f"Добавлено: {added}\n"
            f"Ошибок: {len(errors)}\n\n"
            f"https://t.me/addemoji/{name}"
        )

        if errors:
            result += "\n\nПервые ошибки:\n" + "\n".join(errors[:10])

        await status.edit_text(result)

    except TelegramRetryAfter as exc:
        logger.exception("Telegram flood control")
        await status.edit_text(
            "Telegram временно ограничил запросы.\n"
            f"Нужно подождать {exc.retry_after} секунд.\n"
            "Не запускай сборку повторно до окончания ожидания."
        )

    except Exception as exc:
        logger.exception("Pack processing failed")
        await status.edit_text(
            "Не удалось создать эмодзи-пак.\n\n"
            f"Ошибка: {str(exc)[:600]}"
        )


async def health(request):
    return web.Response(text="Bot is running!")


async def on_startup(app):
    if not BASE_URL:
        raise RuntimeError("RENDER_EXTERNAL_URL is missing")

    await bot.set_webhook(
        f"{BASE_URL}{WEBHOOK_PATH}",
        secret_token=WEBHOOK_SECRET
    )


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

    web.run_app(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
