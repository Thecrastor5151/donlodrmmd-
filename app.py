import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, abort, jsonify, request
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatAction
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters,
)
import yt_dlp

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("mamad-downloader")

BOT_TOKEN = os.environ["BOT_TOKEN"]
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "49"))
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024
ADMIN_IDS = {
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
PORT = int(os.getenv("PORT", "10000"))
ALLOWED_HOSTS = {
    "youtube.com", "www.youtube.com", "youtu.be", "m.youtube.com",
    "instagram.com", "www.instagram.com",
    "tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "x.com", "www.x.com", "twitter.com", "www.twitter.com", "t.co",
}
URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)

app = Flask(__name__)
telegram_app = Application.builder().token(BOT_TOKEN).build()
loop = asyncio.new_event_loop()
loop_ready = threading.Event()
stats_lock = threading.Lock()
stats = {"requests": 0, "success": 0, "failed": 0}
download_semaphore = threading.Semaphore(2)


def platform_name(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host.endswith(("youtube.com", "youtu.be")):
        return "YouTube"
    if host.endswith("instagram.com"):
        return "Instagram"
    if host.endswith("tiktok.com"):
        return "TikTok"
    if host.endswith(("x.com", "twitter.com", "t.co")):
        return "X / Twitter"
    return "این لینک پشتیبانی نمی‌شود"


def validate_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or not host:
            return False
        return any(host == allowed or host.endswith("." + allowed)
                   for allowed in ALLOWED_HOSTS)
    except Exception:
        return False


def download_media(url: str, folder: str):
    output_template = str(Path(folder) / "%(title).80s-%(id)s.%(ext)s")
    options = {
        "outtmpl": output_template,
        "format": "best[ext=mp4][filesize<50M]/best[filesize<50M]/best[height<=720]",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 20,
        "retries": 2,
        "fragment_retries": 2,
        "max_filesize": MAX_FILE_BYTES,
        "restrictfilenames": True,
        "ignoreerrors": False,
        "extractor_args": {"youtube": {"player_client": ["android", "web"]}},
    }
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)
        if not info:
            raise RuntimeError("محتوایی برای دریافت پیدا نشد.")
        filepath = Path(ydl.prepare_filename(info))
        if not filepath.exists():
            candidates = list(Path(folder).glob("*"))
            candidates = [p for p in candidates if p.is_file() and p.suffix.lower() in
                          (".mp4", ".mkv", ".webm", ".mov", ".m4v")]
            if not candidates:
                raise RuntimeError("فایل خروجی ساخته نشد.")
            filepath = max(candidates, key=lambda p: p.stat().st_size)
        if filepath.stat().st_size > MAX_FILE_BYTES:
            raise RuntimeError(
                f"حجم فایل از سقف {MAX_FILE_MB} مگابایت بیشتر است."
            )
        return filepath, info


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton("📥 راهنمای دانلود", callback_data="guide"),
         InlineKeyboardButton("🌐 پلتفرم‌ها", callback_data="platforms")],
        [InlineKeyboardButton("ℹ️ درباره ربات", callback_data="about")],
    ]
    await update.message.reply_text(
        "سلام! به Mamad Downloader Pro خوش اومدی 🕷️\n\n"
        "لینک عمومی و مجاز از Instagram، TikTok، X یا YouTube بفرست.\n"
        "لینک رو بررسی می‌کنم و اگر دریافت مستقیم پشتیبانی بشه، فایل رو می‌فرستم.",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "روش استفاده:\n"
        "۱) لینک یک ویدیوی عمومی را کپی کن.\n"
        "۲) لینک را همین‌جا بفرست.\n"
        "۳) منتظر پردازش و ارسال فایل بمان.\n\n"
        "پشتیبانی: YouTube، Instagram، TikTok و X/Twitter.\n"
        "محدودیت فایل: حداکثر "
        f"{MAX_FILE_MB} مگابایت.\n\n"
        "محتوای خصوصی، پولی، DRM یا محتوایی که اجازه دریافتش را نداری "
        "پشتیبانی نمی‌شود."
    )


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    messages = {
        "guide": "لینک عمومی و مجاز ویدیو را ارسال کن؛ ربات پلتفرم را خودکار تشخیص می‌دهد.",
        "platforms": "پلتفرم‌ها: YouTube، Instagram، TikTok و X / Twitter.",
        "about": "Mamad Downloader Pro\nساخته‌شده با Python و yt-dlp؛ میزبانی روی Render.",
    }
    await query.message.reply_text(messages.get(query.data, "گزینه نامعتبر است."))


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    text = message.text or message.caption or ""
    match = URL_RE.search(text)
    if not match:
        await message.reply_text("یک لینک معتبر از پلتفرم‌های پشتیبانی‌شده بفرست.")
        return

    url = match.group(0).rstrip(").,،!؟]")
    platform = platform_name(url)
    if platform == "این لینک پشتیبانی نمی‌شود" or not validate_url(url):
        await message.reply_text("این دامنه پشتیبانی نمی‌شود. لینک YouTube، Instagram، TikTok یا X بفرست.")
        return

    with stats_lock:
        stats["requests"] += 1

    status = await message.reply_text(f"⏳ لینک {platform} دریافت شد؛ در حال بررسی و پردازش…")
    await context.bot.send_chat_action(chat_id=message.chat_id, action=ChatAction.UPLOAD_VIDEO)

    def work():
        if not download_semaphore.acquire(blocking=False):
            raise RuntimeError("سرور مشغول است؛ چند دقیقه دیگر دوباره امتحان کن.")
        folder = tempfile.mkdtemp(prefix="mamad_dl_")
        try:
            return download_media(url, folder), folder
        except Exception:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        finally:
            download_semaphore.release()

    try:
        (filepath, info), folder = await asyncio.to_thread(work)
        caption = f"✅ آماده شد\n{platform}"
        if filepath.suffix.lower() in (".mp4", ".m4v", ".mov"):
            await message.reply_video(
                video=filepath.open("rb"),
                caption=caption,
                supports_streaming=True,
                read_timeout=120,
                write_timeout=120,
                connect_timeout=30,
            )
        else:
            await message.reply_document(
                document=filepath.open("rb"),
                caption=caption,
                read_timeout=120,
                write_timeout=120,
                connect_timeout=30,
            )
        with stats_lock:
            stats["success"] += 1
        await status.edit_text("✅ دریافت و ارسال انجام شد.")
        shutil.rmtree(folder, ignore_errors=True)
    except Exception as exc:
        with stats_lock:
            stats["failed"] += 1
        log.warning("Download failed: %s", exc)
        err = str(exc).strip()
        if len(err) > 350:
            err = err[:350] + "…"
        await status.edit_text(
            "❌ دریافت انجام نشد.\n"
            f"جزئیات: {err}\n\n"
            "ممکن است لینک خصوصی/محدود باشد، پلتفرم تغییر کرده باشد "
            "یا حجم فایل از سقف مجاز بیشتر باشد."
        )


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id not in ADMIN_IDS:
        await update.message.reply_text("این دستور مخصوص مدیر ربات است.")
        return
    with stats_lock:
        snapshot = dict(stats)
    await update.message.reply_text(
        "📊 آمار ربات\n"
        f"درخواست‌ها: {snapshot['requests']}\n"
        f"موفق: {snapshot['success']}\n"
        f"ناموفق: {snapshot['failed']}"
    )


telegram_app.add_handler(CommandHandler("start", start))
telegram_app.add_handler(CommandHandler("help", help_command))
telegram_app.add_handler(CommandHandler("stats", stats_command))
telegram_app.add_handler(CallbackQueryHandler(button_handler))
telegram_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link))


async def telegram_startup():
    await telegram_app.initialize()
    await telegram_app.start()
    webhook_url = f"{RENDER_EXTERNAL_URL}/telegram/{WEBHOOK_SECRET}"
    await telegram_app.bot.set_webhook(
        url=webhook_url,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )
    log.info("Telegram webhook configured: %s", RENDER_EXTERNAL_URL)


def event_loop_worker():
    asyncio.set_event_loop(loop)
    loop.run_until_complete(telegram_startup())
    loop_ready.set()
    loop.run_forever()


threading.Thread(target=event_loop_worker, daemon=True, name="telegram-loop").start()
if not loop_ready.wait(timeout=45):
    raise RuntimeError("Telegram application failed to start within 45 seconds.")


@app.get("/")
def index():
    return jsonify({"service": "Mamad Downloader Pro", "status": "online"})


@app.get("/health")
def health():
    return jsonify({"status": "ok"}), 200


@app.post("/telegram/<secret>")
def telegram_webhook(secret):
    if secret != WEBHOOK_SECRET:
        abort(403)
    supplied_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if supplied_secret != WEBHOOK_SECRET:
        abort(403)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        abort(400)
    update = Update.de_json(payload, telegram_app.bot)
    asyncio.run_coroutine_threadsafe(telegram_app.process_update(update), loop)
    return "OK", 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
