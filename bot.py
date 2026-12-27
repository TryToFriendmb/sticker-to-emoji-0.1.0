
import os
import re
import io
import json
import gzip
import uuid
import asyncio
import logging
import tempfile
import html
from pathlib import Path

from PIL import Image

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InputSticker,
    BufferedInputFile,
    InlineKeyboardMarkup,
    InlineKeyboardButton
)
from aiogram.enums import StickerFormat, StickerType
from aiogram.exceptions import TelegramRetryAfter
from aiogram.webhook.aiohttp_server import (
    SimpleRequestHandler,
    setup_application
)
from aiohttp import web


# =========================
# CONFIG
# =========================

TOKEN = os.getenv("BOT_TOKEN")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
BASE_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
PORT = int(os.getenv("PORT", "10000"))
WEBHOOK_PATH = "/telegram/webhook"

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")

if not WEBHOOK_SECRET:
    raise RuntimeError("WEBHOOK_SECRET is missing")

if not BASE_URL:
    raise RuntimeError("RENDER_EXTERNAL_URL is missing")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=TOKEN)
dp = Dispatcher(storage=MemoryStorage())

user_locks = {}


# =========================
# STATES
# =========================

class PackStates(StatesGroup):
    waiting_title = State()
    waiting_link = State()


# =========================
# KEYBOARDS
# =========================

def start_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✨ Создать Emoji Pack",
                callback_data="start_pack"
            )
        ]
    ])


def cancel_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="❌ Отмена",
                callback_data="cancel_pack"
            )
        ]
    ])


def result_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🚀 Создать ещё один пак",
                callback_data="start_pack"
            )
        ]
    ])


# =========================
# HELPERS
# =========================

def get_pack_name(text):
    match = re.search(
        r"(?:https?://)?(?:www\.)?t\.me/addstickers/([A-Za-z0-9_]+)",
        text
    )
    return match.group(1) if match else None


def make_set_name(title, username):
    prefix = re.sub(r"[^A-Za-z0-9]+", "_", title)
    prefix = re.sub(r"_+", "_", prefix).strip("_")

    if not prefix or not prefix[0].isalpha():
        prefix = "Emoji"

    suffix = f"_{uuid.uuid4().hex[:8]}_by_{username}"

    prefix = prefix[:64 - len(suffix)].rstrip("_")

    return prefix + suffix


def convert_static(data):
    image = Image.open(io.BytesIO(data)).convert("RGBA")

    image.thumbnail(
        (100, 100),
        Image.Resampling.LANCZOS
    )

    canvas = Image.new(
        "RGBA",
        (100, 100),
        (0, 0, 0, 0)
    )

    x = (100 - image.width) // 2
    y = (100 - image.height) // 2

    canvas.alpha_composite(image, (x, y))

    output = io.BytesIO()

    canvas.save(
        output,
        format="WEBP",
        lossless=True,
        method=6
    )

    return output.getvalue()


def validate_tgs(data):
    if len(data) > 64 * 1024:
        raise ValueError("TGS превышает 64 КБ")

    if not data.startswith(b"\x1f\x8b"):
        raise ValueError("Некорректный формат TGS")

    try:
        animation = json.loads(gzip.decompress(data))
    except Exception as exc:
        raise ValueError("Повреждённая TGS-анимация") from exc

    if animation.get("w") != 512 or animation.get("h") != 512:
        raise ValueError("Неверный размер холста TGS")

    fps = animation.get("fr", 0)

    if not fps or fps > 60:
        raise ValueError("Недопустимая частота кадров TGS")

    duration = (
        animation.get("op", 0) - animation.get("ip", 0)
    ) / fps

    if duration <= 0 or duration > 3:
        raise ValueError("Длительность TGS должна быть до 3 секунд")

    return data


async def convert_video(data):
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "source.webm"
        output = Path(directory) / "emoji.webm"

        source.write_bytes(data)

        command = [
            "ffmpeg",
            "-y",
            "-i", str(source),
            "-t", "3",
            "-an",
            "-vf",
            "scale=100:100:force_original_aspect_ratio=decrease,"
            "pad=100:100:(ow-iw)/2:(oh-ih)/2:color=black@0,"
            "fps=30,format=yuva420p",
            "-c:v", "libvpx-vp9",
            "-pix_fmt", "yuva420p",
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
                "Ошибка обработки WEBM: "
                + stderr.decode(errors="ignore")[-250:]
            )

        result = output.read_bytes()

        if len(result) > 256 * 1024:
            raise ValueError("WEBM превышает 256 КБ")

        return result


async def prepare_sticker(sticker):
    file_info = await bot.get_file(sticker.file_id)

    if not file_info.file_path:
        raise ValueError("Не удалось получить файл")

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
                converted,
                filename="emoji.webm"
            ),
            format=StickerFormat.VIDEO,
            emoji_list=[emoji]
        ), "video"

    if sticker.is_animated:
        converted = validate_tgs(data)

        return InputSticker(
            sticker=BufferedInputFile(
                converted,
                filename="emoji.tgs"
            ),
            format=StickerFormat.ANIMATED,
            emoji_list=[emoji]
        ), "animated"

    converted = convert_static(data)

    return InputSticker(
        sticker=BufferedInputFile(
            converted,
            filename="emoji.webp"
        ),
        format=StickerFormat.STATIC,
        emoji_list=[emoji]
    ), "static"


# =========================
# START / CANCEL
# =========================

@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()

    await message.answer(
        "✨ <b>EMOJI CONVERTER</b>\n\n"
        "Создавай собственные Telegram Premium Emoji Packs "
        "из обычных стикерпаков!\n\n"
        "🎨 Статичные эмодзи\n"
        "🎞 Анимированные эмодзи\n"
        "🎥 Видеоэмодзи\n\n"
        "🏷 Собственное название\n"
        "⚡ Автоматическая обработка\n\n"
        "Нажми кнопку ниже, чтобы начать.",
        reply_markup=start_keyboard(),
        parse_mode="HTML"
    )


@dp.message(Command("cancel"))
async def cancel_command(message: Message, state: FSMContext):
    await state.clear()

    await message.answer(
        "❌ Создание отменено.\n\n"
        "Можешь начать заново в любое время.",
        reply_markup=start_keyboard()
    )


@dp.callback_query(F.data == "start_pack")
async def start_pack_callback(
    callback: CallbackQuery,
    state: FSMContext
):
    await state.clear()
    await state.set_state(PackStates.waiting_title)

    await callback.answer()

    await callback.message.answer(
        "🏷 <b>ШАГ 1 / 2</b>\n\n"
        "Придумай название своего Emoji Pack.\n\n"
        "Например: <code>Мои мемы</code>\n\n"
        "Отправь название обычным сообщением.",
        reply_markup=cancel_keyboard(),
        parse_mode="HTML"
    )


@dp.callback_query(F.data == "cancel_pack")
async def cancel_pack_callback(
    callback: CallbackQuery,
    state: FSMContext
):
    await state.clear()

    await callback.answer("Создание отменено")

    await callback.message.answer(
        "❌ Создание пака отменено.\n\n"
        "Если захочешь попробовать снова — я здесь.",
        reply_markup=start_keyboard()
    )


# =========================
# INPUT TITLE
# =========================

@dp.message(PackStates.waiting_title, F.text)
async def receive_title(message: Message, state: FSMContext):
    title = message.text.strip()

    if title.startswith("/"):
        await message.answer(
            "Сейчас мне нужно именно название пака, "
            "а не команда."
        )
        return

    if not title or len(title) > 64:
        await message.answer(
            "⚠️ Название должно содержать от 1 до 64 символов."
        )
        return

    await state.update_data(pack_title=title)
    await state.set_state(PackStates.waiting_link)

    await message.answer(
        "🔗 <b>ШАГ 2 / 2</b>\n\n"
        "Теперь отправь ссылку на исходный стикерпак.\n\n"
        "Пример:\n"
        "<code>https://t.me/addstickers/Название</code>\n\n"
        "Я подготовлю стикеры и создам твой набор.",
        reply_markup=cancel_keyboard(),
        parse_mode="HTML"
    )


# =========================
# INPUT LINK
# =========================

@dp.message(PackStates.waiting_link, F.text)
async def receive_link(message: Message, state: FSMContext):
    pack_name = get_pack_name(message.text)

    if not pack_name:
        await message.answer(
            "⚠️ Это не похоже на ссылку на стикерпак.\n\n"
            "Нужна ссылка вида:\n"
            "<code>https://t.me/addstickers/Название</code>",
            reply_markup=cancel_keyboard(),
            parse_mode="HTML"
        )
        return

    data = await state.get_data()
    title = data.get("pack_title", "Мои эмодзи")

    await state.clear()

    user_id = message.from_user.id
    lock = user_locks.setdefault(user_id, asyncio.Lock())

    if lock.locked():
        await message.answer(
            "⏳ Твоя предыдущая сборка ещё выполняется. "
            "Дождись её завершения."
        )
        return

    async with lock:
        await process_pack(message, pack_name, title)


# =========================
# PACK PROCESSING
# =========================

async def process_pack(message, pack_name, title):
    status = await message.answer(
        "📥 <b>Получаю стикерпак...</b>\n\n"
        "Пожалуйста, подожди.",
        parse_mode="HTML"
    )

    try:
        source = await bot.get_sticker_set(pack_name)
        stickers = source.stickers[:200]

        if not stickers:
            await status.edit_text(
                "В этом наборе нет стикеров."
            )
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

                prepared.append((item, kind))
                counts[kind] += 1

            except Exception as exc:
                logger.exception("Sticker %s failed", index)
                errors.append(
                    f"#{index}: {str(exc)[:100]}"
                )

            if index % 5 == 0:
                await status.edit_text(
                    "⚙️ <b>Подготовка стикеров</b>\n\n"
                    f"Обработано: {index}/{len(stickers)}\n"
                    f"Готово: {len(prepared)}",
                    parse_mode="HTML"
                )

        if not prepared:
            await status.edit_text(
                "❌ Не удалось подготовить ни одного стикера.\n\n"
                + "\n".join(errors[:10])
            )
            return

        me = await bot.get_me()
        set_name = make_set_name(title, me.username)

        owner_id = message.from_user.id

        # Сначала статичный стикер, если он есть.
        # Создание набора выполняется только один раз.
        prepared.sort(
            key=lambda entry: {
                "static": 0,
                "animated": 1,
                "video": 2
            }[entry[1]]
        )

        first_sticker = prepared[0][0]

        await status.edit_text(
            "🚀 <b>Создаю твой Emoji Pack...</b>\n\n"
            f"Название: {html.escape(title)}\n"
            f"Подготовлено: {len(prepared)}",
            parse_mode="HTML"
        )

        await bot.create_new_sticker_set(
            user_id=owner_id,
            name=set_name,
            title=title,
            stickers=[first_sticker],
            sticker_type=StickerType.CUSTOM_EMOJI
        )

        added = 1
        flood_wait = None

        for index, (item, kind) in enumerate(
            prepared[1:],
            start=2
        ):
            try:
                # Небольшая пауза между добавлениями,
                # чтобы не перегружать Telegram API.
                await asyncio.sleep(1.2)

                await bot.add_sticker_to_set(
                    user_id=owner_id,
                    name=set_name,
                    sticker=item
                )

                added += 1

            except TelegramRetryAfter as exc:
                flood_wait = int(exc.retry_after)
                logger.warning(
                    "Flood control: %s seconds",
                    flood_wait
                )
                break

            except Exception as exc:
                logger.exception(
                    "Could not add sticker %s",
                    index
                )
                errors.append(
                    f"Добавление #{index}: {str(exc)[:100]}"
                )

            if index % 5 == 0:
                await status.edit_text(
                    "📦 <b>Собираю набор...</b>\n\n"
                    f"Добавлено: {added}/{len(prepared)}",
                    parse_mode="HTML"
                )

        result = (
            "✨ <b>ТВОЙ EMOJI PACK ГОТОВ!</b>\n\n"
            f"🏷 Название: {html.escape(title)}\n\n"
            "📊 <b>Результат:</b>\n"
            f"🎨 Статичные: {counts['static']}\n"
            f"🎞 Анимированные: {counts['animated']}\n"
            f"🎥 Видео: {counts['video']}\n\n"
            f"✅ Добавлено: {added}\n"
            f"⚠️ Ошибок: {len(errors)}\n\n"
            f"🔗 <a href=\"https://t.me/addemoji/{set_name}\">"
            "Открыть мой Emoji Pack</a>"
        )

        if flood_wait is not None:
            result += (
                "\n\n⏳ Telegram временно ограничил добавление "
                "стикеров.\n"
                f"Ожидание: {flood_wait} секунд.\n"
                "Набор уже создан, повторно создавать его не нужно."
            )

        if errors:
            result += (
                "\n\n<b>Некоторые стикеры пропущены:</b>\n"
                + "\n".join(
                    html.escape(error)
                    for error in errors[:8]
                )
            )

        await status.edit_text(
            result,
            reply_markup=result_keyboard(),
            parse_mode="HTML"
        )

    except TelegramRetryAfter as exc:
        logger.warning(
            "Telegram rate limit: %s",
            exc.retry_after
        )

        await status.edit_text(
            "⏳ <b>Telegram временно ограничил запросы.</b>\n\n"
            f"Попробуй снова через {exc.retry_after} секунд.\n\n"
            "Я не буду повторно создавать набор автоматически.",
            parse_mode="HTML"
        )

    except Exception as exc:
        logger.exception("Pack processing failed")

        await status.edit_text(
            "❌ <b>Не удалось создать Emoji Pack.</b>\n\n"
            "Техническая информация:\n"
            f"<code>{html.escape(str(exc)[:1000])}</code>\n\n"
            "Попробуй ещё раз позже.",
            reply_markup=result_keyboard(),
            parse_mode="HTML"
        )


# =========================
# OTHER MESSAGES
# =========================

@dp.message()
async def unexpected_message(
    message: Message,
    state: FSMContext
):
    current_state = await state.get_state()

    if current_state == PackStates.waiting_title.state:
        await message.answer(
            "🤔 <b>Сейчас мне нужно название пака.</b>\n\n"
            "Отправь его обычным текстовым сообщением.",
            reply_markup=cancel_keyboard(),
            parse_mode="HTML"
        )

    elif current_state == PackStates.waiting_link.state:
        await message.answer(
            "🔗 <b>Теперь мне нужна ссылка на стикерпак.</b>\n\n"
            "Пример:\n"
            "<code>https://t.me/addstickers/Название</code>",
            reply_markup=cancel_keyboard(),
            parse_mode="HTML"
        )

    else:
        await message.answer(
            "👋 <b>Привет!</b>\n\n"
            "Кажется, ты отправил что-то не по назначению.\n\n"
            "Я создаю Telegram Emoji Packs из обычных стикерпаков.\n\n"
            "Нажми кнопку ниже, чтобы начать!",
            reply_markup=start_keyboard(),
            parse_mode="HTML"
        )


# =========================
# WEBHOOK
# =========================

async def health(request):
    return web.Response(text="Bot is running!")


async def on_startup(app):
    await bot.set_webhook(
        f"{BASE_URL}{WEBHOOK_PATH}",
        secret_token=WEBHOOK_SECRET
    )

    logger.info("Webhook successfully configured")


async def on_shutdown(app):
    await bot.session.close()


def main():
    app = web.Application()

    app.router.add_get("/", health)

    SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=WEBHOOK_SECRET
    ).register(
        app,
        path=WEBHOOK_PATH
    )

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
