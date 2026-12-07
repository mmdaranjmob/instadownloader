import asyncio
import logging
import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import instaloader
import requests
from telegram import BotCommand, BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

LOG = logging.getLogger(__name__)
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
DB_PATH = os.environ.get("SETTINGS_DB", "settings.sqlite3")
MAX_BYTES = 49 * 1024 * 1024
ADMIN_FIELDS = {
    "join": ("کانال عضویت", "شناسهٔ کانال عضویت و لینک دعوت را با فاصله بفرستید. نمونه: @mychannel https://t.me/mychannel"),
    "publish": ("کانال انتشار", "نام کاربری یا شناسهٔ عددی کانال انتشار را بفرستید. نمونه: @mychannel"),
}
WELCOME = (
    "لینک عمومی ریلز، ویدیو یا عکس اینستاگرام را بفرستید. "
    "استفاده رایگان است و رسانه در کانال ربات هم منتشر می‌شود."
)


def settings(**updates):
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.executemany("INSERT OR REPLACE INTO settings VALUES (?, ?)", updates.items())
        return dict(db.execute("SELECT key, value FROM settings"))


def post_code(value):
    try:
        url = urlsplit(value.strip())
    except ValueError:
        return None
    if url.scheme not in {"https", "http"} or url.netloc.lower() not in {
        "instagram.com", "www.instagram.com", "m.instagram.com",
    }:
        return None
    match = re.fullmatch(r"/(?:p|reels?|tv)/([A-Za-z0-9_-]{1,32})/?", url.path)
    return match[1] if match else None


def download_media(code, directory):
    loader = instaloader.Instaloader(
        quiet=True, max_connection_attempts=1, request_timeout=15,
    )
    username = os.environ.get("INSTAGRAM_USER")
    session_path = os.environ.get("INSTAGRAM_SESSION")
    if username and session_path:
        loader.load_session_from_file(username, session_path)
    post = instaloader.Post.from_shortcode(loader.context, code)
    if username and session_path and post.owner_profile.is_private:
        raise ValueError("Private post")
    if post.typename == "GraphSidecar":
        sources = [(node.is_video, node.video_url if node.is_video else node.display_url)
                   for node in post.get_sidecar_nodes()]
    else:
        sources = [(post.is_video, post.video_url if post.is_video else post.url)]
    files = []
    deadline = time.monotonic() + 180
    for index, (is_video, url) in enumerate(sources):
        path = Path(directory) / f"{index + 1}{'.mp4' if is_video else '.jpg'}"
        with requests.get(url, stream=True, timeout=(10, 15)) as response:
            response.raise_for_status()
            with path.open("wb") as target:
                for chunk in response.iter_content(chunk_size=128 * 1024):
                    if time.monotonic() > deadline:
                        raise TimeoutError("Media download timed out")
                    if target.tell() + len(chunk) > MAX_BYTES:
                        raise OverflowError("Telegram upload limit")
                    target.write(chunk)
        if not path.stat().st_size:
            raise ValueError("Empty media")
        files.append((path, is_video))
    if not files:
        raise ValueError("No media")
    return files


def chat_reference(value):
    if re.fullmatch(r"-100[0-9]+", value):
        return int(value)
    if re.fullmatch(r"@[A-Za-z0-9_]{5,32}", value):
        return value
    raise ValueError("Invalid channel ID")


async def can_download(update, context, config):
    message = update.effective_message
    if not all(config.get(key) for key in ("join", "invite", "publish")):
        await message.reply_text("تنظیمات کانال‌های ربات هنوز کامل نشده است.")
        return False
    try:
        member = await context.bot.get_chat_member(int(config["join"]), update.effective_user.id)
    except TelegramError:
        await message.reply_text("بررسی عضویت فعلاً ممکن نیست. کمی بعد دوباره امتحان کنید.")
        return False
    if member.status in {"member", "administrator", "creator"} or (
        member.status == "restricted" and member.is_member
    ):
        return True
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("عضویت در کانال", url=config["invite"])],
        [InlineKeyboardButton("بررسی عضویت", callback_data="verify")],
    ])
    await message.reply_text("برای استفادهٔ رایگان، ابتدا در کانال تبلیغاتی عضو شوید.", reply_markup=keyboard)
    return False


async def show_admin(update, context):
    if update.effective_chat.type != "private" or update.effective_user.id != ADMIN_ID:
        return
    context.user_data.pop("edit", None)
    config = settings()
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"تنظیم {label}", callback_data=f"edit:{key}")]
        for key, (label, _) in ADMIN_FIELDS.items()
    ])
    await update.effective_message.reply_text(
        f"پنل ادمین\nکانال عضویت: {config.get('join', 'تنظیم نشده')}\n"
        f"لینک عضویت: {config.get('invite', 'تنظیم نشده')}\n"
        f"کانال انتشار: {config.get('publish', 'تنظیم نشده')}",
        reply_markup=keyboard,
    )


async def buttons(update, context):
    query = update.callback_query
    await query.answer()
    if not update.effective_chat or update.effective_chat.type != "private":
        return
    if query.data == "verify":
        if await can_download(update, context, settings()):
            await update.effective_message.reply_text(WELCOME)
        return
    if update.effective_user.id == ADMIN_ID:
        field = query.data.split(":")[1]
        context.user_data["edit"] = field
        await update.effective_message.reply_text(ADMIN_FIELDS[field][1] + "\nلغو تنظیمات: /admin")


async def save_channel(update, context, field):
    message = update.effective_message
    values = message.text.split()
    if len(values) != (2 if field == "join" else 1):
        await message.reply_text(ADMIN_FIELDS[field][1])
        return
    try:
        ref = chat_reference(values[0])
        if field == "join" and not re.fullmatch(
            r"https://t\.me/(?:[A-Za-z0-9_]+|\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+)", values[1],
        ):
            raise ValueError("Invalid invite URL")
        chat = await context.bot.get_chat(ref)
        member = await context.bot.get_chat_member(chat.id, context.bot.id)
        if chat.type != "channel" or member.status not in {"administrator", "creator"}:
            await message.reply_text("ربات را در کانال موردنظر ادمین کنید و دوباره شناسه را بفرستید.")
            return
        if field == "publish" and member.status == "administrator" and not member.can_post_messages:
            await message.reply_text("مجوز ارسال پیام به کانال را برای ربات فعال کنید.")
            return
    except (ValueError, TelegramError):
        await message.reply_text("شناسه یا لینک کانال نامعتبر است یا ربات به کانال دسترسی ندارد.")
        return
    updates = {field: str(chat.id)}
    if field == "join":
        updates["invite"] = values[1]
    settings(**updates)
    await message.reply_text("تنظیمات ذخیره شد.")
    await show_admin(update, context)


async def deliver(message, context, code, channel, user_id):
    active = context.bot_data["active"]
    try:
        await message.reply_text("در حال دریافت رسانه…")
        with TemporaryDirectory(prefix="instadownloader-") as directory:
            try:
                files = await asyncio.to_thread(download_media, code, directory)
            except OverflowError:
                await message.reply_text("حداقل یکی از فایل‌ها از سقف حجم ارسال ربات بزرگ‌تر است.")
                return
            except (instaloader.exceptions.InstaloaderException, requests.RequestException,
                    OSError, ValueError):
                LOG.warning("Instagram download failed")
                await message.reply_text("رسانه دریافت نشد. عمومی‌بودن پست را بررسی کنید یا بعداً دوباره امتحان کنید.")
                return

            publication_failed = False
            for path, is_video in files:
                try:
                    with path.open("rb") as media:
                        if is_video:
                            sent = await message.reply_video(media, supports_streaming=True, write_timeout=120)
                        elif path.stat().st_size <= 10_000_000:
                            sent = await message.reply_photo(media, write_timeout=120)
                        else:
                            sent = await message.reply_document(media, write_timeout=120)
                except TelegramError:
                    LOG.warning("Telegram media upload failed")
                    await message.reply_text("ارسال یکی از فایل‌ها به تلگرام ناموفق بود.")
                    continue
                try:
                    await context.bot.copy_message(chat_id=channel, from_chat_id=sent.chat_id, message_id=sent.message_id)
                except TelegramError:
                    publication_failed = True
                    LOG.warning("Channel publication failed for channel %s", channel)
            if publication_failed:
                await message.reply_text("انتشار حداقل یکی از فایل‌ها در کانال ربات ناموفق بود.")
    finally:
        active.discard(user_id)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    message = update.effective_message
    edit = context.user_data.get("edit")
    if user_id == ADMIN_ID and edit:
        await save_channel(update, context, edit)
        return
    config = settings()
    if not await can_download(update, context, config):
        return
    code = post_code(message.text)
    if not code:
        await message.reply_text(WELCOME)
        return
    active = context.bot_data.setdefault("active", set())
    if user_id in active or len(active) >= 3:
        await message.reply_text("ربات مشغول است. کمی بعد دوباره امتحان کنید.")
        return
    active.add(user_id)
    context.application.create_task(deliver(message, context, code, int(config["publish"]), user_id), update=update)


async def initialize(app):
    commands = [BotCommand("start", "شروع")]
    await app.bot.set_my_commands(commands)
    try:
        await app.bot.set_my_commands(
            commands + [BotCommand("admin", "پنل ادمین")],
            scope=BotCommandScopeChat(ADMIN_ID),
        )
    except TelegramError:
        LOG.info("Admin command menu will be registered after the admin starts the bot")


async def start(update, context):
    if update.effective_user.id == ADMIN_ID:
        await show_admin(update, context)
        try:
            await context.bot.set_my_commands(
                [BotCommand("start", "شروع"), BotCommand("admin", "پنل ادمین")],
                scope=BotCommandScopeChat(ADMIN_ID),
            )
        except TelegramError:
            LOG.warning("Could not register the admin command menu")
    if await can_download(update, context, settings()):
        await update.effective_message.reply_text(WELCOME)


def main():
    if ADMIN_ID <= 0:
        raise SystemExit("Set ADMIN_ID to the numeric Telegram user ID.")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings()
    app = Application.builder().token(os.environ["BOT_TOKEN"]).post_init(initialize).build()
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", start, filters=private))
    app.add_handler(CommandHandler("admin", show_admin, filters=private))
    app.add_handler(CallbackQueryHandler(buttons, pattern=r"^(?:verify|edit:(?:join|publish))$"))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, handle_text))
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
