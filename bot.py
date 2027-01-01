#!/usr/bin/env python3
"""
Axiom ElevenLabs Telugu Dubbing Bot
- Telegram long polling (run exactly one instance)
- ElevenLabs Dubbing API v2.5 only; source language auto-detected
- Telugu target (te); automatic speaker/voice handling by ElevenLabs
- Downloads the lossless dubbed audio and replaces the source audio with FFmpeg
- Original video stream is stream-copied (no video re-encoding)
- Live Telegram progress: transfer speed, ETA, and current stage

No external translation model is used. Dubbing v2.5 controls translation and voice
adaptation. Its public API does not expose a free-form style prompt for arbitrary
Tollywood joke substitutions or guaranteed word-level lip-sync.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import requests
from dotenv import load_dotenv
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from requests_toolbelt.multipart.encoder import MultipartEncoder, MultipartEncoderMonitor

load_dotenv()

# ------------------------------ Configuration ------------------------------

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY", "").strip()
ELEVENLABS_BASE_URL = os.getenv(
    "ELEVENLABS_BASE_URL", "https://api.elevenlabs.io"
).rstrip("/")
DUBBING_MODEL = os.getenv("DUBBING_MODEL", "dubbing_v2.5").strip()
TARGET_LANGUAGE = os.getenv("TARGET_LANGUAGE", "te").strip()
WORK_DIR = Path(os.getenv("WORK_DIR", "/app/data/jobs"))
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "20"))
PROJECT_POLL_SECONDS = float(os.getenv("PROJECT_POLL_SECONDS", "5"))
LANGUAGE_POLL_SECONDS = float(os.getenv("LANGUAGE_POLL_SECONDS", "8"))
MAX_JOB_SECONDS = int(os.getenv("MAX_JOB_SECONDS", "14400"))
MAX_CONCURRENT_JOBS = max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "1")))
PROGRESS_UPDATE_SECONDS = float(os.getenv("PROGRESS_UPDATE_SECONDS", "3"))
TELEGRAM_API_BASE = "https://api.telegram.org"

if not BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN is missing.")
if not ELEVENLABS_API_KEY:
    raise RuntimeError("ELEVENLABS_API_KEY is missing.")

WORK_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("axiom-dub")


# ------------------------------ Progress state ------------------------------

@dataclass
class TransferState:
    stage: str = "Starting"
    transferred: int = 0
    total: Optional[int] = None
    started_at: float = field(default_factory=time.monotonic)
    speed_bps: float = 0.0
    eta_seconds: Optional[float] = None
    detail: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock)

    def update(self, transferred: int, total: Optional[int] = None) -> None:
        now = time.monotonic()
        with self.lock:
            elapsed = max(now - self.started_at, 0.001)
            delta = max(transferred - self.transferred, 0)
            # Smoothed speed avoids wildly fluctuating Telegram status text.
            instant = delta / max(now - getattr(self, "_last_tick", self.started_at), 0.001)
            previous = self.speed_bps
            self.speed_bps = instant if previous <= 0 else (0.35 * instant + 0.65 * previous)
            self.transferred = transferred
            if total is not None and total > 0:
                self.total = total
                remaining = max(total - transferred, 0)
                self.eta_seconds = remaining / self.speed_bps if self.speed_bps > 1 else None
            self._last_tick = now

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "stage": self.stage,
                "transferred": self.transferred,
                "total": self.total,
                "speed_bps": self.speed_bps,
                "eta_seconds": self.eta_seconds,
                "detail": self.detail,
            }


def human_bytes(value: Optional[float]) -> str:
    if value is None:
        return "—"
    units = ("B", "KB", "MB", "GB", "TB")
    amount = float(value)
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} TB"


def human_time(seconds: Optional[float]) -> str:
    if seconds is None or not math.isfinite(seconds):
        return "calculating…"
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"


def progress_bar(done: int, total: Optional[int], width: int = 12) -> str:
    if not total or total <= 0:
        return "░" * width
    ratio = min(1.0, max(0.0, done / total))
    filled = int(ratio * width)
    return "█" * filled + "░" * (width - filled)


def transfer_text(state: TransferState) -> str:
    s = state.snapshot()
    pct = (100 * s["transferred"] / s["total"]) if s["total"] else None
    percent = f"{pct:.1f}%" if pct is not None else "—"
    return (
        f"{s['stage']}\n"
        f"{progress_bar(s['transferred'], s['total'])} {percent}\n"
        f"Transferred: {human_bytes(s['transferred'])}"
        + (f" / {human_bytes(s['total'])}" if s["total"] else "")
        + f"\nSpeed: {human_bytes(s['speed_bps'])}/s"
        + f"\nETA: {human_time(s['eta_seconds'])}"
        + (f"\n{s['detail']}" if s["detail"] else "")
    )


# ------------------------------ HTTP helpers ------------------------------

def eleven_headers() -> dict[str, str]:
    return {"xi-api-key": ELEVENLABS_API_KEY}


def api_json(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    url = f"{ELEVENLABS_BASE_URL}{path}"
    response = requests.request(
        method,
        url,
        headers={**eleven_headers(), **kwargs.pop("headers", {})},
        timeout=(30, 180),
        **kwargs,
    )
    if not response.ok:
        try:
            payload = response.json()
        except Exception:
            payload = response.text[:2000]
        raise RuntimeError(
            f"ElevenLabs API {response.status_code}: "
            f"{json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else payload}"
        )
    if not response.content:
        return {}
    return response.json()


def create_dubbing_project(
    source_path: Path, state: TransferState, reference: str
) -> dict[str, Any]:
    """
    Creates a v2.5 project and queues Telugu as its first language target.
    source_language is deliberately omitted so ElevenLabs auto-detects it.
    """
    state.stage = "Uploading video to ElevenLabs"
    state.transferred = 0
    state.total = source_path.stat().st_size
    state.speed_bps = 0
    state.eta_seconds = None
    state.started_at = time.monotonic()

    fields = {
        "model_id": DUBBING_MODEL,
        "target_language": TARGET_LANGUAGE,
        "reference": reference[:500],
    }
    with source_path.open("rb") as media:
        encoder = MultipartEncoder(
            fields={
                **fields,
                "file": (source_path.name, media, "application/octet-stream"),
            }
        )

        def on_upload(monitor: MultipartEncoderMonitor) -> None:
            state.update(monitor.bytes_read, monitor.len)

        monitor = MultipartEncoderMonitor(encoder, on_upload)
        response = requests.post(
            f"{ELEVENLABS_BASE_URL}/v1/dubbing/project",
            headers={
                **eleven_headers(),
                "Content-Type": monitor.content_type,
            },
            data=monitor,
            timeout=(60, 1800),
        )
    if not response.ok:
        try:
            detail = response.json()
        except Exception:
            detail = response.text[:2000]
        raise RuntimeError(f"ElevenLabs create project failed ({response.status_code}): {detail}")
    return response.json()


def get_project(project_id: str) -> dict[str, Any]:
    return api_json("GET", f"/v1/dubbing/project/{project_id}")


def create_language_target(project_id: str) -> dict[str, Any]:
    return api_json(
        "POST",
        f"/v1/dubbing/project/{project_id}/language",
        data={"target_language": TARGET_LANGUAGE},
    )


def get_language(project_id: str, language_id: str) -> dict[str, Any]:
    return api_json(
        "GET", f"/v1/dubbing/project/{project_id}/language/{language_id}"
    )


def download_signed_audio(url: str, output_path: Path, state: TransferState) -> None:
    state.stage = "Downloading dubbed lossless audio"
    state.transferred = 0
    state.total = None
    state.speed_bps = 0
    state.eta_seconds = None
    state.started_at = time.monotonic()

    with requests.get(url, stream=True, timeout=(30, 600)) as response:
        response.raise_for_status()
        total = int(response.headers.get("Content-Length", "0")) or None
        state.total = total
        written = 0
        with output_path.open("wb") as output:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                output.write(chunk)
                written += len(chunk)
                state.update(written, total)


# ------------------------------ Media processing ------------------------------

def probe_duration(path: Path) -> Optional[float]:
    command = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60, check=True)
        return float(result.stdout.strip())
    except Exception:
        return None


def mux_replacing_audio(source_video: Path, dubbed_audio: Path, output_video: Path) -> None:
    """
    Copies the original video bitstream without re-encoding and maps only the
    dubbed audio. This preserves original video quality; audio is encoded AAC
    for broad MP4 compatibility.
    """
    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(source_video),
        "-i", str(dubbed_audio),
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-map_metadata", "0",
        "-map_chapters", "0",
        "-c:v", "copy",
        "-c:a", "aac",
        "-b:a", os.getenv("OUTPUT_AUDIO_BITRATE", "256k"),
        "-movflags", "+faststart",
        "-shortest",
        str(output_video),
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=MAX_JOB_SECONDS)
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg mux failed: {(result.stderr or '')[-2500:]}")
    if not output_video.exists() or output_video.stat().st_size == 0:
        raise RuntimeError("FFmpeg produced an empty output file.")


# ------------------------------ Telegram progress ------------------------------

async def progress_ticker(
    message,
    state: TransferState,
    stop_event: asyncio.Event,
    extra: Optional[dict[str, str]] = None,
) -> None:
    last_text = ""
    while not stop_event.is_set():
        text = transfer_text(state)
        if extra:
            text += "\n\n" + "\n".join(f"{k}: {v}" for k, v in extra.items())
        if text != last_text:
            try:
                await message.edit_text(text)
            except Exception as exc:
                # Telegram raises "message is not modified" for identical content.
                if "not modified" not in str(exc).lower():
                    log.debug("Progress edit failed: %s", exc)
            last_text = text
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=PROGRESS_UPDATE_SECONDS)
        except asyncio.TimeoutError:
            pass


async def run_blocking_progress(
    message, state: TransferState, func, *args
):
    stop = asyncio.Event()
    ticker = asyncio.create_task(progress_ticker(message, state, stop))
    try:
        return await asyncio.to_thread(func, *args)
    finally:
        stop.set()
        await ticker


# ------------------------------ Job pipeline ------------------------------

async def process_video(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    media_file_id: str,
    original_name: str,
    file_size: Optional[int],
) -> None:
    chat_id = update.effective_chat.id
    status = await update.effective_message.reply_text(
        "⚡ Axiom is warming up the dubbing pipeline…"
    )
    if file_size and file_size > MAX_UPLOAD_MB * 1024 * 1024:
        await status.edit_text(
            f"File is larger than configured limit ({MAX_UPLOAD_MB} MB)."
        )
        return

    job_id = uuid.uuid4().hex[:12]
    job_dir = Path(tempfile.mkdtemp(prefix=f"{job_id}_", dir=WORK_DIR))
    safe_name = Path(original_name).name
    if not safe_name:
        safe_name = "input_video.mp4"
    source_path = job_dir / safe_name
    audio_path = job_dir / "telugu_dub.flac"
    output_path = job_dir / f"{Path(safe_name).stem}_TELUGU_DUB.mp4"

    state = TransferState(stage="Downloading video from Telegram")
    stop = asyncio.Event()
    ticker = asyncio.create_task(progress_ticker(status, state, stop))

    try:
        tg_file = await context.bot.get_file(media_file_id)
        file_url = tg_file.file_path
        if not file_url.startswith("https://"):
            file_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_url}"

        def telegram_download() -> None:
            with requests.get(file_url, stream=True, timeout=(30, 600)) as response:
                response.raise_for_status()
                total = int(response.headers.get("Content-Length", "0")) or file_size
                state.total = total
                written = 0
                with source_path.open("wb") as output:
                    for chunk in response.iter_content(1024 * 1024):
                        if chunk:
                            output.write(chunk)
                            written += len(chunk)
                            state.update(written, total)

        await asyncio.to_thread(telegram_download)
        stop.set()
        await ticker

        duration = probe_duration(source_path)
        log.info("Job %s downloaded: %s (%s sec)", job_id, source_path, duration)

        state = TransferState(stage="Uploading video to ElevenLabs")
        project = await run_blocking_progress(
            status, state, create_dubbing_project, source_path, state, f"Telegram job {job_id}"
        )
        project_id = project.get("project_id")
        if not project_id:
            raise RuntimeError(f"ElevenLabs did not return project_id: {project}")

        language_ids = project.get("language_ids") or []
        language_id = language_ids[0] if language_ids else None

        # Wait until ElevenLabs has finished preparing/transcribing the source.
        started = time.monotonic()
        while True:
            if time.monotonic() - started > MAX_JOB_SECONDS:
                raise TimeoutError("Timed out waiting for ElevenLabs project preparation.")
            state = TransferState(stage="ElevenLabs: detecting speakers and preparing source")
            project_status = await asyncio.to_thread(get_project, project_id)
            phase = project_status.get("status", "unknown")
            if phase == "ready":
                break
            if phase == "failed":
                raise RuntimeError(f"ElevenLabs source preparation failed: {project_status.get('error')}")
            await status.edit_text(
                "🎬 ElevenLabs is detecting the source language, preparing speakers and audio.\n"
                f"Project: `{project_id}`\nStatus: `{phase}`",
                parse_mode="Markdown",
            )
            await asyncio.sleep(PROJECT_POLL_SECONDS)

        if not language_id:
            language = await asyncio.to_thread(create_language_target, project_id)
            language_id = language.get("language_id")
        if not language_id:
            raise RuntimeError("ElevenLabs did not return a Telugu language_id.")

        # Poll the target; no fixed long sleep and no blocking event loop.
        while True:
            if time.monotonic() - started > MAX_JOB_SECONDS:
                raise TimeoutError("Timed out waiting for Telugu dubbing.")
            language = await asyncio.to_thread(get_language, project_id, language_id)
            phase = language.get("status", "unknown")
            if phase == "completed":
                break
            if phase == "failed":
                raise RuntimeError(f"ElevenLabs dubbing failed: {language.get('error')}")
            await status.edit_text(
                "🗣️ Telugu dubbing in progress…\n"
                f"Model: `{DUBBING_MODEL}`\n"
                f"Target: `{TARGET_LANGUAGE}`\n"
                f"Project: `{project_id}`\n"
                f"Status: `{phase}`\n"
                "ElevenLabs is handling speaker identity and timing.",
                parse_mode="Markdown",
            )
            await asyncio.sleep(LANGUAGE_POLL_SECONDS)

        # Signed output URLs expire; fetch a fresh language record before download.
        language = await asyncio.to_thread(get_language, project_id, language_id)
        outputs = language.get("outputs") or {}
        audio_url = outputs.get("lossless_audio")
        if not audio_url:
            raise RuntimeError(
                "ElevenLabs completed but did not return outputs.lossless_audio. "
                f"Available output fields: {list(outputs.keys())}"
            )

        state = TransferState(stage="Downloading dubbed audio")
        await run_blocking_progress(status, state, download_signed_audio, audio_url, audio_path, state)

        await status.edit_text(
            "🎞️ Replacing original audio with the Telugu dub…\n"
            "Video stream: copy mode (no video re-encoding)."
        )
        await asyncio.to_thread(mux_replacing_audio, source_path, audio_path, output_path)

        output_size = output_path.stat().st_size
        await status.edit_text(
            "📤 Uploading final Telugu video to Telegram…\n"
            f"Output size: {human_bytes(output_size)}"
        )
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VIDEO)
        caption = (
            "✅ Telugu dubbing complete\n"
            f"Model: {DUBBING_MODEL}\n"
            "Voice handling: ElevenLabs automatic speaker cloning\n"
            "Video: original video stream copied without re-encoding"
        )
        # Telegram cloud Bot API limits apply; large files may need a local Bot API server.
        with output_path.open("rb") as video:
            await context.bot.send_video(
                chat_id=chat_id,
                video=video,
                caption=caption,
                supports_streaming=True,
                read_timeout=900,
                write_timeout=900,
                connect_timeout=60,
                pool_timeout=60,
            )
        await status.edit_text("🔥 Fuck yeah, boss man. Telugu dub delivered.")
    except Exception as exc:
        log.exception("Job %s failed", job_id)
        try:
            await status.edit_text(f"❌ Processing failed:\n{str(exc)[:3500]}")
        except Exception:
            pass
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


# ------------------------------ Handlers ------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "⚡ ELEVENLABS TELUGU DUB BOT\n\n"
        "Send a video and it will be dubbed into Telugu using ElevenLabs Dubbing v2.5.\n"
        "• Source language: automatic detection\n"
        "• Speakers: automatic voice identity handling\n"
        "• Output: original video stream + Telugu dubbed audio\n"
        "• Progress: transfer speed and ETA\n\n"
        "Send /help for limits and commands."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Send a video as a Telegram video or document.\n\n"
        "Commands:\n/start — start bot\n/help — show help\n\n"
        "The bot uses ElevenLabs Dubbing v2.5 with target language `te`.\n"
        "The source language is auto-detected. A voice ID is not required.\n\n"
        "Note: exact word-for-word mouth synchronization and 100% identical voice "
        "reproduction cannot be guaranteed. Dubbing v2.5 preserves speaker identity, "
        "emotion and timing as supported by the service.\n\n"
        "Telegram cloud file-size limits also apply."
    )


async def media_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    media = message.video or message.document
    if not media:
        return

    filename = (
        getattr(media, "file_name", None)
        or (f"telegram_{media.file_unique_id}.mp4" if message.video else "uploaded_video.bin")
    )
    mime = getattr(media, "mime_type", None) or ""
    if message.document and not (mime.startswith("video/") or filename.lower().endswith(
        (".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".mpeg", ".mpg")
    )):
        await message.reply_text("Send a video file (MP4, MKV, MOV, WebM, AVI, or M4V).")
        return

    semaphore: asyncio.Semaphore = context.application.bot_data["job_semaphore"]
    if semaphore.locked():
        await message.reply_text("⏳ Another dubbing job is running. Try again shortly.")
        return

    async with semaphore:
        await process_video(
            update,
            context,
            media.file_id,
            filename,
            getattr(media, "file_size", None),
        )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Unhandled Telegram error: %s", context.error, exc_info=context.error)


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).concurrent_updates(False).build()
    app.bot_data["job_semaphore"] = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.ALL, media_handler))
    app.add_error_handler(error_handler)

    log.info("Starting Axiom ElevenLabs Dubbing v2.5 bot (single polling instance).")
    app.run_polling(
        drop_pending_updates=False,
        allowed_updates=Update.ALL_TYPES,
        close_loop=True,
    )


if __name__ == "__main__":
    main()
