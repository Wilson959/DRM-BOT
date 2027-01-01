"""Automatic source-language -> Telugu Telegram video dubbing bot using ElevenLabs Dubbing v2.5.

The Dubbing API performs multilingual transcription/translation, speaker-aware
voice preservation/cloning, and dialogue timing. No fixed ELEVENLABS_VOICE_ID,
Whisper model, manual segment TTS, or hand-built speaker map is required.

Use only media and voices you own or are authorized to process.
"""
from __future__ import annotations

import asyncio
import logging
import json
import mimetypes
import os
import shutil
import subprocess
import tempfile
import time
import sqlite3
import contextvars
import re
from pathlib import Path
from typing import Awaitable, Callable
from telegram.error import Conflict, TelegramError
from urllib.parse import urlparse

import aiohttp
from dotenv import load_dotenv
from cryptography.fernet import Fernet, InvalidToken

# Load local .env before importing CBGram so CBGRAM_RUST_CORE is honored.
load_dotenv()

try:
    from cbgram import Client as CBGramClient
except ImportError:
    CBGramClient = None
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

BUILD_VERSION = "2027-01-01-axiom-keypool-v4"

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("ta-te-dubber")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CBGRAM_API_ID = (os.getenv("CBGRAM_API_ID") or os.getenv("API_ID") or "").strip()
CBGRAM_API_HASH = (os.getenv("CBGRAM_API_HASH") or os.getenv("API_HASH") or "").strip()
CBGRAM_ENABLED = bool(CBGRAM_API_ID and CBGRAM_API_HASH)
cbgram_client = None
ELEVENLABS_BASE_URL = os.getenv("ELEVENLABS_BASE_URL", "https://api.elevenlabs.io").rstrip("/")
DUBBING_MODEL = os.getenv("DUBBING_MODEL", "dubbing_v2.5").strip()
TARGET_LANGUAGE = os.getenv("TARGET_LANGUAGE", "te").strip()
# Dubbing v2.5 automatically clones speaker identity and preserves emotion/full mix.
# Custom transcript/translation injection through the API is Enterprise-only; no OpenAI is used.
KEY_STORE_PATH = Path(os.getenv("KEY_STORE_PATH", "/var/data/elevenlabs_keys.db"))
KEY_STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
# Prefer an explicitly supplied secret. Otherwise load/create a persistent key
# beside the SQLite vault so Render restarts do not rotate the encryption key.
KEY_ENCRYPTION_KEY_FILE = Path(
    os.getenv("KEY_ENCRYPTION_KEY_FILE", str(KEY_STORE_PATH.with_name(".elevenlabs_fernet.key")))
)
KEY_ENCRYPTION_KEY = os.getenv("KEY_ENCRYPTION_KEY", "").strip()
if not KEY_ENCRYPTION_KEY:
    if KEY_ENCRYPTION_KEY_FILE.exists():
        KEY_ENCRYPTION_KEY = KEY_ENCRYPTION_KEY_FILE.read_text(encoding="utf-8").strip()
    else:
        # Never silently replace a key when encrypted API-key rows already exist.
        if KEY_STORE_PATH.exists() and KEY_STORE_PATH.stat().st_size:
            try:
                with sqlite3.connect(f"file:{KEY_STORE_PATH}?mode=ro", uri=True, timeout=5) as _db:
                    _tables = {row[0] for row in _db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    _has_saved_keys = (
                        "api_keys" in _tables
                        and _db.execute("SELECT 1 FROM api_keys LIMIT 1").fetchone() is not None
                    )
            except sqlite3.Error:
                _has_saved_keys = False
            if _has_saved_keys:
                raise RuntimeError(
                    "Encrypted ElevenLabs keys already exist, but the encryption key is missing. "
                    "Restore the original KEY_ENCRYPTION_KEY; do not generate a replacement."
                )
        KEY_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")
        KEY_ENCRYPTION_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(KEY_ENCRYPTION_KEY_FILE), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as _key_file:
                _key_file.write(KEY_ENCRYPTION_KEY + "\n")
                _key_file.flush()
                os.fsync(_key_file.fileno())
        except FileExistsError:
            # Another worker may have created it during startup; use that exact key.
            KEY_ENCRYPTION_KEY = KEY_ENCRYPTION_KEY_FILE.read_text(encoding="utf-8").strip()
        log.info("Generated persistent Fernet key at %s; back it up securely.", KEY_ENCRYPTION_KEY_FILE)
try:
    KEY_CIPHER = Fernet(KEY_ENCRYPTION_KEY.encode("ascii"))
except Exception as exc:
    raise RuntimeError(
        "Encryption key is invalid. Set KEY_ENCRYPTION_KEY to a valid Fernet key "
        "or remove the malformed key file only if no encrypted keys are stored."
    ) from exc
ACTIVE_API_KEY: contextvars.ContextVar[str] = contextvars.ContextVar("active_elevenlabs_api_key", default="")
POLL_INTERVAL_SECONDS = max(3, int(os.getenv("POLL_INTERVAL_SECONDS", "8")))
MAX_CONCURRENT_JOBS = max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "2")))
JOB_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
BOT_MODE = os.getenv("BOT_MODE", "webhook").strip().lower()
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "telegram-webhook").strip().strip("/")
WEBHOOK_SECRET_TOKEN = os.getenv("WEBHOOK_SECRET_TOKEN", "").strip()
PORT = int(os.getenv("PORT", "10000"))
MAX_JOB_WAIT_SECONDS = max(300, int(os.getenv("MAX_JOB_WAIT_SECONDS", "14400")))
MAX_VIDEO_MB = int(os.getenv("MAX_VIDEO_MB", "1800" if CBGRAM_ENABLED else "20"))
MAX_DURATION_SECONDS = int(os.getenv("MAX_DURATION_SECONDS", "10800"))
TELEGRAM_UPLOAD_LIMIT_MB = int(os.getenv("TELEGRAM_UPLOAD_LIMIT_MB", "1900" if CBGRAM_ENABLED else "45"))
KEY_ADMIN_IDS = {int(x.strip()) for x in os.getenv("KEY_ADMIN_IDS", "").split(",") if x.strip().isdigit()}
ALLOWED_USER_IDS = {
    int(x.strip()) for x in os.getenv("ALLOWED_USER_IDS", "").split(",")
    if x.strip().isdigit()
}
TEMP_ROOT = Path(os.getenv("TEMP_DIR", "/tmp/ta_te_dubber"))
TEMP_ROOT.mkdir(parents=True, exist_ok=True)

if not BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN is required.")
if bool(CBGRAM_API_ID) != bool(CBGRAM_API_HASH):
    raise RuntimeError("Set both CBGRAM_API_ID and CBGRAM_API_HASH, or leave both empty.")
if CBGRAM_ENABLED and CBGramClient is None:
    raise RuntimeError("CBGram credentials are set but cbgram is not installed. Add cbgram to requirements.txt.")
if DUBBING_MODEL not in {"dubbing_v2.5", "dubbing_v2", "dubbing_v1"}:
    raise RuntimeError("DUBBING_MODEL must be dubbing_v2.5, dubbing_v2, or dubbing_v1.")
for binary in ("ffmpeg", "ffprobe"):
    if not shutil.which(binary):
        raise RuntimeError(f"{binary} is not installed or not on PATH.")

class ElevenLabsAPIError(RuntimeError):
    def __init__(self, status: int, detail: str):
        self.status = status
        self.detail = detail
        super().__init__(f"ElevenLabs API error {status}: {detail}")


ProgressCallback = Callable[[str], Awaitable[None]]
API_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=120, sock_connect=120, sock_read=1800)


async def post_init(application: Application) -> None:
    """Start the optional MTProto transfer client once per Render instance."""
    global cbgram_client
    if not CBGRAM_ENABLED:
        log.warning(
            "CBGram transfers are disabled; using Telegram Bot API fallback. "
            "For larger files configure CBGRAM_API_ID and CBGRAM_API_HASH."
        )
        return
    cbgram_client = CBGramClient(
        "telugu_dubber_transfer",
        api_id=int(CBGRAM_API_ID),
        api_hash=CBGRAM_API_HASH,
        bot_token=BOT_TOKEN,
        in_memory=True,
    )
    await cbgram_client.start()
    log.info("CBGram MTProto transfer client started; Rust core enabled=%s", os.getenv("CBGRAM_RUST_CORE", "1"))


async def post_shutdown(application: Application) -> None:
    global cbgram_client
    if cbgram_client is not None:
        try:
            await cbgram_client.stop()
        finally:
            cbgram_client = None


def run_cmd(args: list[str], timeout: int = 3600) -> None:
    proc = subprocess.run(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=timeout,
    )
    if proc.returncode:
        tail = (proc.stderr or proc.stdout)[-5000:]
        raise RuntimeError(f"FFmpeg command failed ({proc.returncode}).\n{tail}")


def probe_media(path: Path) -> dict:
    import json
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,width,height", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=90,
    )
    if proc.returncode:
        raise RuntimeError("Could not inspect the uploaded video with ffprobe.")
    data = json.loads(proc.stdout or "{}")
    duration = float(data.get("format", {}).get("duration") or 0)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        raise RuntimeError("The uploaded file does not contain a video stream.")
    if duration <= 0:
        raise RuntimeError("The video duration could not be detected.")
    if duration > MAX_DURATION_SECONDS:
        raise RuntimeError(
            f"Video is {duration / 60:.1f} minutes; configured limit is "
            f"{MAX_DURATION_SECONDS / 60:.0f} minutes."
        )
    return {"duration": duration, "width": video.get("width"), "height": video.get("height"), "has_audio": any(s.get("codec_type") == "audio" for s in streams)}


def api_headers() -> dict[str, str]:
    key = ACTIVE_API_KEY.get()
    if not key:
        raise RuntimeError("No active ElevenLabs API key selected. Add one with /addkey in Telegram.")
    return {"xi-api-key": key, "Accept": "application/json"}


class KeyPool:
    """Encrypted SQLite key vault. Keys are never written to logs or plaintext files."""
    def __init__(self, path: Path):
        self.path = path
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS api_keys (id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT NOT NULL, secret BLOB NOT NULL, tier TEXT, used INTEGER, limit_value INTEGER, remaining INTEGER, status TEXT NOT NULL DEFAULT 'active', added_at INTEGER NOT NULL)")
            db.commit()

    def add(self, key: str, subscription: dict) -> int:
        encrypted = KEY_CIPHER.encrypt(key.encode())
        used, limit_value, remaining, tier = quota_values(subscription)
        with sqlite3.connect(self.path) as db:
            cur = db.execute("INSERT INTO api_keys(label,secret,tier,used,limit_value,remaining,status,added_at) VALUES(?,?,?,?,?,?,?,?)",
                (f"Key-{int(time.time())}", encrypted, tier, used, limit_value, remaining, "active", int(time.time())))
            db.commit()
            return int(cur.lastrowid)

    def rows(self, include_zero: bool = False) -> list[dict]:
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            query = "SELECT * FROM api_keys" if include_zero else "SELECT * FROM api_keys WHERE status='active' AND remaining>0"
            records = [dict(r) for r in db.execute(query).fetchall()]
        for row in records:
            try:
                row["api_key"] = KEY_CIPHER.decrypt(row["secret"]).decode()
            except (InvalidToken, Exception):
                row["api_key"] = ""
        return [r for r in records if r.get("api_key")]

    def update_quota(self, key_id: int, subscription: dict) -> int:
        used, limit_value, remaining, tier = quota_values(subscription)
        with sqlite3.connect(self.path) as db:
            if remaining <= 0:
                db.execute("DELETE FROM api_keys WHERE id=?", (key_id,))
            else:
                db.execute("UPDATE api_keys SET tier=?,used=?,limit_value=?,remaining=?,status='active' WHERE id=?",
                           (tier, used, limit_value, remaining, key_id))
            db.commit()
        return remaining

    def remove(self, key_id: int) -> bool:
        with sqlite3.connect(self.path) as db:
            cur = db.execute("DELETE FROM api_keys WHERE id=?", (key_id,))
            db.commit()
            return cur.rowcount > 0


def quota_values(data: dict) -> tuple[int, int, int, str]:
    """Use explicit credit fields when present; otherwise expose subscription quota units."""
    def number(value: object) -> int:
        if value is None:
            return 0
        if isinstance(value, str):
            value = value.replace(",", "").strip()
        return int(value)
    tier = str(data.get("tier") or "unknown")
    used = number(data.get("credits_used", data.get("character_count", 0)))
    limit_value = number(data.get("credit_limit", data.get("character_limit", 0)))
    direct = data.get("credits_remaining", data.get("remaining_credits"))
    remaining = number(direct) if direct is not None else max(0, limit_value - used)
    return used, limit_value, remaining, tier


KEY_POOL = KeyPool(KEY_STORE_PATH)


async def fetch_subscription(api_key: str) -> dict:
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(f"{ELEVENLABS_BASE_URL}/v1/user/subscription", headers={"xi-api-key": api_key, "Accept": "application/json"}) as resp:
            raw = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"ElevenLabs key validation failed ({resp.status}): {raw[:500]}")
            return json.loads(raw or "{}")


async def refresh_key_pool() -> list[dict]:
    refreshed = []
    for row in KEY_POOL.rows():
        try:
            sub = await fetch_subscription(row["api_key"])
            remaining = KEY_POOL.update_quota(row["id"], sub)
            if remaining > 0:
                row.update({"remaining": remaining, "tier": sub.get("tier", row.get("tier", "unknown"))})
                refreshed.append(row)
        except Exception as exc:
            log.warning("Could not refresh an ElevenLabs key's quota: %s", exc)
    return sorted(refreshed, key=lambda item: item.get("remaining", 0), reverse=True)


async def read_api_response(resp: aiohttp.ClientResponse) -> dict:
    raw = await resp.text()
    if resp.status >= 400:
        try:
            import json
            parsed = json.loads(raw)
            detail = parsed.get("detail") or parsed.get("message") or parsed
        except Exception:
            detail = raw[:2500]
        raise ElevenLabsAPIError(resp.status, str(detail))
    try:
        import json
        return json.loads(raw) if raw else {}
    except Exception as exc:
        raise RuntimeError(f"ElevenLabs returned invalid JSON: {raw[:1000]}") from exc


async def create_dubbing_project(session: aiohttp.ClientSession, video_path: Path) -> dict:
    """Create the source project only; source_language is omitted for auto-detection."""
    form = aiohttp.FormData()
    content_type = mimetypes.guess_type(video_path.name)[0] or "application/octet-stream"
    form.add_field("model_id", DUBBING_MODEL)
    form.add_field("reference", f"Native Telugu adaptation {int(time.time())}")
    url = f"{ELEVENLABS_BASE_URL}/v1/dubbing/project"
    with video_path.open("rb") as video_handle:
        form.add_field("file", video_handle, filename=video_path.name, content_type=content_type)
        async with session.post(url, headers=api_headers(), data=form) as resp:
            return await read_api_response(resp)


async def create_language_target(
    session: aiohttp.ClientSession, project_id: str,
) -> dict:
    """Queue the Telugu target using the documented Dubbing v2.5 request fields."""
    payload = {"target_language": TARGET_LANGUAGE}
    url = f"{ELEVENLABS_BASE_URL}/v1/dubbing/project/{project_id}/language"
    async with session.post(url, headers={**api_headers(), "Content-Type": "application/json"}, json=payload) as resp:
        return await read_api_response(resp)


async def get_language_target(
    session: aiohttp.ClientSession, project_id: str, language_id: str
) -> dict:
    url = f"{ELEVENLABS_BASE_URL}/v1/dubbing/project/{project_id}/language/{language_id}"
    async with session.get(url, headers=api_headers()) as resp:
        return await read_api_response(resp)


async def get_source_transcript(session: aiohttp.ClientSession, project_id: str) -> dict:
    url = f"{ELEVENLABS_BASE_URL}/v1/dubbing/project/{project_id}/transcript"
    async with session.get(url, headers=api_headers()) as resp:
        return await read_api_response(resp)


async def poll_project_ready(
    session: aiohttp.ClientSession, project_id: str, progress: ProgressCallback
) -> dict:
    started = time.monotonic()
    last = None
    while True:
        if time.monotonic() - started > MAX_JOB_WAIT_SECONDS:
            raise TimeoutError(f"ElevenLabs source transcription timed out. Project ID: {project_id}")
        url = f"{ELEVENLABS_BASE_URL}/v1/dubbing/project/{project_id}"
        async with session.get(url, headers=api_headers()) as resp:
            project = await read_api_response(resp)
        status = str(project.get("status") or "unknown").lower()
        if status == "ready":
            return project
        if status in {"failed", "rejected"}:
            raise RuntimeError(f"ElevenLabs source preparation {status}: {project.get('error') or project}")
        label = "🧠 Transcribing and detecting the original language…" if status in {"queued", "preparing"} else f"🧠 Source preparation: {status}"
        if label != last:
            await progress(label)
            last = label
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


async def poll_language_ready(
    session: aiohttp.ClientSession, project_id: str, language_id: str,
    progress: ProgressCallback,
) -> dict:
    started = time.monotonic()
    last = None
    while True:
        if time.monotonic() - started > MAX_JOB_WAIT_SECONDS:
            raise TimeoutError(f"Telugu dubbing timed out. Project ID: {project_id}")
        target = await get_language_target(session, project_id, language_id)
        status = str(target.get("status") or "unknown").lower()
        if status == "completed":
            return target
        if status in {"failed", "stale"}:
            raise RuntimeError(f"Telugu dubbing {status}: {target.get('error') or target.get('warnings') or target}")
        label = "🎙️ Generating Telugu performance · speaker voice matching and timing…" if status in {"queued", "processing"} else f"🎙️ Telugu dubbing status: {status}"
        if label != last:
            await progress(label)
            last = label
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


async def download_url(
    session: aiohttp.ClientSession,
    url: str,
    destination: Path,
    progress: ProgressCallback,
    label: str,
) -> None:
    """Download signed ElevenLabs output URL and report real byte progress."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise RuntimeError(f"Refusing non-HTTPS {label} download URL.")
    async with session.get(url) as resp:
        if resp.status >= 400:
            body = (await resp.text())[:1200]
            raise RuntimeError(f"Could not download {label} ({resp.status}): {body}")
        total = int(resp.headers.get("Content-Length") or 0)
        downloaded = 0
        last_update = time.monotonic()
        with destination.open("wb") as out:
            async for chunk in resp.content.iter_chunked(1024 * 1024):
                out.write(chunk)
                downloaded += len(chunk)
                now = time.monotonic()
                if now - last_update >= 2:
                    if total:
                        await progress(
                            f"📥 Downloading {label}: {downloaded / total * 100:.1f}% "
                            f"({downloaded / 1048576:.1f}/{total / 1048576:.1f} MB)"
                        )
                    else:
                        await progress(f"📥 Downloading {label}: {downloaded / 1048576:.1f} MB")
                    last_update = now
        if destination.stat().st_size == 0:
            raise RuntimeError(f"ElevenLabs returned an empty {label} file.")


def mux_dubbed_audio(source_video: Path, dubbed_audio: Path, output: Path, keep_original_audio: bool = True) -> None:
    """Copy the source video and retain its original audio as a selectable track."""
    args = ["ffmpeg", "-y", "-i", str(source_video), "-i", str(dubbed_audio),
            "-map", "0:v:0", "-map", "1:a:0"]
    if keep_original_audio:
        args += ["-map", "0:a:0?"]
    args += ["-c:v", "copy", "-c:a:0", "aac", "-b:a:0", "256k", "-ar:a:0", "48000",
             "-metadata:s:a:0", "title=Telugu Dub", "-metadata:s:a:0", "language=tel",
             "-disposition:a:0", "default"]
    if keep_original_audio:
        args += ["-c:a:1", "copy", "-metadata:s:a:1", "title=Original Audio", "-disposition:a:1", "0"]
    args += ["-map_metadata", "0", "-movflags", "+faststart", str(output)]
    run_cmd(args, timeout=7200)



def convert_vtt_to_srt(vtt_path: Path, srt_path: Path) -> bool:
    if not vtt_path.exists() or vtt_path.stat().st_size == 0:
        return False
    try:
        run_cmd(["ffmpeg", "-y", "-i", str(vtt_path), str(srt_path)], timeout=300)
        return srt_path.exists() and srt_path.stat().st_size > 0
    except Exception:
        # Telegram can also deliver WebVTT directly if FFmpeg subtitle conversion fails.
        return False


async def process_video(
    source: Path, work: Path, progress: ProgressCallback
) -> tuple[Path, Path | None, dict]:
    meta = await asyncio.to_thread(probe_media, source)
    await progress(
        f"📹 Video checked: {meta['width']}×{meta['height']} · {meta['duration'] / 60:.1f} min\n"
        "🔎 Automatic language and speaker detection enabled"
    )

    async with aiohttp.ClientSession(timeout=API_TIMEOUT) as session:
        await progress("🔐 Checking stored ElevenLabs accounts and available quota…")
        candidates = await refresh_key_pool()
        if not candidates:
            raise RuntimeError("No healthy ElevenLabs keys with remaining quota. Send /addkey YOUR_API_KEY to add an account.")
        project = None
        last_error = None
        required_credits = None
        for candidate in candidates:
            if required_credits is not None and int(candidate.get("remaining", 0)) < required_credits:
                continue
            ACTIVE_API_KEY.set(candidate["api_key"])
            try:
                await progress(f"🔑 Trying {candidate.get('tier','account')} account · reported remaining quota: {candidate.get('remaining',0):,}")
                project = await create_dubbing_project(session, source)
                break
            except ElevenLabsAPIError as exc:
                last_error = exc
                # An insufficient-credit response means this account cannot start this job.
                if exc.status in {400, 402, 403, 422, 429} and re.search(r"credit|quota|limit|balance", exc.detail, re.I):
                    required_match = re.search(r"([\d,]+)\s+credits?\s+(?:are\s+)?required", exc.detail, re.I)
                    if required_match:
                        required_credits = int(required_match.group(1).replace(",", ""))
                    log.warning("Selected ElevenLabs account cannot start this dubbing job; trying another stored account.")
                    try:
                        refreshed = await fetch_subscription(candidate["api_key"])
                        KEY_POOL.update_quota(candidate["id"], refreshed)
                    except Exception:
                        pass
                    continue
                raise
        if project is None:
            raise RuntimeError(f"No stored account could start this dubbing job. Last API response: {last_error}")
        project_id = project.get("project_id")
        if not project_id:
            raise RuntimeError(f"ElevenLabs did not return project_id: {project}")
        await progress(f"✅ Project created: {project_id}\n🧠 Waiting for source transcription and language detection…")
        await poll_project_ready(session, project_id, progress)

        transcript = await get_source_transcript(session, project_id)
        detected_language = str(transcript.get("language") or project.get("source_language") or "unknown")
        await progress(f"🌐 Original language detected: {detected_language} · Telugu target: te")

        # No third-party LLM is called. ElevenLabs Dubbing v2.5 supplies its own
        # meaning-aware localization, automatic speaker cloning and full-mix preservation.
        # Bespoke punchline rewrites/custom Telugu transcript injection require an Enterprise
        # workspace API or a human-edited script; the public self-serve API cannot accept it.
        await progress("🎭 Localizing Telugu dialogue with ElevenLabs Dubbing v2.5 · preserving speaker performance and full mix…")
        target = await create_language_target(session, project_id)
        human_adaptation_used = False
        language_id = target.get("language_id")
        if not language_id:
            raise RuntimeError(f"ElevenLabs did not return language_id: {target}")
        target = await poll_language_ready(session, project_id, language_id, progress)
        outputs = target.get("outputs") or {}
        audio_url = outputs.get("lossless_audio")
        subtitles_url = outputs.get("subtitles")
        if not audio_url:
            raise RuntimeError(f"Dub completed but no lossless_audio URL was returned: {target}")

        dubbed_audio = work / "telugu_dubbed.flac"
        await progress("⬇️ Telugu dub completed. Downloading synchronized audio mix…")
        await download_url(session, audio_url, dubbed_audio, progress, "Telugu audio")
        srt_path: Path | None = None
        if subtitles_url:
            vtt_path = work / "telugu_subtitles.vtt"
            await download_url(session, subtitles_url, vtt_path, progress, "Telugu subtitles")
            candidate = work / "telugu_subtitles.srt"
            srt_path = candidate if await asyncio.to_thread(convert_vtt_to_srt, vtt_path, candidate) else vtt_path

    output = work / "telugu_dubbed.mp4"
    await progress("🎬 Muxing Telugu dub while preserving original video and original audio track…")
    await asyncio.to_thread(mux_dubbed_audio, source, dubbed_audio, output, meta["has_audio"])
    return output, srt_path, {
        "project_id": project_id, "language_id": language_id,
        "source_language": detected_language, "target_language": TARGET_LANGUAGE,
        "human_adaptation": human_adaptation_used,
        "translation_mode": "ElevenLabs native localization; custom script editing requires Enterprise API",
        "original_audio_preserved": bool(meta["has_audio"]),
        "warnings": target.get("warnings") or [],
    }


async def send_video_with_progress(
    bot, chat_id: int, path: Path, caption: str, progress: ProgressCallback
) -> None:
    """Stream multipart upload to Telegram and report actual transfer speed."""
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendVideo"
    boundary = aiohttp.MultipartWriter("form-data")
    for name, value in (("chat_id", str(chat_id)), ("caption", caption), ("supports_streaming", "true")):
        part = aiohttp.payload.StringPayload(value)
        part.set_content_disposition("form-data", name=name)
        boundary.append_payload(part)

    # AsyncIterablePayload is a concrete aiohttp payload implementation.
    # Do not subclass abstract Payload: aiohttp 3.13 requires decode() too.
    async def file_chunks():
        sent = 0
        last_update = time.monotonic()
        last_bytes = 0
        file_size = path.stat().st_size

        with path.open("rb") as handle:
            while True:
                chunk = await asyncio.to_thread(handle.read, 1024 * 1024)
                if not chunk:
                    break
                sent += len(chunk)
                now = time.monotonic()
                if now - last_update >= 2 or sent >= file_size:
                    elapsed = max(0.001, now - last_update)
                    speed = (sent - last_bytes) / elapsed / 1048576
                    pct = sent * 100 / max(1, file_size)
                    await progress(
                        f"📤 Uploading dubbed MP4: {pct:.1f}% · {speed:.2f} MB/s"
                    )
                    last_update, last_bytes = now, sent
                yield chunk

    video_part = aiohttp.payload.AsyncIterablePayload(
        file_chunks(), content_type="video/mp4"
    )
    video_part.set_content_disposition("form-data", name="video", filename="auto_to_telugu_dub.mp4")
    boundary.append_payload(video_part)
    timeout = aiohttp.ClientTimeout(total=None, connect=120, sock_connect=120, sock_read=1800)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, data=boundary) as resp:
            body = await resp.json(content_type=None)
            if resp.status >= 400 or not body.get("ok"):
                raise RuntimeError(f"Telegram video upload failed: {body}")
    await progress("✅ MP4 uploaded to Telegram.")


async def download_source_video(update: Update, media, destination: Path, progress: ProgressCallback, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Use CBGram MTProto/Rust transfer when configured; otherwise Bot API."""
    if cbgram_client is not None:
        message_id = update.effective_message.message_id
        source_message = await cbgram_client.get_messages(
            update.effective_chat.id, message_id
        )
        if not source_message:
            raise RuntimeError("CBGram could not retrieve the uploaded Telegram message.")

        async def cb_progress(current: int, total: int, *args) -> None:
            pct = current * 100 / total if total else 0
            await progress(
                f"📥 Downloading through CBGram: {pct:.1f}% "
                f"({current / 1048576:.1f}/{max(total, 1) / 1048576:.1f} MB)"
            )

        await source_message.download(file_name=str(destination), progress=cb_progress)
        return

    tg_file = await context.bot.get_file(media.file_id)
    await tg_file.download_to_drive(custom_path=str(destination))


async def upload_video_file(chat_id: int, path: Path, caption: str, progress: ProgressCallback, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Upload with CBGram when configured; keep the Bot API streaming fallback."""
    if cbgram_client is None:
        await send_video_with_progress(context.bot, chat_id, path, caption, progress)
        return

    async def cb_progress(current: int, total: int, *args) -> None:
        pct = current * 100 / total if total else 0
        await progress(
            f"📤 Uploading through CBGram: {pct:.1f}% "
            f"({current / 1048576:.1f}/{max(total, 1) / 1048576:.1f} MB)"
        )

    await cbgram_client.send_video(
        chat_id=chat_id,
        video=str(path),
        caption=caption,
        supports_streaming=True,
        progress=cb_progress,
    )
    await progress("✅ MP4 uploaded through CBGram MTProto.")


def authorized(update: Update) -> bool:
    return not ALLOWED_USER_IDS or bool(
        update.effective_user and update.effective_user.id in ALLOWED_USER_IDS
    )


def key_admin(update: Update) -> bool:
    return bool(update.effective_user and KEY_ADMIN_IDS and update.effective_user.id in KEY_ADMIN_IDS)


async def progress_editor(message, text: str) -> None:
    try:
        await message.edit_text(text[:4000])
    except Exception:
        pass


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    await update.message.reply_text(
        "🎬 *Automatic → Telugu Video Dubbing Bot*\n\n"
        "Upload a video in any supported language. The bot detects the source language, transcribes dialogue, "
        "uses ElevenLabs Dubbing v2.5 for Telugu localization, automatic speaker voice cloning and full-mix preservation. "
        "The bot returns a dubbed MP4 and subtitles when available.\n\n"
        "*Automatic features*\n"
        "• No fixed ELEVENLABS_VOICE_ID\n"
        "• Meaning-aware Telugu localization; custom joke/punchline rewrites require Enterprise transcript editing or a human-reviewed script\n"
        "• Original audio is retained as a selectable secondary track\n"
        "• Voice cloning strength is configurable; exact acoustic identity is not guaranteed\n"
        "• Live job-stage updates and real upload percentage/speed\n\n"
        "Commands: /start · /help · /cancel · /addkey or /api · /keys · /removekey",
        parse_mode="Markdown",
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start(update, context)


async def addkey_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not key_admin(update) or not update.effective_message:
        if update.effective_message:
            await update.effective_message.reply_text("Key management disabled. Set KEY_ADMIN_IDS in Render to your Telegram numeric user ID.")
        return
    if not update.effective_chat or update.effective_chat.type != "private":
        await update.effective_message.reply_text("Send API keys only in a private chat with this bot.")
        return
    # Delete the incoming message quickly so the API key is not left in chat history.
    key_parts = list(context.args)
    if len(key_parts) >= 2 and key_parts[0].lower() == "eleven" and key_parts[1].lower() in {"lab", "labs", "elevenlabs"}:
        key_parts = key_parts[2:]
    elif key_parts and key_parts[0].lower() in {"eleven", "elevenlabs", "lab"}:
        key_parts = key_parts[1:]
    supplied = " ".join(key_parts).strip()
    try:
        await update.effective_message.delete()
    except Exception:
        pass
    if not supplied or len(supplied) < 20:
        await context.bot.send_message(update.effective_chat.id, "Usage: /addkey YOUR_ELEVENLABS_API_KEY (send only in a private chat).")
        return
    try:
        subscription = await fetch_subscription(supplied)
        used, limit_value, remaining, tier = quota_values(subscription)
        if remaining <= 0:
            await context.bot.send_message(update.effective_chat.id, "That account reports zero remaining quota; key was not stored.")
            return
        key_id = KEY_POOL.add(supplied, subscription)
        await context.bot.send_message(update.effective_chat.id,
            f"✅ ElevenLabs key stored encrypted on VPS. ID: {key_id} · Tier: {tier} · Used: {used:,}/{limit_value:,} · Remaining reported quota: {remaining:,}")
    except Exception as exc:
        await context.bot.send_message(update.effective_chat.id, f"❌ Key validation failed: {str(exc)[:700]}")


async def keys_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not key_admin(update):
        return
    rows = await refresh_key_pool()
    if not rows:
        await update.message.reply_text("No active ElevenLabs keys. Add one with /addkey YOUR_API_KEY.")
        return
    lines = [f"{r['id']}. {r.get('tier','unknown')} · reported remaining quota {int(r.get('remaining',0)):,}" for r in rows]
    await update.message.reply_text("🔐 Stored ElevenLabs keys (keys on the same account share quota)\n" + "\n".join(lines))


async def removekey_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not key_admin(update):
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /removekey KEY_ID")
        return
    removed = KEY_POOL.remove(int(context.args[0]))
    await update.message.reply_text("🗑️ Key removed from encrypted VPS storage." if removed else "Key ID not found.")


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    task = context.user_data.get("job_task")
    if task and not task.done():
        task.cancel()
        await update.message.reply_text("🛑 Cancellation requested.")
    else:
        await update.message.reply_text("There is no active job.")


async def video_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await update.message.reply_text("You are not authorized to use this bot.")
        return
    existing = context.user_data.get("job_task")
    if existing and not existing.done():
        await update.message.reply_text("You already have a video processing. Use /cancel first.")
        return

    message = update.message
    media = message.video or (
        message.document if message.document and
        (message.document.mime_type or "").startswith("video/") else None
    )
    if not media:
        await message.reply_text("Please upload a video file (MP4 recommended).")
        return
    size = media.file_size or 0
    if size > MAX_VIDEO_MB * 1024 * 1024:
        await message.reply_text(f"File exceeds configured limit: {MAX_VIDEO_MB} MB.")
        return
    status = await message.reply_text("📥 Video received. Starting dubbing job…")
    task = context.application.create_task(
        run_job(update, context, media, status),
        update=update,
        name=f"dub-job-{update.effective_user.id if update.effective_user else 'unknown'}",
    )
    context.user_data["job_task"] = task


async def run_job(update: Update, context: ContextTypes.DEFAULT_TYPE, media, status) -> None:
    async with JOB_SEMAPHORE:
        await _run_job_inner(update, context, media, status)


async def _run_job_inner(update: Update, context: ContextTypes.DEFAULT_TYPE, media, status) -> None:
    work = Path(tempfile.mkdtemp(prefix="job_", dir=TEMP_ROOT))
    last = {"text": "", "time": 0.0}

    async def progress(text: str) -> None:
        now = time.monotonic()
        if text == last["text"] or now - last["time"] < 1.2:
            return
        last["text"], last["time"] = text, now
        await progress_editor(status, text)

    try:
        await progress("📥 Downloading video from Telegram…")
        original_name = getattr(media, "file_name", None) or "source_video.mp4"
        extension = Path(original_name).suffix.lower()
        if not extension or len(extension) > 10:
            extension = ".mp4"
        source = work / f"source_video{extension}"
        await download_source_video(update, media, source, progress, context)
        if source.stat().st_size > MAX_VIDEO_MB * 1024 * 1024:
            raise RuntimeError("Downloaded video exceeds configured size limit.")

        output, subtitles, metadata = await process_video(source, work, progress)
        # Refresh the selected account after the job; zero-quota keys are deleted from the vault.
        try:
            active = ACTIVE_API_KEY.get()
            if active:
                sub = await fetch_subscription(active)
                for row in KEY_POOL.rows(include_zero=True):
                    if row.get("api_key") == active:
                        KEY_POOL.update_quota(row["id"], sub)
                        break
        except Exception as quota_exc:
            log.warning("Post-job quota refresh failed: %s", quota_exc)
        output_mb = output.stat().st_size / 1048576
        if output_mb > TELEGRAM_UPLOAD_LIMIT_MB:
            raise RuntimeError(
                f"Rendered MP4 is {output_mb:.0f} MB, above configured Telegram upload "
                f"limit ({TELEGRAM_UPLOAD_LIMIT_MB} MB)."
            )
        warnings = metadata.get("warnings") or []
        await upload_video_file(
            update.effective_chat.id,
            output,
            f"✅ {metadata.get('source_language', 'Source')} → Telugu · automatic speaker voice cloning · original mix retained",
            progress,
            context,
        )
        if subtitles and subtitles.exists():
            if cbgram_client is not None:
                await cbgram_client.send_document(
                    chat_id=update.effective_chat.id,
                    document=str(subtitles),
                    file_name="telugu_subtitles" + subtitles.suffix,
                    caption="Telugu subtitles",
                )
            else:
                with subtitles.open("rb") as handle:
                    await context.bot.send_document(
                        chat_id=update.effective_chat.id,
                        document=handle,
                        filename="telugu_subtitles" + subtitles.suffix,
                        caption="Telugu subtitles",
                    )
        finish = (f"🎉 Completed! Source: {metadata.get('source_language', 'auto-detected')} → Telugu.\n"
                   f"Translation: ElevenLabs native localization (custom line editing requires Enterprise API).\n"
                   "Automatic speaker voice matching: enabled by Dubbing v2.5.\n"
                   f"Original audio track preserved: {'Yes' if metadata.get('original_audio_preserved') else 'No source audio track'}.\n"
                   "Your dubbed MP4 has been sent.")
        if warnings:
            warning_text = "; ".join(
                str(w.get("message") or w.get("type") or w) for w in warnings[:3]
            )
            finish += f"\n⚠️ Dubbing notes: {warning_text[:1200]}"
        await progress_editor(status, finish)
    except asyncio.CancelledError:
        await progress_editor(status, "🛑 Job cancelled. Temporary files will be removed.")
        raise
    except Exception as exc:
        log.exception("Video dubbing job failed")
        await progress_editor(status, f"❌ Processing failed:\n{str(exc)[:3000]}")
    finally:
        context.user_data.pop("job_task", None)
        shutil.rmtree(work, ignore_errors=True)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Unhandled bot error", exc_info=context.error)


def main() -> None:
    if BOT_MODE not in {"polling", "webhook"}:
        raise RuntimeError("BOT_MODE must be 'polling' or 'webhook'.")
    if BOT_MODE == "webhook":
        if not WEBHOOK_URL:
            raise RuntimeError("WEBHOOK_URL is required when BOT_MODE=webhook (example: https://your-service.onrender.com).")
        if not WEBHOOK_SECRET_TOKEN:
            raise RuntimeError("WEBHOOK_SECRET_TOKEN is required when BOT_MODE=webhook; set a random 32+ character value.")
        if not WEBHOOK_PATH:
            raise RuntimeError("WEBHOOK_PATH cannot be empty.")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("addkey", addkey_cmd))
    app.add_handler(CommandHandler("api", addkey_cmd))
    app.add_handler(CommandHandler("keys", keys_cmd))
    app.add_handler(CommandHandler("removekey", removekey_cmd))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO, video_handler))
    app.add_error_handler(error_handler)
    log.info(
        "Auto-language -> Telugu Dubbing bot starting | build=%s | model=%s | target=%s | mode=%s | max_jobs=%s | cbgram=%s | aiohttp=%s | stored_keys=%s",
        BUILD_VERSION, DUBBING_MODEL, TARGET_LANGUAGE, BOT_MODE, MAX_CONCURRENT_JOBS, CBGRAM_ENABLED, aiohttp.__version__, len(KEY_POOL.rows()),
    )

    if BOT_MODE == "webhook":
        # Render Web Service: webhook delivery avoids competing getUpdates pollers.
        app.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path=WEBHOOK_PATH,
            max_connections=20,
            webhook_url=f"{WEBHOOK_URL}/{WEBHOOK_PATH}",
            secret_token=WEBHOOK_SECRET_TOKEN,
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=False,
        )
    else:
        # Polling must run in exactly one process/service for this bot token.
        try:
            app.run_polling(
                allowed_updates=Update.ALL_TYPES,
                drop_pending_updates=False,
                bootstrap_retries=0,
            )
        except Conflict as exc:
            log.critical(
                "Telegram polling conflict: another process/service is already calling getUpdates "
                "with this bot token. Stop the old Render service, local bot process, or duplicate "
                "deployment. Keep exactly one polling instance, or switch Render to BOT_MODE=webhook."
            )
            raise SystemExit(2) from exc
        except TelegramError:
            log.exception("Telegram bot stopped because of a Telegram API error.")
            raise


if __name__ == "__main__":
    main()
