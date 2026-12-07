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
    "join": ("کانال عضویت", "شناسهٔ عددی کانال عضویت را بفرستید. نمونه: -1001234567890"),
    "publish": ("کانال انتشار", "شناسهٔ عددی کانال انتشار را بفرستید. نمونه: -1001234567890"),
}
LINK_PROMPT = "لینک عمومی ریلز، ویدیو یا عکس اینستاگرام را بفرستید."


async def show_platforms(message):
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("اینستاگرام", callback_data="instagram")]])
    await message.reply_text("از کدوم برنامه می‌خوای دانلود کنم؟", reply_markup=keyboard)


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
    return files, post.caption or ""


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
            await show_platforms(update.effective_message)
        return
    if query.data == "instagram":
        if await can_download(update, context, settings()):
            await update.effective_message.reply_text(LINK_PROMPT)
        return
    if update.effective_user.id == ADMIN_ID:
        field = query.data.split(":")[1]
        context.user_data["edit"] = field
        await update.effective_message.reply_text(ADMIN_FIELDS[field][1] + "\nلغو تنظیمات: /admin")


async def save_channel(update, context, field):
    message = update.effective_message
    value = message.text.strip()
    if not re.fullmatch(r"-100[0-9]{1,16}", value):
        await message.reply_text(ADMIN_FIELDS[field][1])
        return
    try:
        chat = await context.bot.get_chat(int(value))
        member = await context.bot.get_chat_member(chat.id, context.bot.id)
        if chat.type != "channel" or member.status not in {"administrator", "creator"}:
            await message.reply_text("ربات را در کانال موردنظر ادمین کنید و دوباره شناسه را بفرستید.")
            return
        if field == "publish" and member.status == "administrator" and not member.can_post_messages:
            await message.reply_text("مجوز ارسال پیام به کانال را برای ربات فعال کنید.")
            return
        updates = {field: str(chat.id)}
        if field == "join":
            config = settings()
            if config.get("join") == str(chat.id) and config.get("invite"):
                updates["invite"] = config["invite"]
            elif chat.username:
                updates["invite"] = f"https://t.me/{chat.username}"
            else:
                if member.status == "administrator" and not member.can_invite_users:
                    await message.reply_text("برای کانال خصوصی، مجوز دعوت کاربران را به ربات بدهید.")
                    return
                invite = await context.bot.create_chat_invite_link(chat.id, name="Bot membership")
                updates["invite"] = invite.invite_link
    except TelegramError:
        await message.reply_text("شناسهٔ کانال را بررسی کنید و مطمئن شوید ربات به کانال و مجوزهای لازم دسترسی دارد.")
        return
    settings(**updates)
    await message.reply_text("تنظیمات ذخیره شد.")
    await show_admin(update, context)


async def copy_to_channel(context, channel, sent):
    try:
        await context.bot.copy_message(chat_id=channel, from_chat_id=sent.chat_id, message_id=sent.message_id)
    except TelegramError:
        LOG.warning("Channel publication failed for channel %s", channel)


async def deliver(message, context, code, channel, user_id):
    active = context.bot_data["active"]
    try:
        await message.reply_text("در حال دریافت رسانه…")
        with TemporaryDirectory(prefix="instadownloader-") as directory:
            try:
                files, caption = await asyncio.to_thread(download_media, code, directory)
            except OverflowError:
                await message.reply_text("حداقل یکی از فایل‌ها از سقف حجم ارسال ربات بزرگ‌تر است.")
                return
            except (instaloader.exceptions.InstaloaderException, requests.RequestException,
                    OSError, ValueError):
                LOG.warning("Instagram download failed")
                await message.reply_text("رسانه دریافت نشد. عمومی‌بودن پست را بررسی کنید یا بعداً دوباره امتحان کنید.")
                return

            caption_fits = len(caption.encode("utf-16-le")) <= 2048
            sent_media = False
            caption_sent = False
            for path, is_video in files:
                media_caption = caption if caption_fits and not caption_sent else None
                try:
                    with path.open("rb") as media:
                        if is_video:
                            sent = await message.reply_video(media, caption=media_caption, supports_streaming=True, write_timeout=120)
                        elif path.stat().st_size <= 10_000_000:
                            sent = await message.reply_photo(media, caption=media_caption, write_timeout=120)
                        else:
                            sent = await message.reply_document(media, caption=media_caption, write_timeout=120)
                except TelegramError:
                    LOG.warning("Telegram media upload failed")
                    await message.reply_text("ارسال یکی از فایل‌ها به تلگرام ناموفق بود.")
                    continue
                sent_media = True
                caption_sent = caption_sent or bool(media_caption)
                await copy_to_channel(context, channel, sent)
            if sent_media:
                if caption and not caption_sent:
                    # Telegram caps media captions at 1024 characters.
                    for offset in range(0, len(caption), 2000):
                        sent = await message.reply_text(caption[offset:offset + 2000])
                        await copy_to_channel(context, channel, sent)
                await show_platforms(message)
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
        await message.reply_text(LINK_PROMPT)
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
        await show_platforms(update.effective_message)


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
    app.add_handler(CallbackQueryHandler(buttons, pattern=r"^(?:verify|instagram|edit:(?:join|publish))$"))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, handle_text))
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
