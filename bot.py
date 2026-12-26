import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import shutil
import socket
import subprocess
import time
import traceback
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin

from cbgram import Client, filters
from cbgram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("alien4k")


def require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return val


# ---------------- Config ----------------
API_ID = int(require_env("API_ID"))
API_HASH = require_env("API_HASH")
BOT_TOKEN = require_env("BOT_TOKEN")
OWNER_IDS = {
    int(x.strip())
    for x in os.environ.get("OWNER_IDS", "").split(",")
    if x.strip().isdigit()
}
COOKIE_DIR = Path(os.environ.get("COOKIE_DIR", "/app/cookies"))
WORK_DIR = Path(os.environ.get("WORK_DIR", "/app/downloads"))
RENDER_REGION = os.environ.get("RENDER_REGION", "singapore")
PORT = int(os.environ.get("PORT", "10000"))
MAX_PART_BYTES = int(
    os.environ.get("MAX_PART_BYTES", str(4 * 1024 * 1024 * 1024 - 50 * 1024 * 1024))
)
PROXY_COUNTRY = os.environ.get("PROXY_COUNTRY", "IN").upper()
PROXY_TIMEOUT = float(os.environ.get("PROXY_TIMEOUT", "3.5"))
MAX_PROXY_CHECKS = int(os.environ.get("MAX_PROXY_CHECKS", "180"))
ALLOW_DIRECT_FALLBACK = os.environ.get("ALLOW_DIRECT_FALLBACK", "1") == "1"
HOTSTAR_HMAC_KEY = os.environ.get(
    "HOTSTAR_HMAC_KEY", "05fc1a01cac94bc412fc53120775f9ee"
)
ARIA2_CONNS = int(os.environ.get("ARIA2_CONNS", "16"))

COOKIE_DIR.mkdir(parents=True, exist_ok=True)
WORK_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_COOKIE_PATH = COOKIE_DIR / "www.hotstar.com_cookies.txt"
SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]


def generate_hotstar_auth(acl: str = "/*", ttl: int = 12000) -> str:
    st = int(time.time())
    exp = st + ttl
    payload = f"st={st}~exp={exp}~acl={acl}"
    sig = hmac.new(
        bytes.fromhex(HOTSTAR_HMAC_KEY), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{payload}~hmac={sig}"


# ---------------- India Proxy Pool (Metadata Only) ----------------
class IndiaProxyPool:
    def __init__(self, country: str = "IN") -> None:
        self.country = country
        self.live: List[str] = []
        self.quarantine: set[str] = set()
        self.fail_counts: Dict[str, int] = {}
        self.last_refresh: float = 0.0
        self.ttl: float = 900.0

    def _fetch_url(self, url: str, timeout: float = 10.0) -> str:
        req = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 (compatible; Alien4KBot/1.0)"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="ignore")

    def _normalize(self, raw: str, scheme: str) -> Optional[str]:
        raw = raw.strip()
        if not raw or ":" not in raw:
            return None
        if "://" in raw:
            return raw
        return f"{'socks5h' if scheme == 'socks5' else scheme}://{raw}"

    def _scrape_candidates(self) -> List[str]:
        candidates: List[str] = []
        seen: set[str] = set()

        def add(p: Optional[str]) -> None:
            if p and p not in seen and p not in self.quarantine:
                seen.add(p)
                candidates.append(p)

        for proto in ("http", "socks4", "socks5"):
            url = (
                "https://api.proxyscrape.com/v4/free-proxy-list/get"
                f"?request=display_proxies&protocol={proto}"
                f"&country={self.country}&proxy_format=ipport&format=json&limit=2000"
            )
            try:
                data = json.loads(self._fetch_url(url))
                for entry in data.get("proxies", []):
                    ip, port = entry.get("ip"), entry.get("port")
                    cc = str(
                        entry.get("ip_data", {}).get("countryCode", self.country)
                    ).upper()
                    if ip and port and cc == self.country:
                        add(self._normalize(f"{ip}:{port}", proto))
            except Exception:
                pass

        for proto in ("http", "socks4", "socks5"):
            url = (
                f"http://pubproxy.com/api/proxy?format=json&limit=5"
                f"&country={self.country}&type={proto}"
            )
            try:
                data = json.loads(self._fetch_url(url, timeout=8.0))
                for entry in data.get("data", []):
                    ip_port = entry.get("ipPort")
                    cc = str(entry.get("country", "")).upper()
                    if ip_port and (not cc or cc == self.country):
                        add(self._normalize(ip_port, proto))
            except Exception:
                pass

        try:
            items = json.loads(
                self._fetch_url(
                    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies.json",
                    timeout=12.0,
                )
            )
            for item in items:
                cc = str(
                    (item.get("geolocation") or {})
                    .get("country", {})
                    .get("iso_code", "")
                ).upper()
                if cc == self.country and item.get("host") and item.get("port"):
                    add(
                        self._normalize(
                            f"{item['host']}:{item['port']}",
                            str(item.get("protocol", "http")).lower(),
                        )
                    )
        except Exception:
            pass

        return candidates

    def _verify_proxy(self, proxy_url: str) -> Optional[str]:
        if proxy_url in self.quarantine:
            return None
        try:
            scheme, addr = proxy_url.split("://", 1)
            host, port_s = addr.rsplit(":", 1)
            with socket.create_connection((host, int(port_s)), timeout=PROXY_TIMEOUT):
                pass
            if scheme.startswith("http"):
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
                )
                req = urllib.request.Request(
                    "https://api.ipify.org?format=json",
                    headers={"User-Agent": "Mozilla/5.0"},
                )
                with opener.open(req, timeout=PROXY_TIMEOUT) as resp:
                    payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
                    return proxy_url if payload.get("ip") else None
            return proxy_url
        except Exception as exc:
            low = str(exc).lower()
            if "certificate_verify_failed" in low or "self-signed" in low or "ssl" in low:
                self.quarantine.add(proxy_url)
            return None

    def refresh(self, force: bool = False) -> int:
        now = time.monotonic()
        if not force and self.live and (now - self.last_refresh) < self.ttl:
            return len(self.live)
        working: List[str] = []
        with ThreadPoolExecutor(max_workers=16) as pool:
            for fut in as_completed(
                pool.submit(self._verify_proxy, p)
                for p in self._scrape_candidates()[:MAX_PROXY_CHECKS]
            ):
                res = fut.result()
                if res:
                    working.append(res)
                    if len(working) >= 15:
                        break
        working.sort(key=lambda p: (0 if p.startswith("http://") else 1, p))
        self.live = working
        self.fail_counts.clear()
        self.last_refresh = now
        return len(self.live)

    def mark_failed(self, proxy: str, error_text: str = "") -> None:
        low = error_text.lower()
        if "certificate_verify_failed" in low or "self-signed" in low or "ssl" in low:
            self.quarantine.add(proxy)
            if proxy in self.live:
                self.live.remove(proxy)
            return
        self.fail_counts[proxy] = self.fail_counts.get(proxy, 0) + 1
        if self.fail_counts[proxy] >= 1 and proxy in self.live:
            self.live.remove(proxy)

    def get_candidates(self, limit: int = 8) -> List[str]:
        if not self.live or (time.monotonic() - self.last_refresh) > self.ttl:
            self.refresh()
        return [p for p in self.live[:limit] if p not in self.quarantine]


PROXY_POOL = IndiaProxyPool(country=PROXY_COUNTRY)


# ---------------- Render Health Server ----------------
async def start_health_server() -> asyncio.AbstractServer:
    async def handle_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await reader.read(1024)
            body = json.dumps(
                {
                    "status": "ok",
                    "region": RENDER_REGION,
                    "live_proxies": len(PROXY_POOL.live),
                    "quarantined": len(PROXY_POOL.quarantine),
                }
            ).encode()
            headers = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode()
            writer.write(headers + body)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    return await asyncio.start_server(handle_client, "0.0.0.0", PORT)


async def safe_start_health_server() -> Optional[asyncio.AbstractServer]:
    try:
        server = await start_health_server()
        log.info("Health server listening on 0.0.0.0:%s", PORT)
        return server
    except Exception as exc:
        log.warning("Health server bind failed on %s: %s", PORT, exc)
        return None


# ---------------- Session & Client ----------------
@dataclass
class RipSession:
    job_id: str
    user_id: int
    url: str
    title: str = "I.M.Game"
    year: str = "2026"
    source: str = "JIOHS"
    tag: str = "Alien4K"
    videos: List[dict] = field(default_factory=list)
    audios: List[dict] = field(default_factory=list)
    selected_video: Optional[str] = None
    selected_audios: List[str] = field(default_factory=list)
    metadata_proxy: Optional[str] = None
    running: bool = False


SESSIONS: Dict[str, RipSession] = {}
AWAITING_COOKIE_USERS: set[int] = set()

app = Client(
    name="alien4k_render_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    workdir=str(WORK_DIR),
)


def is_authorized(user_id: Optional[int]) -> bool:
    if not OWNER_IDS:
        return True
    return user_id in OWNER_IDS


def human_size(num_bytes: float) -> str:
    if num_bytes <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    idx = min(int(math.floor(math.log(num_bytes, 1024))), len(units) - 1)
    return f"{num_bytes / (1024 ** idx):.2f} {units[idx]}"


def progress_bar(pct: float, width: int = 12) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = int((pct / 100.0) * width)
    return "▰" * filled + "▱" * (width - filled)


def sanitize_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", ".", name).strip(".") or "Release"


def find_cookie_for_url(url: str) -> Optional[Path]:
    host_match = re.search(r"https?://([^/]+)", url)
    if host_match:
        host = host_match.group(1).lower()
        for c in (
            COOKIE_DIR / f"{host}_cookies.txt",
            COOKIE_DIR / f"www.{host.removeprefix('www.')}_cookies.txt",
        ):
            if c.exists() and c.stat().st_size > 0:
                return c
    if DEFAULT_COOKIE_PATH.exists() and DEFAULT_COOKIE_PATH.stat().st_size > 0:
        return DEFAULT_COOKIE_PATH
    txt_files = sorted(COOKIE_DIR.glob("*.txt"))
    return txt_files[0] if txt_files else None


def inspect_cookie_session(cookie_path: Optional[Path]) -> dict:
    info = {"has_file": bool(cookie_path), "has_session_token": False}
    if not cookie_path or not cookie_path.exists():
        return info
    text = cookie_path.read_text(encoding="utf-8", errors="ignore")
    m = re.search(r"\bsessionUserUP\s+([^\s]+)", text)
    if m:
        info["has_session_token"] = True
        _ = m.group(1)
    return info


# ---------------- Metadata Probe (Proxy Used Here Only) ----------------
def _probe_json_with_proxy(
    url: str, cookie_path: Optional[Path], proxy: Optional[str]
) -> Tuple[dict, List[dict], List[dict]]:
    cmd = [
        "yt-dlp",
        "-J",
        "--no-warnings",
        "--socket-timeout",
        "12",
        "--retries",
        "1",
        "--add-header",
        f"hotstarauth:{generate_hotstar_auth()}",
        "--add-header",
        "X-Country-Code:in",
        "--add-header",
        "x-platform-code:PCTV",
    ]
    if proxy:
        cmd += ["--proxy", proxy]
    if cookie_path:
        cmd += ["--cookies", str(cookie_path)]
    cmd.append(url)

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0 or not out.startswith("{"):
        raise RuntimeError(err or out[:160] or "Non-JSON metadata response")

    data = json.loads(out)
    formats = data.get("formats") or []
    videos, audios = [], []

    for f in formats:
        fid = f.get("format_id")
        furl = f.get("url")
        if not fid or not furl:
            continue
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        height = f.get("height") or 0
        tbr = float(f.get("tbr") or f.get("abr") or 0)
        headers = f.get("http_headers") or data.get("http_headers") or {}

        if vcodec != "none" and height > 0:
            videos.append(
                {
                    "id": str(fid),
                    "label": f"{height}p",
                    "codec": vcodec.split(".")[0],
                    "tbr": tbr,
                    "height": int(height),
                    "url": furl,
                    "headers": headers,
                    "protocol": f.get("protocol") or "",
                }
            )
        elif acodec != "none":
            audios.append(
                {
                    "id": str(fid),
                    "lang": str(f.get("language") or "und").lower(),
                    "codec": acodec.split(".")[0],
                    "abr": tbr,
                    "url": furl,
                    "headers": headers,
                    "protocol": f.get("protocol") or "",
                }
            )

    videos.sort(key=lambda x: (x["height"], x["tbr"]), reverse=True)
    audios.sort(
        key=lambda x: (
            0 if x["lang"].startswith(("te", "tel")) else 1,
            x["lang"],
            -x["abr"],
        )
    )
    return data, videos[:12], audios[:18]


def probe_json_metadata(
    url: str, cookie_path: Optional[Path]
) -> Tuple[dict, List[dict], List[dict], str]:
    errors: List[str] = []
    proxies = PROXY_POOL.get_candidates(limit=8)
    if not proxies:
        PROXY_POOL.refresh(force=True)
        proxies = PROXY_POOL.get_candidates(limit=8)

    for proxy in proxies:
        try:
            data, v, a = _probe_json_with_proxy(url, cookie_path, proxy)
            return data, v, a, proxy
        except Exception as exc:
            msg = str(exc)
            PROXY_POOL.mark_failed(proxy, msg)
            errors.append(f"{proxy} -> {msg[:120]}")

    if ALLOW_DIRECT_FALLBACK:
        try:
            data, v, a = _probe_json_with_proxy(url, cookie_path, None)
            return data, v, a, "direct"
        except Exception as exc:
            errors.append(f"direct -> {str(exc)[:120]}")

    info = inspect_cookie_session(cookie_path)
    hint = (
        "\nTip: Upload fresh cookies with sessionUserUP via /cookie."
        if "hotstar.com" in url.lower() and not info["has_session_token"]
        else ""
    )
    raise RuntimeError("Metadata JSON probe failed:\n" + "\n".join(errors[-3:]) + hint)


# ---------------- aria2c Direct Multi-Connection Downloader ----------------
def _build_aria2_headers(headers: dict) -> List[str]:
    return [f"--header={k}: {v}" for k, v in (headers or {}).items() if k and v]


def _fetch_m3u8_segments(
    playlist_url: str, headers: dict, cookie_path: Optional[Path]
) -> List[str]:
    req = urllib.request.Request(playlist_url, headers=headers or {})
    if cookie_path and cookie_path.exists():
        cookies = []
        for line in cookie_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7:
                cookies.append(f"{parts[5]}={parts[6]}")
        if cookies and "Cookie" not in req.headers:
            req.add_header("Cookie", "; ".join(cookies))

    with urllib.request.urlopen(req, timeout=20) as resp:
        text = resp.read().decode("utf-8", errors="ignore")

    uris = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if uris and not any(u.endswith(".m3u8") or ".m3u8?" in u for u in uris[:3]):
        return [urljoin(playlist_url, u) for u in uris]
    return []


async def _run_aria2_file(
    url: str, out_path: Path, headers: dict, msg: Message, label: str
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "aria2c",
        "--dir", str(out_path.parent),
        "--out", out_path.name,
        "--max-connection-per-server", str(ARIA2_CONNS),
        "--split", str(ARIA2_CONNS),
        "--min-split-size", "1M",
        "--file-allocation", "none",
        "--continue=true",
        "--summary-interval", "2",
        "--console-log-level=warn",
        *_build_aria2_headers(headers),
        url,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    tail: List[str] = []
    last_edit = 0.0
    pct, speed, frame = 0.0, "0 B/s", 0

    assert proc.stdout is not None
    async for raw in proc.stdout:
        line = raw.decode(errors="ignore").strip()
        if line:
            tail = (tail + [line])[-5:]
        m_pct = re.search(r"\((\d+(?:\.\d+)?)%\)", line)
        m_spd = re.search(r"DL:([0-9.]+\s*[KMG]?i?B)", line)
        if m_pct:
            pct = float(m_pct.group(1))
        if m_spd:
            speed = m_spd.group(1) + "/s"
        now = time.monotonic()
        if now - last_edit >= 2.5:
            spin = SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]
            frame += 1
            await msg.edit_text(
                f"{spin} **aria2c ({ARIA2_CONNS}x) — {label}**\n"
                f"`{progress_bar(pct)}` **{pct:.1f}%** | `{speed}`"
            )
            last_edit = now

    rc = await proc.wait()
    if rc != 0 or not out_path.exists():
        raise RuntimeError(f"aria2c {label} failed (rc={rc}): {' | '.join(tail[-2:])}")
    return out_path


async def _run_aria2_segments(
    segments: List[str], seg_dir: Path, headers: dict, msg: Message, label: str
) -> Path:
    seg_dir.mkdir(parents=True, exist_ok=True)
    list_file = seg_dir / "segments.txt"
    list_file.write_text(
        "\n".join(f"{u}\n  out={i:06d}.seg" for i, u in enumerate(segments)),
        encoding="utf-8",
    )
    cmd = [
        "aria2c",
        "-i", str(list_file),
        "--dir", str(seg_dir),
        "--max-concurrent-downloads", str(min(ARIA2_CONNS, 16)),
        "--max-connection-per-server", "4",
        "--file-allocation", "none",
        "--continue=true",
        "--summary-interval", "2",
        "--console-log-level=warn",
        *_build_aria2_headers(headers),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    last_edit = 0.0
    frame = 0
    assert proc.stdout is not None
    async for raw in proc.stdout:
        _ = raw
        now = time.monotonic()
        if now - last_edit >= 2.5:
            done = len(list(seg_dir.glob("*.seg")))
            pct = (done / max(1, len(segments))) * 100.0
            spin = SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]
            frame += 1
            await msg.edit_text(
                f"{spin} **aria2c Segments — {label}**\n"
                f"`{progress_bar(pct)}` **{pct:.1f}%** ({done}/{len(segments)})"
            )
            last_edit = now

    rc = await proc.wait()
    seg_files = sorted(seg_dir.glob("*.seg"))
    if rc != 0 and not seg_files:
        raise RuntimeError(f"aria2c segments failed (rc={rc})")

    merged = seg_dir.parent / f"{label}_merged.bin"
    with merged.open("wb") as dst:
        for sf in seg_files:
            dst.write(sf.read_bytes())
    return merged


async def _download_track_with_aria2(
    track: dict, out_dir: Path, base_name: str, cookie_path: Optional[Path], msg: Message
) -> Path:
    t_url = track["url"]
    headers = track.get("headers") or {}
    proto = (track.get("protocol") or "").lower()
    if "m3u8" in proto or ".m3u8" in t_url.lower():
        segments = await asyncio.to_thread(_fetch_m3u8_segments, t_url, headers, cookie_path)
        if segments:
            return await _run_aria2_segments(
                segments, out_dir / f"{base_name}_segs", headers, msg, base_name
            )
    return await _run_aria2_file(t_url, out_dir / f"{base_name}.bin", headers, msg, base_name)


def split_file_if_needed(file_path: Path) -> List[Path]:
    size = file_path.stat().st_size
    if size <= MAX_PART_BYTES:
        return [file_path]
    parts_count = math.ceil(size / MAX_PART_BYTES)
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(file_path),
        ],
        capture_output=True, text=True,
    )
    dur = float(probe.stdout.strip() or "0")
    seg_time = max(1, int(dur / parts_count)) if dur > 0 else 1800
    pattern = str(file_path.with_suffix("")) + ".part%03d.mkv"
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(file_path), "-c", "copy", "-map", "0",
            "-f", "segment", "-segment_time", str(seg_time), "-reset_timestamps", "1",
            pattern,
        ],
        check=True, capture_output=True, text=True,
    )
    return sorted(file_path.parent.glob(f"{file_path.stem}.part*.mkv")) or [file_path]


# ---------------- UI & Handlers ----------------
def build_selector_keyboard(session: RipSession) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    for idx, v in enumerate(session.videos[:6]):
        mark = "✅ " if session.selected_video == v["id"] else ""
        rows.append(
            [InlineKeyboardButton(f"{mark}🎬 {v['label']} ({v['codec']}) | {v['id'][:16]}"[:64], callback_data=f"vid|{session.job_id}|{idx}")]
        )
    for idx, a in enumerate(session.audios[:10]):
        picked = a["id"] in session.selected_audios
        te = "🇮🇳 " if a["lang"].startswith(("te", "tel")) else ""
        rows.append(
            [InlineKeyboardButton(f"{'🔊 ' if picked else '🎧 '}{te}[{a['lang']}] {a['codec']} | {a['id'][:16]}"[:64], callback_data=f"aud|{session.job_id}|{idx}")]
        )
    rows.append(
        [
            InlineKeyboardButton("⚡ aria2c DL + cbgram", callback_data=f"go|{session.job_id}"),
            InlineKeyboardButton("❌ Cancel", callback_data=f"cancel|{session.job_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


async def register_bot_commands() -> None:
    try:
        await app.set_bot_commands([
            BotCommand("start", "Open Alien4K panel"),
            BotCommand("rip", "Proxy JSON probe + aria2c DL: /rip <url>"),
            BotCommand("proxies", "Refresh metadata-only IN proxies"),
            BotCommand("cookie", "Upload cookies.txt"),
            BotCommand("ping", "Check region & ping"),
        ])
    except Exception:
        pass


@app.on_message(filters.command("start") & filters.private)
async def cmd_start(client: Client, message: Message) -> None:
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    await message.reply_text(
        f"⚡ **Alien4K aria2c + cbgram**\n"
        f"🌐 Region: `{RENDER_REGION}` | Port: `{PORT}`\n"
        f"🇮🇳 Metadata Proxy: `{PROXY_COUNTRY}` ({len(PROXY_POOL.live)} live)\n"
        f"🚀 Transport: **Direct `aria2c` ({ARIA2_CONNS}x)**"
    )


@app.on_message(filters.command("proxies") & filters.private)
async def cmd_proxies(client: Client, message: Message) -> None:
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    status = await message.reply_text("⠋ Refreshing India metadata proxies...")
    cnt = await asyncio.to_thread(PROXY_POOL.refresh, True)
    await status.edit_text(f"🇮🇳 Live metadata proxies: `{cnt}`")


@app.on_message(filters.command("cookie") & filters.private)
async def cmd_cookie(client: Client, message: Message) -> None:
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    AWAITING_COOKIE_USERS.add(message.from_user.id)
    await message.reply_text(f"🍪 Send `cookies.txt` to save at `{DEFAULT_COOKIE_PATH}`.")


@app.on_message(filters.document & filters.private)
async def handle_cookie_upload(client: Client, message: Message) -> None:
    uid = message.from_user.id if message.from_user else 0
    if not is_authorized(uid):
        return
    fname = (message.document.file_name or "").lower()
    if uid not in AWAITING_COOKIE_USERS and not fname.endswith(".txt"):
        return
    dest = COOKIE_DIR / sanitize_filename(message.document.file_name) if "cookie" in fname else DEFAULT_COOKIE_PATH
    await message.download(file_name=str(dest))
    AWAITING_COOKIE_USERS.discard(uid)
    await message.reply_text(f"✅ Saved `{dest}` ({human_size(dest.stat().st_size)}).")


@app.on_message(filters.command("rip") & filters.private)
async def cmd_rip(client: Client, message: Message) -> None:
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.reply_text("Usage: `/rip <url>`")
        return
    url = parts[1].strip()
    cookie = find_cookie_for_url(url)
    status = await message.reply_text("⠋ Probing JSON metadata via IN proxy...")
    try:
        data, videos, audios, meta_proxy = await asyncio.to_thread(probe_json_metadata, url, cookie)
    except Exception as exc:
        await status.edit_text(f"❌ `{exc}`")
        return

    job_id = uuid.uuid4().hex[:8]
    te = [a["id"] for a in audios if a["lang"].startswith(("te", "tel"))]
    session = RipSession(
        job_id=job_id,
        user_id=message.from_user.id,
        url=data.get("url") or url,
        title=sanitize_filename(data.get("title") or "I.M.Game"),
        videos=videos,
        audios=audios,
        selected_video=videos[0]["id"] if videos else None,
        selected_audios=te[:1] if te else ([audios[0]["id"]] if audios else []),
        metadata_proxy=meta_proxy,
    )
    SESSIONS[job_id] = session
    await status.edit_text(
        f"🎬 **{session.title}**\n"
        f"🌐 Metadata Proxy: `{meta_proxy}` (not used for `aria2c`)\n"
        f"• Video: `{session.selected_video}` | Audio: `{', '.join(session.selected_audios) or 'best'}`",
        reply_markup=build_selector_keyboard(session),
    )


@app.on_callback_query()
async def handle_callbacks(client: Client, query: CallbackQuery) -> None:
    parts = (query.data or "").split("|", 2)
    if len(parts) < 2:
        await query.answer()
        return
    action, job_id = parts[0], parts[1]
    session = SESSIONS.get(job_id)
    if not session:
        await query.answer("Expired", show_alert=True)
        return
    if action == "vid" and len(parts) == 3 and parts[2].isdigit():
        session.selected_video = session.videos[int(parts[2])]["id"]
        await query.answer("Video selected")
        await query.message.edit_reply_markup(reply_markup=build_selector_keyboard(session))
    elif action == "aud" and len(parts) == 3 and parts[2].isdigit():
        aid = session.audios[int(parts[2])]["id"]
        session.selected_audios.remove(aid) if aid in session.selected_audios else session.selected_audios.append(aid)
        await query.answer("Audio toggled")
        await query.message.edit_reply_markup(reply_markup=build_selector_keyboard(session))
    elif action == "cancel":
        SESSIONS.pop(job_id, None)
        await query.message.edit_text("🛑 Cancelled.")
    elif action == "go":
        await query.answer("Starting aria2c...")
        asyncio.create_task(run_pipeline(query.message, session))


async def run_pipeline(msg: Message, session: RipSession) -> None:
    if session.running:
        return
    session.running = True
    job_dir = WORK_DIR / session.job_id
    out_name = f"{session.title}.{session.year}.{session.source}.H264-{session.tag}.mkv"
    final_mkv = job_dir / out_name

    try:
        vid_map = {v["id"]: v for v in session.videos}
        aud_map = {a["id"]: a for a in session.audios}
        vid_track = vid_map.get(session.selected_video or "") or (session.videos[0] if session.videos else None)
        aud_tracks = [aud_map[aid] for aid in session.selected_audios if aid in aud_map]
        cookie_path = find_cookie_for_url(session.url)

        if not vid_track:
            raise RuntimeError("No video track in session.")

        vid_file = await _download_track_with_aria2(vid_track, job_dir, "video", cookie_path, msg)
        aud_files = [
            await _download_track_with_aria2(at, job_dir, f"audio_{i}", cookie_path, msg)
            for i, at in enumerate(aud_tracks)
        ]

        await msg.edit_text("🔧 **Muxing into MKV (`ffmpeg -c copy`)...**")
        ff_cmd = ["ffmpeg", "-y", "-i", str(vid_file)]
        for af in aud_files:
            ff_cmd += ["-i", str(af)]
        ff_cmd += ["-map", "0:v:0"]
        for i in range(len(aud_files)):
            ff_cmd += ["-map", f"{i + 1}:a:0?"]
        if not aud_files:
            ff_cmd += ["-map", "0:a?"]
        ff_cmd += ["-c", "copy", str(final_mkv)]

        ff_proc = await asyncio.create_subprocess_exec(
            *ff_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        ff_out, _ = await ff_proc.communicate()
        if ff_proc.returncode != 0 or not final_mkv.exists():
            sel = (session.selected_video or "bv*") + (
                "+" + "+".join(session.selected_audios) if session.selected_audios else "+ba"
            )
            yt_cmd = [
                "yt-dlp", "-f", sel, "--merge-output-format", "mkv",
                "--no-warnings", "-o", str(final_mkv), session.url,
            ]
            if cookie_path:
                yt_cmd += ["--cookies", str(cookie_path)]
            yt_proc = await asyncio.create_subprocess_exec(
                *yt_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
            )
            yt_out, _ = await yt_proc.communicate()
            if yt_proc.returncode != 0 or not final_mkv.exists():
                raise RuntimeError(
                    f"Mux/DL failed:\nffmpeg: {ff_out.decode(errors='ignore')[-200:]}\n"
                    f"yt-dlp: {yt_out.decode(errors='ignore')[-200:]}"
                )

        parts = await asyncio.to_thread(split_file_if_needed, final_mkv)
        for idx, part in enumerate(parts, start=1):
            up_start = time.monotonic()
            last_edit = 0.0

            async def on_progress(current: int, total: int) -> None:
                nonlocal last_edit
                now = time.monotonic()
                if now - last_edit < 2.5 and current < total:
                    return
                last_edit = now
                pct = (current / total * 100.0) if total else 0.0
                spd = f"{(current / max(0.01, now - up_start)) / (1024*1024):.2f} MB/s"
                await msg.edit_text(
                    f"📤 **cbgram Upload {idx}/{len(parts)}**\n"
                    f"`{progress_bar(pct)}` **{pct:.1f}%** | `{spd}`"
                )

            await app.send_video(
                chat_id=msg.chat.id,
                video=str(part),
                caption=f"🎬 **{part.name}** ({idx}/{len(parts)})",
                supports_streaming=True,
                progress=on_progress,
            )

        await msg.edit_text(f"✅ Done: `{out_name}` ({len(parts)} part(s)).")
    except Exception as exc:
        await msg.edit_text(f"❌ Pipeline error:\n`{str(exc)[:500]}`")
    finally:
        session.running = False
        shutil.rmtree(job_dir, ignore_errors=True)
        SESSIONS.pop(session.job_id, None)


async def main() -> None:
    server = await safe_start_health_server()
    try:
        log.info("Starting cbgram client...")
        await app.start()
        await register_bot_commands()
        live_count = await asyncio.to_thread(PROXY_POOL.refresh, False)
        log.info(
            "Alien4K bot online | region=%s | port=%s | %s_proxies=%s",
            RENDER_REGION,
            PORT,
            PROXY_COUNTRY,
            live_count,
        )
        await asyncio.Event().wait()
    finally:
        try:
            await app.stop()
        except Exception:
            pass
        if server is not None:
            server.close()
            await server.wait_closed()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Shutdown requested.")
    except Exception:
        log.critical("Fatal startup error:\n%s", traceback.format_exc())
        raise SystemExit(1)
