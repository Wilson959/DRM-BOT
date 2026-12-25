import asyncio
import base64
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from cbgram import Client, filters
from cbgram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# ---------------- Config ----------------
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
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


# ---------------- India Proxy Pool (with MITM/Timeout Quarantine) ----------------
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
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; Alien4KBot/1.0)"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="ignore")

    def _normalize(self, raw: str, scheme: str) -> Optional[str]:
        raw = raw.strip()
        if not raw or ":" not in raw:
            return None
        if "://" in raw:
            return raw
        if scheme == "socks5":
            scheme = "socks5h"
        return f"{scheme}://{raw}"

    def _scrape_candidates(self) -> List[str]:
        candidates: List[str] = []
        seen: set[str] = set()

        def add(proxy: Optional[str]) -> None:
            if proxy and proxy not in seen and proxy not in self.quarantine:
                seen.add(proxy)
                candidates.append(proxy)

        # 1. ProxyScrape v4 (prefer HTTP first for yt-dlp stability)
        for proto in ("http", "socks4", "socks5"):
            url = (
                "https://api.proxyscrape.com/v4/free-proxy-list/get"
                f"?request=display_proxies&protocol={proto}"
                f"&country={self.country}&proxy_format=ipport&format=json&limit=2000"
            )
            try:
                data = json.loads(self._fetch_url(url))
                for entry in data.get("proxies", []):
                    ip = entry.get("ip")
                    port = entry.get("port")
                    cc = str(
                        entry.get("ip_data", {}).get("countryCode", self.country)
                    ).upper()
                    if ip and port and cc == self.country:
                        add(self._normalize(f"{ip}:{port}", proto))
            except Exception:
                pass

        # 2. PubProxy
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

        # 3. monosans/proxy-list proxies.json
        try:
            url = "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies.json"
            items = json.loads(self._fetch_url(url, timeout=12.0))
            for item in items:
                geo = item.get("geolocation") or {}
                cc = str(geo.get("country", {}).get("iso_code", "")).upper()
                if cc == self.country:
                    proto = str(item.get("protocol", "http")).lower()
                    host = item.get("host")
                    port = item.get("port")
                    if host and port:
                        add(self._normalize(f"{host}:{port}", proto))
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
                handler = urllib.request.ProxyHandler(
                    {"http": proxy_url, "https": proxy_url}
                )
                opener = urllib.request.build_opener(handler)
                req = urllib.request.Request(
                    "https://www.hotstar.com/in",
                    headers={
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                        "hotstarauth": generate_hotstar_auth(),
                    },
                )
                with opener.open(req, timeout=PROXY_TIMEOUT) as resp:
                    if resp.status in (200, 301, 302, 403, 404):
                        return proxy_url
                return None
            return proxy_url
        except Exception as exc:
            msg = str(exc).lower()
            if "certificate_verify_failed" in msg or "self-signed" in msg or "ssl" in msg:
                self.quarantine.add(proxy_url)
            return None

    def refresh(self, force: bool = False) -> int:
        now = time.monotonic()
        if not force and self.live and (now - self.last_refresh) < self.ttl:
            return len(self.live)

        candidates = self._scrape_candidates()[:MAX_PROXY_CHECKS]
        working: List[str] = []

        with ThreadPoolExecutor(max_workers=16) as pool:
            futures = [pool.submit(self._verify_proxy, p) for p in candidates]
            for fut in as_completed(futures):
                res = fut.result()
                if res:
                    working.append(res)
                    if len(working) >= 15:
                        break

        # Prefer HTTP proxies ahead of SOCKS for fewer yt-dlp transport bugs
        working.sort(key=lambda p: (0 if p.startswith("http://") else 1, p))
        self.live = working
        self.fail_counts.clear()
        self.last_refresh = now
        return len(self.live)

    def mark_failed(self, proxy: str, error_text: str = "") -> None:
        low = error_text.lower()
        if (
            "certificate_verify_failed" in low
            or "self-signed" in low
            or "ssl" in low
        ):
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
    active_proxy: Optional[str] = None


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
        candidates = [
            COOKIE_DIR / f"{host}_cookies.txt",
            COOKIE_DIR / f"www.{host.removeprefix('www.')}_cookies.txt",
        ]
        for c in candidates:
            if c.exists() and c.stat().st_size > 0:
                return c
    if DEFAULT_COOKIE_PATH.exists() and DEFAULT_COOKIE_PATH.stat().st_size > 0:
        return DEFAULT_COOKIE_PATH
    txt_files = sorted(COOKIE_DIR.glob("*.txt"))
    return txt_files[0] if txt_files else None


def inspect_cookie_session(cookie_path: Optional[Path]) -> dict:
    info = {"has_file": bool(cookie_path), "has_session_token": False, "exp": None}
    if not cookie_path or not cookie_path.exists():
        return info
    text = cookie_path.read_text(encoding="utf-8", errors="ignore")
    m = re.search(r"\bsessionUserUP\s+([^\s]+)", text)
    if m:
        info["has_session_token"] = True
        token = m.group(1)
        parts = token.split(".")
        if len(parts) >= 2:
            try:
                payload = json.loads(
                    base64.b64decode(parts[1] + "===").decode("utf-8", errors="ignore")
                )
                info["exp"] = payload.get("exp")
            except Exception:
                pass
    return info


def _run_yt_dlp_probe(
    url: str, cookie_path: Optional[Path], proxy: Optional[str]
) -> Tuple[str, List[dict], List[dict]]:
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

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    raw_out = (proc.stdout or "").strip()
    raw_err = (proc.stderr or "").strip()

    if proc.returncode != 0:
        raise RuntimeError(raw_err or "yt-dlp failed to inspect formats")

    if not raw_out.startswith("{"):
        raise RuntimeError(
            f"Non-JSON response: {raw_out[:120] or raw_err[:120]}"
        )

    data = json.loads(raw_out)
    title = data.get("title") or "I.M.Game"
    formats = data.get("formats") or []

    videos: List[dict] = []
    audios: List[dict] = []

    for f in formats:
        fmt_id = f.get("format_id")
        if not fmt_id:
            continue
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        height = f.get("height") or 0
        tbr = f.get("tbr") or f.get("abr") or 0

        if vcodec != "none" and height > 0:
            videos.append(
                {
                    "id": str(fmt_id),
                    "label": f"{height}p",
                    "codec": vcodec.split(".")[0],
                    "tbr": float(tbr),
                    "height": int(height),
                }
            )
        elif acodec != "none":
            lang = str(f.get("language") or f.get("format_note") or "und").lower()
            audios.append(
                {
                    "id": str(fmt_id),
                    "lang": lang,
                    "codec": acodec.split(".")[0],
                    "abr": float(tbr),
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
    return title, videos[:12], audios[:18]


def probe_formats(
    url: str, cookie_path: Optional[Path]
) -> Tuple[str, List[dict], List[dict], Optional[str]]:
    errors: List[str] = []
    proxies = PROXY_POOL.get_candidates(limit=8)
    if not proxies:
        PROXY_POOL.refresh(force=True)
        proxies = PROXY_POOL.get_candidates(limit=8)

    for proxy in proxies:
        try:
            title, videos, audios = _run_yt_dlp_probe(url, cookie_path, proxy)
            return title, videos, audios, proxy
        except Exception as exc:
            err_msg = str(exc)
            PROXY_POOL.mark_failed(proxy, err_msg)
            errors.append(f"{proxy} -> {err_msg[:120]}")

    if ALLOW_DIRECT_FALLBACK:
        try:
            title, videos, audios = _run_yt_dlp_probe(url, cookie_path, None)
            return title, videos, audios, "direct"
        except Exception as exc:
            errors.append(f"direct -> {str(exc)[:120]}")

    cookie_info = inspect_cookie_session(cookie_path)
    cookie_hint = ""
    if "hotstar.com" in url.lower() and not cookie_info["has_session_token"]:
        cookie_hint = (
            "\nTip: Hotstar cookie lacks `sessionUserUP` or expired; upload a fresh "
            "`www.hotstar.com_cookies.txt` via `/cookie`."
        )

    raise RuntimeError(
        "All probes failed.\n"
        + "\n".join(errors[-4:])
        + cookie_hint
    )


def build_selector_keyboard(session: RipSession) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []

    for idx, v in enumerate(session.videos[:6]):
        mark = "✅ " if session.selected_video == v["id"] else ""
        text = f"{mark}🎬 {v['label']} ({v['codec']}) | ID: {v['id'][:18]}"
        rows.append(
            [InlineKeyboardButton(text[:64], callback_data=f"vid|{session.job_id}|{idx}")]
        )

    for idx, a in enumerate(session.audios[:10]):
        picked = a["id"] in session.selected_audios
        te_badge = "🇮🇳 " if a["lang"].startswith(("te", "tel")) else ""
        mark = "🔊 " if picked else "🎧 "
        text = f"{mark}{te_badge}[{a['lang']}] {a['codec']} | ID: {a['id'][:18]}"
        rows.append(
            [InlineKeyboardButton(text[:64], callback_data=f"aud|{session.job_id}|{idx}")]
        )

    rows.append(
        [
            InlineKeyboardButton("🚀 Download & Send", callback_data=f"go|{session.job_id}"),
            InlineKeyboardButton("❌ Cancel", callback_data=f"cancel|{session.job_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


async def measure_ping_ms(host: str = "1.1.1.1") -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            "ping", "-c", "2", "-W", "2", host,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        text = out.decode(errors="ignore")
        m = re.search(r"rtt min/avg/max/mdev = [\d.]+/([\d.]+)/", text)
        if m:
            return f"{m.group(1)} ms"
    except Exception:
        pass
    return "N/A"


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
        capture_output=True,
        text=True,
    )
    duration = float(probe.stdout.strip() or "0")
    segment_time = max(1, int(duration / parts_count)) if duration > 0 else 1800

    out_pattern = str(file_path.with_suffix("")) + ".part%03d.mkv"
    cmd = [
        "ffmpeg", "-y", "-i", str(file_path),
        "-c", "copy", "-map", "0",
        "-f", "segment", "-segment_time", str(segment_time),
        "-reset_timestamps", "1", out_pattern,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Split failed: {proc.stderr[-300:]}")

    parts = sorted(file_path.parent.glob(f"{file_path.stem}.part*.mkv"))
    return parts or [file_path]


async def register_bot_commands() -> None:
    commands = [
        BotCommand("start", "Open Alien4K control panel"),
        BotCommand("rip", "Inspect tracks & rip URL: /rip <url>"),
        BotCommand("proxies", "Refresh & verify live India (IN) proxies"),
        BotCommand("cookie", "Upload cookies.txt to VPS cookie folder"),
        BotCommand("ping", "Check Singapore region & network ping"),
        BotCommand("help", "Show usage instructions"),
    ]
    try:
        await app.set_bot_commands(commands)
    except Exception:
        pass


@app.on_message(filters.command("start") & filters.private)
async def cmd_start(client: Client, message: Message) -> None:
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    ping_val = await measure_ping_ms()
    text = (
        f"⚡ **Alien4K Core API Ripper**\n"
        f"🌐 Region: `{RENDER_REGION}` | Ping: `{ping_val}` | Port: `{PORT}`\n"
        f"🇮🇳 Proxy Pool: `{PROXY_COUNTRY}` ({len(PROXY_POOL.live)} live, "
        f"{len(PROXY_POOL.quarantine)} quarantined)\n"
        f"🍪 Cookies: `{COOKIE_DIR}`\n\n"
        f"Send `/rip <url>` to pick Video & Audio tracks via buttons,\n"
        f"`/proxies` to refresh India proxies, or `/cookie` to upload `cookies.txt`."
    )
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🍪 Upload Cookie", callback_data="ask_cookie")],
            [InlineKeyboardButton("📡 Ping Check", callback_data="do_ping")],
        ]
    )
    await message.reply_text(text, reply_markup=kb)


@app.on_message(filters.command("proxies") & filters.private)
async def cmd_proxies(client: Client, message: Message) -> None:
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    status = await message.reply_text(f"⠋ Verifying `{PROXY_COUNTRY}` proxies...")
    count = await asyncio.to_thread(PROXY_POOL.refresh, True)
    preview = "\n".join(f"• `{p}`" for p in PROXY_POOL.live[:8]) or "_None passed check_"
    await status.edit_text(
        f"🇮🇳 **Live {PROXY_COUNTRY} Proxies:** `{count}` "
        f"(Quarantined: `{len(PROXY_POOL.quarantine)}`)\n{preview}"
    )


@app.on_message(filters.command("ping") & filters.private)
async def cmd_ping(client: Client, message: Message) -> None:
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    ping_cf = await measure_ping_ms("1.1.1.1")
    ping_tg = await measure_ping_ms("149.154.167.50")
    await message.reply_text(
        f"📡 **Region:** `{RENDER_REGION}` (Port `{PORT}`)\n"
        f"• Cloudflare (1.1.1.1): `{ping_cf}`\n"
        f"• Telegram DC: `{ping_tg}`"
    )


@app.on_message(filters.command("cookie") & filters.private)
async def cmd_cookie(client: Client, message: Message) -> None:
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    uid = message.from_user.id
    AWAITING_COOKIE_USERS.add(uid)
    await message.reply_text(
        f"🍪 Send your Netscape `cookies.txt` document now.\n"
        f"It will be saved to `{DEFAULT_COOKIE_PATH}`."
    )


@app.on_message(filters.document & filters.private)
async def handle_cookie_upload(client: Client, message: Message) -> None:
    uid = message.from_user.id if message.from_user else 0
    if not is_authorized(uid):
        return
    doc = message.document
    fname = (doc.file_name or "").lower()
    if uid not in AWAITING_COOKIE_USERS and not fname.endswith(".txt"):
        return

    dest = DEFAULT_COOKIE_PATH
    if fname and "cookie" in fname:
        dest = COOKIE_DIR / sanitize_filename(doc.file_name)

    await message.download(file_name=str(dest))
    AWAITING_COOKIE_USERS.discard(uid)
    info = inspect_cookie_session(dest)
    tok_status = "present" if info["has_session_token"] else "missing"
    await message.reply_text(
        f"✅ Cookie saved to `{dest}` ({human_size(dest.stat().st_size)})\n"
        f"• `sessionUserUP`: `{tok_status}`"
    )


@app.on_message(filters.command("rip") & filters.private)
async def cmd_rip(client: Client, message: Message) -> None:
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.reply_text("Usage: `/rip <url>`")
        return

    url = parts[1].strip()
    cookie_path = find_cookie_for_url(url)
    status = await message.reply_text(
        f"⠋ Inspecting tracks via `{PROXY_COUNTRY}` proxy...\n"
        f"🍪 Cookie: `{cookie_path.name if cookie_path else 'none'}`"
    )

    try:
        title, videos, audios, active_proxy = await asyncio.to_thread(
            probe_formats, url, cookie_path
        )
    except Exception as exc:
        await status.edit_text(f"❌ Format probe failed:\n`{exc}`")
        return

    if not videos:
        await status.edit_text("❌ No video tracks found.")
        return

    te_audios = [a["id"] for a in audios if a["lang"].startswith(("te", "tel"))]
    job_id = uuid.uuid4().hex[:8]
    session = RipSession(
        job_id=job_id,
        user_id=message.from_user.id,
        url=url,
        title=sanitize_filename(title),
        videos=videos,
        audios=audios,
        selected_video=videos[0]["id"],
        selected_audios=te_audios[:1]
        if te_audios
        else ([audios[0]["id"]] if audios else []),
        active_proxy=active_proxy,
    )
    SESSIONS[job_id] = session

    summary = (
        f"🎬 **{session.title}** (`{session.year}`)\n"
        f"🇮🇳 Proxy: `{active_proxy}`\n"
        f"• Video Track ID: `{session.selected_video}`\n"
        f"• Audio Track ID(s): `{', '.join(session.selected_audios) or 'bestaudio'}`\n"
        f"Choose your Video Quality & Audio Track(s):"
    )
    await status.edit_text(summary, reply_markup=build_selector_keyboard(session))


@app.on_callback_query()
async def handle_callbacks(client: Client, query: CallbackQuery) -> None:
    data = query.data or ""
    if data == "ask_cookie":
        AWAITING_COOKIE_USERS.add(query.from_user.id)
        await query.answer("Send cookies.txt next")
        await query.message.reply_text(
            f"🍪 Upload your cookie `.txt` file to save in `{COOKIE_DIR}`."
        )
        return
    if data == "do_ping":
        p = await measure_ping_ms()
        await query.answer(f"Singapore ping: {p}", show_alert=True)
        return

    parts = data.split("|", 2)
    if len(parts) < 2:
        await query.answer()
        return
    action, job_id = parts[0], parts[1]
    session = SESSIONS.get(job_id)
    if not session:
        await query.answer("Session expired.", show_alert=True)
        return

    if action == "vid" and len(parts) == 3 and parts[2].isdigit():
        idx = int(parts[2])
        if idx < len(session.videos):
            session.selected_video = session.videos[idx]["id"]
            await query.answer(f"Video: {session.videos[idx]['label']}")
            await query.message.edit_reply_markup(
                reply_markup=build_selector_keyboard(session)
            )
    elif action == "aud" and len(parts) == 3 and parts[2].isdigit():
        idx = int(parts[2])
        if idx < len(session.audios):
            aid = session.audios[idx]["id"]
            if aid in session.selected_audios:
                session.selected_audios.remove(aid)
            else:
                session.selected_audios.append(aid)
            await query.answer(f"Audio: {session.audios[idx]['lang']}")
            await query.message.edit_reply_markup(
                reply_markup=build_selector_keyboard(session)
            )
    elif action == "cancel":
        SESSIONS.pop(job_id, None)
        await query.message.edit_text("🛑 Cancelled.")
    elif action == "go":
        await query.answer("Starting rip...")
        await run_rip_and_upload(query.message, session)


async def run_rip_and_upload(msg: Message, session: RipSession) -> None:
    job_dir = WORK_DIR / session.job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    cookie_path = find_cookie_for_url(session.url)

    selector = session.selected_video or "bv*"
    if session.selected_audios:
        selector += "+" + "+".join(session.selected_audios)
    else:
        selector += "+ba"

    out_template = str(
        job_dir
        / f"{session.title}.{session.year}.1080p.{session.source}.H264-{session.tag}.%(ext)s"
    )
    cmd = [
        "yt-dlp",
        "-f", selector,
        "--merge-output-format", "mkv",
        "--newline",
        "--socket-timeout", "20",
        "--add-header", f"hotstarauth:{generate_hotstar_auth()}",
        "-o", out_template,
    ]
    if session.active_proxy and session.active_proxy != "direct":
        cmd += ["--proxy", session.active_proxy]
    if cookie_path:
        cmd += ["--cookies", str(cookie_path)]
    cmd.append(session.url)

    start_t = time.monotonic()
    last_edit = 0.0
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )

    pct = 0.0
    speed = "0 B/s"
    frame_idx = 0

    assert proc.stdout is not None
    async for raw in proc.stdout:
        line = raw.decode(errors="ignore").strip()
        m_pct = re.search(r"(\d+(?:\.\d+)?)%", line)
        m_spd = re.search(r"at\s+([0-9.]+\s*[KMG]i?B/s)", line)
        if m_pct:
            pct = float(m_pct.group(1))
        if m_spd:
            speed = m_spd.group(1)

        now = time.monotonic()
        if now - last_edit >= 2.5:
            spin = SPINNER_FRAMES[frame_idx % len(SPINNER_FRAMES)]
            frame_idx += 1
            await msg.edit_text(
                f"{spin} **Downloading** `{session.title}`\n"
                f"🇮🇳 Proxy: `{session.active_proxy or 'direct'}`\n"
                f"`{progress_bar(pct)}` **{pct:.1f}%**\n"
                f"⚡ Speed: `{speed}` | Elapsed: `{int(now - start_t)}s`"
            )
            last_edit = now

    rc = await proc.wait()
    if rc != 0:
        if session.active_proxy and session.active_proxy != "direct":
            PROXY_POOL.mark_failed(session.active_proxy)
        shutil.rmtree(job_dir, ignore_errors=True)
        await msg.edit_text("❌ Download failed.")
        return

    mkv_files = list(job_dir.glob("*.mkv"))
    if not mkv_files:
        shutil.rmtree(job_dir, ignore_errors=True)
        await msg.edit_text("❌ Output MKV not found.")
        return

    final_file = mkv_files[0]
    parts = await asyncio.to_thread(split_file_if_needed, final_file)

    for idx, part in enumerate(parts, start=1):
        total_bytes = part.stat().st_size
        up_start = time.monotonic()
        last_up_edit = 0.0

        async def on_progress(current: int, total: int) -> None:
            nonlocal last_up_edit
            now = time.monotonic()
            if now - last_up_edit < 2.5 and current < total:
                return
            last_up_edit = now
            p = (current / total * 100.0) if total else 0.0
            elapsed = max(0.01, now - up_start)
            spd = human_size(current / elapsed) + "/s"
            spin = SPINNER_FRAMES[int(now * 4) % len(SPINNER_FRAMES)]
            await msg.edit_text(
                f"{spin} **Uploading Part {idx}/{len(parts)}** (`{human_size(total_bytes)}`)\n"
                f"`{progress_bar(p)}` **{p:.1f}%**\n"
                f"🚀 Speed: `{spd}` | `{human_size(current)}` / `{human_size(total)}`"
            )

        await app.send_video(
            chat_id=msg.chat.id,
            video=str(part),
            caption=f"🎬 **{part.name}** ({idx}/{len(parts)})",
            supports_streaming=True,
            progress=on_progress,
        )

    shutil.rmtree(job_dir, ignore_errors=True)
    SESSIONS.pop(session.job_id, None)
    await msg.edit_text(
        f"✅ Completed & uploaded `{session.title}` in **{len(parts)}** part(s)."
    )


async def main() -> None:
    server = await start_health_server()
    await app.start()
    await register_bot_commands()
    ping_val = await measure_ping_ms()
    live_count = await asyncio.to_thread(PROXY_POOL.refresh, True)
    print(
        f"Alien4K bot running | region={RENDER_REGION} | port={PORT} | "
        f"ping={ping_val} | {PROXY_COUNTRY}_proxies={live_count}"
    )
    try:
        await asyncio.Event().wait()
    finally:
        server.close()
        await server.wait_closed()


if __name__ == "__main__":
    asyncio.run(main())
