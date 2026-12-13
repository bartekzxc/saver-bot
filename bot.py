"""Telegram bot: wyślij link z TikTok / Instagram / X / YouTube, a bot odeśle filmik bez watermarku."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from dotenv import load_dotenv
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters
from yt_dlp import YoutubeDL

load_dotenv(Path(__file__).with_name(".env"))

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_USERS = {int(x) for x in re.findall(r"\d+", os.getenv("ALLOWED_USERS", ""))}
COOKIES_FILE = os.getenv("COOKIES_FILE", "").strip()
FFMPEG = os.getenv("FFMPEG_PATH", "").strip() or shutil.which("ffmpeg")
# Adres publiczny serwera. Render ustawia RENDER_EXTERNAL_URL sam; lokalnie puste = tryb polling.
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip() or os.getenv("RENDER_EXTERNAL_URL", "").strip()
PORT = int(os.getenv("PORT", "10000"))
MAX_ITEMS = 10 # max filmików z jednego posta (karuzela IG, kilka filmów w tweecie)

# Limit wysyłki plików przez zwykłe Bot API to 50 MB – zostawiamy margines.
TG_LIMIT = 49 * 1024 * 1024

SUPPORTED = re.compile(
    r"(tiktok\.com|instagram\.com|instagr\.am|twitter\.com|x\.com|youtube\.com|youtu\.be)",
    re.IGNORECASE,
)
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}

# Pomijamy formaty oznaczone jako "watermarked" (TikTok). U innych serwisów pole
# format_note zwykle nie istnieje – "?" sprawia, że wtedy filtr przepuszcza format.
NO_WM = "[format_note!*=?watermark]"

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(Path(__file__).with_name("bot.log"), encoding="utf-8"),
    ],
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("saver")


def ydl_options(out_dir: Path) -> dict:
    opts = {
        "outtmpl": str(out_dir / "%(id)s_%(autonumber)s.%(ext)s"),
        "format": f"bv*{NO_WM}+ba/b{NO_WM}",
        # Preferuj H.264/AAC w MP4 do 1080p – odtwarza się w Telegramie na każdym urządzeniu.
        "format_sort": ["vcodec:h264", "res:1080", "acodec:aac", "ext:mp4:m4a"],
        "merge_output_format": "mp4",
        "playlistend": MAX_ITEMS,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 30,
        "retries": 3,
        "js_runtimes": {"node": {}, "deno": {}},  # rozwiązywanie zabezpieczeń YouTube
    }
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG
    if COOKIES_FILE and Path(COOKIES_FILE).is_file():
        opts["cookiefile"] = COOKIES_FILE
    return opts


def download(url: str, out_dir: Path) -> tuple[list[Path], str]:
    """Pobiera filmik(i) do out_dir. Zwraca listę plików i tytuł."""
    with YoutubeDL(ydl_options(out_dir)) as ydl:
        info = ydl.extract_info(url, download=True)
    title = (info or {}).get("title") or (info or {}).get("description") or ""
    files = sorted(p for p in out_dir.iterdir() if p.suffix.lower() in VIDEO_EXT)
    return files, title


def probe_duration(path: Path) -> float | None:
    ffprobe = Path(FFMPEG).with_name("ffprobe" + Path(FFMPEG).suffix) if FFMPEG else None
    exe = str(ffprobe) if ffprobe and ffprobe.exists() else shutil.which("ffprobe")
    if not exe:
        return None
    r = subprocess.run(
        [exe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    try:
        return float(r.stdout.strip())
    except ValueError:
        return None


def shrink(path: Path) -> Path | None:
    """Kompresuje plik tak, by zmieścił się w limicie Telegrama. None = się nie da."""
    if not FFMPEG:
        return None
    duration = probe_duration(path)
    if not duration:
        return None
    audio_kbps = 96
    video_kbps = int(TG_LIMIT * 8 * 0.92 / duration / 1000) - audio_kbps
    if video_kbps < 150:  # za długi filmik – jakość byłaby bezużyteczna
        return None
    out = path.with_name(path.stem + "_small.mp4")
    scale = "scale='min(1280,iw)':-2" if video_kbps < 1500 else "scale='min(1920,iw)':-2"
    subprocess.run(
        [FFMPEG, "-y", "-loglevel", "error", "-i", str(path),
         "-vf", scale, "-c:v", "libx264", "-preset", "veryfast",
         "-b:v", f"{video_kbps}k", "-maxrate", f"{video_kbps}k", "-bufsize", f"{video_kbps * 2}k",
         "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-movflags", "+faststart", str(out)],
        check=True,
    )
    return out if out.stat().st_size <= TG_LIMIT else None


def allowed(update: Update) -> bool:
    return not ALLOWED_USERS or (update.effective_user and update.effective_user.id in ALLOWED_USERS)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Cześć! Wyślij mi link do filmiku z TikToka, Instagrama, X (Twittera) albo YouTube, "
        "a odeślę Ci go bez watermarku.\n\n"
        f"Twoje ID: {update.effective_user.id}"
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.text:
        return
    if not allowed(update):
        await msg.reply_text("Nie masz dostępu do tego bota.")
        return

    urls = [u.rstrip(").,>]") for u in URL_RE.findall(msg.text)]
    urls = [u for u in urls if SUPPORTED.search(u)]
    if not urls:
        await msg.reply_text("Wyślij link z TikTok, Instagram, X albo YouTube.")
        return

    for url in urls:
        await process_url(update, context, url)


async def process_url(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str) -> None:
    msg = update.message
    status = await msg.reply_text("⏳ Pobieram…")
    await context.bot.send_chat_action(msg.chat_id, ChatAction.UPLOAD_VIDEO)

    with tempfile.TemporaryDirectory(prefix="saver_") as tmp:
        out_dir = Path(tmp)
        try:
            files, title = await asyncio.to_thread(download, url, out_dir)
        except Exception as e:  # yt-dlp rzuca DownloadError z czytelnym opisem
            log.warning("Download failed for %s: %s", url, e)
            await status.edit_text(f"❌ Nie udało się pobrać filmiku.\n{short_error(e)}")
            return

        if not files:
            await status.edit_text("❌ Pod tym linkiem nie znalazłem filmiku (może to zdjęcie?).")
            return

        caption = (title[:200] + "…") if len(title) > 200 else title
        sent = 0
        for path in files:
            if path.stat().st_size > TG_LIMIT:
                await status.edit_text("🗜 Filmik ma ponad 50 MB – kompresuję…")
                try:
                    small = await asyncio.to_thread(shrink, path)
                except Exception as e:
                    log.warning("Compression failed: %s", e)
                    small = None
                if not small:
                    await msg.reply_text(
                        "⚠️ Filmik jest za duży dla Telegrama (limit 50 MB) i nie da się go sensownie skompresować."
                    )
                    continue
                path = small

            await context.bot.send_chat_action(msg.chat_id, ChatAction.UPLOAD_VIDEO)
            with path.open("rb") as f:
                await msg.reply_video(
                    video=f,
                    caption=caption if sent == 0 else None,
                    supports_streaming=True,
                    read_timeout=300, write_timeout=300, connect_timeout=60,
                )
            sent += 1

    if sent:
        await status.delete()
    else:
        await status.edit_text("❌ Nie udało się wysłać filmiku.")


def short_error(e: Exception) -> str:
    text = str(e).replace("ERROR: ", "")
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    if re.search(r"login|log in|cookies|rate-limit|private|available to everyone|sign in|not a bot", text, re.IGNORECASE):
        text += "\n\nTen serwis wymaga zalogowania – dodaj plik cookies (patrz README)."
    return text[:500]


def main() -> None:
    if not TOKEN:
        raise SystemExit("Brak TELEGRAM_BOT_TOKEN – uzupełnij plik .env (patrz README.md).")
    if not FFMPEG:
        log.warning("Nie znaleziono ffmpeg – YouTube w wysokiej jakości i kompresja nie będą działać.")

    app = Application.builder().token(TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    if WEBHOOK_URL:
        # Tryb serwerowy (np. darmowy Render): Telegram sam "budzi" bota, wysyłając wiadomości na ten adres.
        log.info("Bot działa w trybie webhook: %s", WEBHOOK_URL)
        app.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path="telegram",
            webhook_url=f"{WEBHOOK_URL.rstrip('/')}/telegram",
            secret_token=hashlib.sha256(TOKEN.encode()).hexdigest()[:32],
            allowed_updates=Update.ALL_TYPES,
        )
    else:
        log.info("Bot działa. Ctrl+C aby zatrzymać.")
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
