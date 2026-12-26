import asyncio
import json
import logging
import math
import os
import re
import shutil
import socket
import sqlite3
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

# ---------------- OTT Catalog ----------------
PLATFORMS: Dict[str, str] = {
    "Netflix": "NETFLIX",
    "Prime Video": "AMZN",
    "JioHotstar": "JIOHOTSTAR",
    "ZEE5": "ZEE5",
    "SonyLIV": "SONYLIV",
    "Lionsgate Play": "LIONSGATE",
    "Aha": "AHA",
    "SunNXT": "SUNNXT",
    "ETV Win": "ETVWIN",
    "Hoichoi": "HOICHOI",
    "Manorama Max": "MANORAMAMAX",
    "Chaupal": "CHAUPAL",
    "ShemarooMe": "SHEMAROOME",
    "Epic On": "EPICON",
    "DocuBay": "DOCUBAY",
    "Ultra": "ULTRA",
    "Klikk": "KLIKK",
    "Hungama Play": "HUNGAMA",
    "Nammaflix": "NAMMAFLIX",
    "PlayFlix": "PLAYFLIX",
    "ShortsTV": "SHORTSTV",
    "Raj Digital": "RAJDIGITAL",
    "Eros Now": "EROS",
    "Addatimes": "ADDATIMES",
    "Times Play": "TIMESPLAY",
    "JOJO": "JOJO",
    "Chanajor": "CHANAJOR",
    "Runn TV": "RUNNTV",
}
PLATFORM_ITEMS: List[Tuple[str, str]] = list(PLATFORMS.items())
DIRECT_NO_PROXY_HOSTS = ("youtube.com", "youtu.be", "googlevideo.com")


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
RENDER_REGION = os.environ.get("RENDER_REGION", "singapore").lower()
PORT = int(os.environ.get("PORT", "10000"))
MAX_PART_BYTES = int(
    os.environ.get("MAX_PART_BYTES", str(4 * 1024 * 1024 * 1024 - 50 * 1024 * 1024))
)
PROXY_COUNTRY = os.environ.get("PROXY_COUNTRY", "IN").upper()
PROXY_TIMEOUT = float(os.environ.get("PROXY_TIMEOUT", "3.5"))
MAX_PROXY_CHECKS = int(os.environ.get("MAX_PROXY_CHECKS", "180"))
ARIA2_CONNS = int(os.environ.get("ARIA2_CONNS", "16"))
SESSION_TTL_SEC = int(os.environ.get("SESSION_TTL_SEC", str(7 * 24 * 3600)))
CONTAINER_EXT = os.environ.get("OUTPUT_CONTAINER", "mkv").lower()
if CONTAINER_EXT not in ("mkv", "mp4"):
    CONTAINER_EXT = "mkv"
EMBED_SUBS = os.environ.get("EMBED_SUBS", "1") == "1"
SUB_LANGS = os.environ.get("SUB_LANGS", "te,en,hi,ta")
YTDLP_JS_RUNTIME = os.environ.get("YTDLP_JS_RUNTIME", "deno").strip()
YTDLP_REMOTE_COMPONENTS = os.environ.get("YTDLP_REMOTE_COMPONENTS", "ejs:npm").strip()

COOKIE_DIR.mkdir(parents=True, exist_ok=True)
WORK_DIR.mkdir(parents=True, exist_ok=True)
DEFAULT_COOKIE_PATH = COOKIE_DIR / "www.hotstar.com_cookies.txt"
YOUTUBE_COOKIE_PATH = COOKIE_DIR / "youtube.com_cookies.txt"
DB_PATH = WORK_DIR / "sessions.db"
SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]


# ---------------- Persistent SQLite Session Store ----------------
@dataclass
class RipSession:
    job_id: str
    user_id: int
    url: str
    platform_key: str = "JIOHOTSTAR"
    title: str = "Release"
    year: str = "2026"
    source: str = "WEB-DL"
    tag: str = "Alien4K"
    videos: List[dict] = field(default_factory=list)
    audios: List[dict] = field(default_factory=list)
    selected_video: Optional[str] = None
    selected_audios: List[str] = field(default_factory=list)
    metadata_proxy: Optional[str] = None
    running: bool = False


class SessionStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    job_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    url TEXT NOT NULL,
                    platform_key TEXT NOT NULL,
                    title TEXT NOT NULL,
                    year TEXT NOT NULL,
                    source TEXT NOT NULL,
                    tag TEXT NOT NULL,
                    videos_json TEXT NOT NULL,
                    audios_json TEXT NOT NULL,
                    selected_video TEXT,
                    selected_audios_json TEXT NOT NULL,
                    metadata_proxy TEXT,
                    updated_at REAL NOT NULL
                )
                """
            )

    def save(self, s: RipSession, chat_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO sessions (
                    job_id, user_id, chat_id, url, platform_key, title, year, source, tag,
                    videos_json, audios_json, selected_video, selected_audios_json,
                    metadata_proxy, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    s.job_id,
                    s.user_id,
                    chat_id,
                    s.url,
                    s.platform_key,
                    s.title,
                    s.year,
                    s.source,
                    s.tag,
                    json.dumps(s.videos),
                    json.dumps(s.audios),
                    s.selected_video,
                    json.dumps(s.selected_audios),
                    s.metadata_proxy,
                    time.time(),
                ),
            )

    def load(self, job_id: str) -> Optional[Tuple[RipSession, int]]:
        cutoff = time.time() - SESSION_TTL_SEC
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE job_id = ? AND updated_at >= ?",
                (job_id, cutoff),
            ).fetchone()
        if not row:
            return None
        sess = RipSession(
            job_id=row["job_id"],
            user_id=row["user_id"],
            url=row["url"],
            platform_key=row["platform_key"],
            title=row["title"],
            year=row["year"],
            source=row["source"],
            tag=row["tag"],
            videos=json.loads(row["videos_json"]),
            audios=json.loads(row["audios_json"]),
            selected_video=row["selected_video"],
            selected_audios=json.loads(row["selected_audios_json"]),
            metadata_proxy=row["metadata_proxy"],
        )
        return sess, int(row["chat_id"])

    def delete(self, job_id: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM sessions WHERE job_id = ?", (job_id,))


STORE = SessionStore(DB_PATH)


# ---------------- Failover Proxy Pool (Metadata Only) ----------------
class MetadataProxyPool:
    def __init__(self, country: str = "IN") -> None:
        self.country = country
        self.live: List[str] = []
        self.quarantine: set[str] = set()
        self.active_api: str = "init"
        self.last_refresh: float = 0.0
        self.ttl: float = 900.0

    def _fetch_url(self, url: str, timeout: float = 10.0) -> str:
        req = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 (compatible; Alien4KBot/2.3)"}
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

    def _scrape_apis(self) -> List[str]:
        candidates: List[str] = []
        seen: set[str] = set()

        def add(p: Optional[str]) -> None:
            if p and p not in seen and p not in self.quarantine:
                seen.add(p)
                candidates.append(p)

        for country_q in (f"&country={self.country}", ""):
            for proto in ("http", "socks4", "socks5"):
                url = (
                    "https://api.proxyscrape.com/v4/free-proxy-list/get"
                    f"?request=display_proxies&protocol={proto}{country_q}"
                    "&proxy_format=ipport&format=json&limit=2000"
                )
                try:
                    data = json.loads(self._fetch_url(url))
                    for entry in data.get("proxies", []):
                        ip, port = entry.get("ip"), entry.get("port")
                        if ip and port:
                            add(self._normalize(f"{ip}:{port}", proto))
                    if candidates:
                        self.active_api = f"proxyscrape-v4{country_q or ':all'}"
                except Exception:
                    pass
            if candidates:
                break

        if not candidates:
            for proto in ("http", "socks4", "socks5"):
                url = (
                    f"http://pubproxy.com/api/proxy?format=json&limit=5"
                    f"&country={self.country}&type={proto}"
                )
                try:
                    data = json.loads(self._fetch_url(url, timeout=8.0))
                    for entry in data.get("data", []):
                        if entry.get("ipPort"):
                            add(self._normalize(entry["ipPort"], proto))
                    if candidates:
                        self.active_api = "pubproxy"
                except Exception:
                    pass

        if not candidates:
            try:
                url = (
                    f"https://proxylist.geonode.com/api/proxy-list?country={self.country}"
                    "&limit=50&page=1&sort_by=lastChecked&sort_type=desc"
                )
                data = json.loads(self._fetch_url(url, timeout=10.0))
                for entry in data.get("data", []):
                    ip, port = entry.get("ip"), entry.get("port")
                    protos = entry.get("protocols") or ["http"]
                    if ip and port:
                        add(self._normalize(f"{ip}:{port}", str(protos[0]).lower()))
                if candidates:
                    self.active_api = "geonode"
            except Exception:
                pass

        try:
            items = json.loads(
                self._fetch_url(
                    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies.json",
                    timeout=12.0,
                )
            )
            before = len(candidates)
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
            if len(candidates) > before and self.active_api == "init":
                self.active_api = "monosans"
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
        raw = self._scrape_apis()[:MAX_PROXY_CHECKS]
        with ThreadPoolExecutor(max_workers=16) as pool:
            for fut in as_completed(pool.submit(self._verify_proxy, p) for p in raw):
                res = fut.result()
                if res:
                    working.append(res)
                    if len(working) >= 15:
                        break
        working.sort(key=lambda p: (0 if p.startswith("http://") else 1, p))
        self.live = working
        self.last_refresh = now
        return len(self.live)

    def quarantine_proxy(self, proxy: str) -> None:
        self.quarantine.add(proxy)
        if proxy in self.live:
            self.live.remove(proxy)

    def get_candidates(self, limit: int = 8) -> List[str]:
        if not self.live or (time.monotonic() - self.last_refresh) > self.ttl:
            self.refresh()
        return [p for p in self.live[:limit] if p not in self.quarantine]


PROXY_POOL = MetadataProxyPool(country=PROXY_COUNTRY)
ACTIVE_RUNS: set[str] = set()
AWAITING_COOKIE_USERS: set[int] = set()

app = Client(
    name="alien4k_render_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    workdir=str(WORK_DIR),
)


# ---------------- Helpers ----------------
def is_authorized(uid: Optional[int]) -> bool:
    return True if not OWNER_IDS else (uid in OWNER_IDS)


def is_no_proxy_url(url: str) -> bool:
    low = url.lower()
    return any(h in low for h in DIRECT_NO_PROXY_HOSTS)


def is_segmented_track(track: dict) -> bool:
    proto = (track.get("protocol") or "").lower()
    t_url = (track.get("url") or "").lower()
    return ("m3u8" in proto) or (".m3u8" in t_url) or ("dash" in proto)


def sanitize_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", ".", name).strip(".") or "Release"


def progress_bar(pct: float, width: int = 12) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = int((pct / 100.0) * width)
    return "▰" * filled + "▱" * (width - filled)


def warm_binaries() -> Dict[str, Optional[str]]:
    bins = ["yt-dlp", "aria2c", "ffmpeg", "ffprobe", YTDLP_JS_RUNTIME, "node"]
    found = {b: shutil.which(b) for b in bins}
    log.info("Engine pre-warm: %s", {k: bool(v) for k, v in found.items()})
    return found


def ytdlp_runtime_args() -> List[str]:
    args: List[str] = []
    if YTDLP_JS_RUNTIME and shutil.which(YTDLP_JS_RUNTIME):
        args += ["--js-runtimes", YTDLP_JS_RUNTIME]
    elif shutil.which("node"):
        args += ["--js-runtimes", "node"]
    if YTDLP_REMOTE_COMPONENTS:
        args += ["--remote-components", YTDLP_REMOTE_COMPONENTS]
    return args


def find_cookie_for_url(url: str) -> Optional[Path]:
    low = url.lower()
    if is_no_proxy_url(low):
        if YOUTUBE_COOKIE_PATH.exists() and YOUTUBE_COOKIE_PATH.stat().st_size > 0:
            return YOUTUBE_COOKIE_PATH
        for c in COOKIE_DIR.glob("*youtube*cookies*.txt"):
            if c.stat().st_size > 0:
                return c
        return None
    m = re.search(r"https?://([^/]+)", low)
    if m:
        host = m.group(1)
        for c in (
            COOKIE_DIR / f"{host}_cookies.txt",
            COOKIE_DIR / f"www.{host.removeprefix('www.')}_cookies.txt",
        ):
            if c.exists() and c.stat().st_size > 0:
                return c
    if DEFAULT_COOKIE_PATH.exists() and DEFAULT_COOKIE_PATH.stat().st_size > 0:
        return DEFAULT_COOKIE_PATH
    files = sorted(COOKIE_DIR.glob("*.txt"))
    return files[0] if files else None


def _cookie_header_from_file(cookie: Optional[Path], url: str) -> str:
    if not cookie or not cookie.exists():
        return ""
    m = re.search(r"https?://([^/]+)", url)
    host = re.sub(r"^www\.", "", m.group(1).lower()) if m else ""
    pairs: List[str] = []
    for line in cookie.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            domain = parts[0].lstrip(".").lower()
            if not host or domain in host or host in domain:
                pairs.append(f"{parts[5]}={parts[6]}")
    return "; ".join(pairs)


def _merge_headers(track: dict, cookie: Optional[Path], url: str) -> Dict[str, str]:
    headers = dict(track.get("headers") or {})
    headers.setdefault("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64)")
    m = re.match(r"^(https?://[^/]+)", url)
    if m:
        origin = m.group(1)
        headers.setdefault("Origin", origin)
        headers.setdefault("Referer", origin + "/")
    if "Cookie" not in headers and "cookie" not in headers:
        cookie_hdr = _cookie_header_from_file(cookie, url)
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr
    return headers


def _probe_json_once(
    url: str, cookie: Optional[Path], proxy: Optional[str]
) -> Tuple[dict, List[dict], List[dict]]:
    cmd = [
        "yt-dlp", "-J", "--no-warnings", "--socket-timeout", "12", "--retries", "1",
        *ytdlp_runtime_args(),
    ]
    if proxy:
        cmd += ["--proxy", proxy]
    if cookie:
        cmd += ["--cookies", str(cookie)]
    cmd.append(url)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=75)
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0 or not out.startswith("{"):
        raise RuntimeError(err or out[:180] or "Non-JSON response")
    data = json.loads(out)
    videos, audios = [], []
    for f in data.get("formats") or []:
        fid, furl = f.get("format_id"), f.get("url")
        if not fid or not furl:
            continue
        vcodec, acodec = f.get("vcodec") or "none", f.get("acodec") or "none"
        h = f.get("height") or 0
        tbr = float(f.get("tbr") or f.get("abr") or 0)
        headers = f.get("http_headers") or data.get("http_headers") or {}
        proto = f.get("protocol") or ""
        mode = (
            "SEG"
            if (("m3u8" in proto.lower()) or (".m3u8" in furl.lower()) or ("dash" in proto.lower()))
            else "SPLIT"
        )
        if vcodec != "none" and h > 0:
            videos.append({
                "id": str(fid), "label": f"{h}p", "codec": vcodec.split(".")[0],
                "tbr": tbr, "height": int(h), "url": furl, "headers": headers,
                "protocol": proto, "mode": mode,
            })
        elif acodec != "none":
            audios.append({
                "id": str(fid), "lang": str(f.get("language") or "und").lower(),
                "codec": acodec.split(".")[0], "abr": tbr, "url": furl,
                "headers": headers, "protocol": proto, "mode": mode,
            })
    videos.sort(key=lambda x: (x["height"], x["tbr"]), reverse=True)
    audios.sort(key=lambda x: (0 if x["lang"].startswith(("te", "tel")) else 1, x["lang"], -x["abr"]))
    return data, videos[:12], audios[:18]


def probe_metadata_with_failover(
    url: str, cookie: Optional[Path]
) -> Tuple[dict, List[dict], List[dict], str]:
    errors: List[str] = []
    try:
        data, v, a = _probe_json_once(url, cookie, None)
        return data, v, a, f"direct({RENDER_REGION})"
    except Exception as exc:
        errors.append(f"direct({RENDER_REGION}) -> {str(exc)[:130]}")
        if is_no_proxy_url(url):
            hint = "" if cookie else " (Upload youtube.com_cookies.txt via /cookie if IP is bot-checked)"
            raise RuntimeError(f"Direct {RENDER_REGION} probe failed: {errors[-1]}{hint}")

    proxies = PROXY_POOL.get_candidates(limit=8)
    if not proxies:
        PROXY_POOL.refresh(force=True)
        proxies = PROXY_POOL.get_candidates(limit=8)
    for proxy in proxies:
        try:
            data, v, a = _probe_json_once(url, cookie, proxy)
            return data, v, a, proxy
        except Exception as exc:
            msg = str(exc)
            if "certificate_verify_failed" in msg.lower() or "self-signed" in msg.lower():
                PROXY_POOL.quarantine_proxy(proxy)
            errors.append(f"{proxy} -> {msg[:130]}")

    raise RuntimeError("Metadata probe failed:\n" + "\n".join(errors[-3:]))


# ---------------- UI Keyboards ----------------
def build_platforms_keyboard(job_id: str, active_key: str) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    row: List[InlineKeyboardButton] = []
    for idx, (label, key) in enumerate(PLATFORM_ITEMS):
        mark = "✓ " if key == active_key else ""
        row.append(InlineKeyboardButton(f"{mark}{label}"[:30], callback_data=f"p:{job_id}:{idx}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("⬅️ Back to Tracks", callback_data=f"back:{job_id}")])
    return InlineKeyboardMarkup(rows)


def build_selector_keyboard(s: RipSession) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = [
        [InlineKeyboardButton(f"📺 OTT: {s.platform_key} (Change)", callback_data=f"pmenu:{s.job_id}")]
    ]
    for idx, v in enumerate(s.videos[:5]):
        mark = "✅ " if s.selected_video == v["id"] else ""
        mode = v.get("mode") or ("SEG" if is_segmented_track(v) else "SPLIT")
        rows.append([InlineKeyboardButton(f"{mark}🎬 [{mode}] {v['label']} ({v['codec']})"[:64], callback_data=f"v:{s.job_id}:{idx}")])
    for idx, a in enumerate(s.audios[:8]):
        picked = a["id"] in s.selected_audios
        te = "🇮🇳 " if a["lang"].startswith(("te", "tel")) else ""
        mode = a.get("mode") or ("SEG" if is_segmented_track(a) else "SPLIT")
        rows.append([InlineKeyboardButton(f"{'🔊 ' if picked else '🎧 '}{te}[{mode}:{a['lang']}] {a['codec']}"[:64], callback_data=f"a:{s.job_id}:{idx}")])
    rows.append([
        InlineKeyboardButton(f"⚡ aria2c → {CONTAINER_EXT.upper()}", callback_data=f"g:{s.job_id}"),
        InlineKeyboardButton("🔄 Re-Probe", callback_data=f"r:{s.job_id}"),
        InlineKeyboardButton("❌", callback_data=f"x:{s.job_id}"),
    ])
    return InlineKeyboardMarkup(rows)


def format_session_summary(s: RipSession) -> str:
    return (
        f"🎬 **{s.title}** (`{s.platform_key}` · `{CONTAINER_EXT.upper()}`)\n"
        f"🌐 Meta: `{s.metadata_proxy or 'pending'}` | Sub Embed: `{'ON' if EMBED_SUBS else 'OFF'}`\n"
        f"• Video: `{s.selected_video or 'auto'}` | Audio: `{', '.join(s.selected_audios) or 'auto'}`"
    )


# ---------------- aria2c Direct Downloader + yt-dlp Fallback ----------------
async def _run_aria2_file(
    url: str, out_path: Path, headers: dict, msg: Message, label: str
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    conns = max(4, min(ARIA2_CONNS, 16))
    hdr_args = [f"--header={k}: {v}" for k, v in (headers or {}).items() if k and v]
    cmd = [
        "aria2c", "--dir", str(out_path.parent), "--out", out_path.name,
        "-x", str(conns), "-s", str(conns), "-k", "1M",
        "--file-allocation=none", "--continue=true",
        "--summary-interval=2", "--console-log-level=warn", *hdr_args, url,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    last_edit, pct, speed, frame = 0.0, 0.0, "0 B/s", 0
    assert proc.stdout is not None
    async for raw in proc.stdout:
        line = raw.decode(errors="ignore").strip()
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
                f"{spin} **aria2c [SPLIT {conns}x] — {label}**\n"
                f"`{progress_bar(pct)}` **{pct:.1f}%** | `{speed}`"
            )
            last_edit = now
    rc = await proc.wait()
    if rc != 0 or not out_path.exists():
        raise RuntimeError(f"aria2c split {label} failed (rc={rc})")
    return out_path


def _fetch_m3u8_segments(
    playlist_url: str, headers: dict
) -> Tuple[Optional[str], List[str]]:
    req = urllib.request.Request(playlist_url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=20) as resp:
        text = resp.read().decode("utf-8", errors="ignore")
    init_map: Optional[str] = None
    m_map = re.search(r'#EXT-X-MAP:URI="([^"]+)"', text)
    if m_map:
        init_map = urljoin(playlist_url, m_map.group(1))
    uris = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if uris and not any(u.endswith(".m3u8") or ".m3u8?" in u for u in uris[:3]):
        return init_map, [urljoin(playlist_url, u) for u in uris]
    return None, []


async def _ytdlp_direct_fallback(
    fmt_id: str, session_url: str, cookie: Optional[Path], out_path: Path, msg: Message, label: str
) -> Path:
    cmd = [
        "yt-dlp", "-f", fmt_id, "--no-warnings",
        "--concurrent-fragments", str(min(ARIA2_CONNS, 8)),
        "--newline",
        *ytdlp_runtime_args(),
        "-o", str(out_path), session_url,
    ]
    if cookie:
        cmd += ["--cookies", str(cookie)]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    tail: List[str] = []
    last_edit, frame = 0.0, 0
    assert proc.stdout is not None
    async for raw in proc.stdout:
        line = raw.decode(errors="ignore").strip()
        if line:
            tail = (tail + [line])[-5:]
        now = time.monotonic()
        if now - last_edit >= 2.5:
            spin = SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]
            frame += 1
            await msg.edit_text(f"{spin} **yt-dlp fallback — {label}**\n`{line[:90]}`")
            last_edit = now
    rc = await proc.wait()
    if rc != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError(" | ".join(tail[-2:]) or f"yt-dlp rc={rc}")
    return out_path


async def _download_track(
    track: dict,
    job_dir: Path,
    base: str,
    cookie: Optional[Path],
    msg: Message,
    session: Optional[RipSession] = None,
) -> Path:
    t_url = track["url"]
    headers = _merge_headers(track, cookie, t_url)
    hdr_args = [f"--header={k}: {v}" for k, v in headers.items() if k and v]

    if not is_segmented_track(track):
        try:
            return await _run_aria2_file(t_url, job_dir / f"{base}.bin", headers, msg, base)
        except Exception as exc:
            if session and track.get("id"):
                return await _ytdlp_direct_fallback(
                    track["id"], session.url, cookie, job_dir / f"{base}_ytdlp.bin", msg, base
                )
            raise

    init_map, segs = await asyncio.to_thread(_fetch_m3u8_segments, t_url, headers)
    if segs:
        seg_dir = job_dir / f"{base}_segs"
        seg_dir.mkdir(parents=True, exist_ok=True)
        entries: List[str] = []
        if init_map:
            entries.append(f"{init_map}\n  out=000000_init.seg")
        entries.extend(f"{u}\n  out={i+1:06d}.seg" for i, u in enumerate(segs))
        list_file = seg_dir / "segments.txt"
        list_file.write_text("\n".join(entries), encoding="utf-8")

        proc = await asyncio.create_subprocess_exec(
            "aria2c", "-i", str(list_file), "--dir", str(seg_dir),
            "-j", str(min(ARIA2_CONNS, 12)), "-x", "4", "-s", "4", "-k", "1M",
            "--file-allocation=none", "--continue=true",
            "--allow-overwrite=true", "--auto-file-renaming=false",
            "--console-log-level=notice", "--summary-interval=2", *hdr_args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        last_edit, frame = 0.0, 0
        assert proc.stdout is not None
        async for raw in proc.stdout:
            _ = raw
            now = time.monotonic()
            if now - last_edit >= 2.5:
                done = len([p for p in seg_dir.glob("*.seg") if p.stat().st_size > 0])
                total = len(entries)
                pct = (done / max(1, total)) * 100.0
                spin = SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]
                frame += 1
                await msg.edit_text(
                    f"{spin} **aria2c [SEG] — {base}**\n"
                    f"`{progress_bar(pct)}` **{pct:.1f}%** ({done}/{total})"
                )
                last_edit = now

        rc = await proc.wait()
        seg_files = [p for p in sorted(seg_dir.glob("*.seg")) if p.stat().st_size > 0]
        if rc == 0 and len(seg_files) == len(entries):
            merged = job_dir / f"{base}_merged.bin"
            with merged.open("wb") as dst:
                for sf in seg_files:
                    dst.write(sf.read_bytes())
            return merged

        if session and track.get("id"):
            try:
                return await _ytdlp_direct_fallback(
                    track["id"], session.url, cookie, job_dir / f"{base}_ytdlp.bin", msg, base
                )
            except Exception as fb_exc:
                raise RuntimeError(f"aria2c segments failed (rc={rc}) & yt-dlp fallback failed: {fb_exc}")
        raise RuntimeError(f"aria2c segments failed (rc={rc})")

    if session and track.get("id"):
        return await _ytdlp_direct_fallback(
            track["id"], session.url, cookie, job_dir / f"{base}_ytdlp.bin", msg, base
        )
    raise RuntimeError("Segmented download failed with no usable fallback.")


async def fetch_subtitles(url: str, cookie: Optional[Path], sub_dir: Path) -> List[Path]:
    if not EMBED_SUBS:
        return []
    sub_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        "yt-dlp", "--skip-download", "--write-subs", "--write-auto-subs",
        "--sub-langs", SUB_LANGS, "--sub-format", "srt/ass/vtt",
        "--no-warnings", *ytdlp_runtime_args(),
        "-o", str(sub_dir / "sub.%(ext)s"), url,
    ]
    if cookie:
        cmd += ["--cookies", str(cookie)]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    await proc.communicate()
    return sorted(
        p for p in sub_dir.iterdir()
        if p.is_file() and p.suffix.lower() in (".srt", ".ass", ".vtt") and p.stat().st_size > 0
    )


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
    pattern = str(file_path.with_suffix("")) + f".part%03d.{CONTAINER_EXT}"
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(file_path), "-c", "copy", "-map", "0",
            "-f", "segment", "-segment_time", str(seg_time), "-reset_timestamps", "1",
            pattern,
        ],
        check=True, capture_output=True, text=True,
    )
    return sorted(file_path.parent.glob(f"{file_path.stem}.part*.{CONTAINER_EXT}")) or [file_path]


# ---------------- Commands & Callbacks ----------------
async def register_bot_commands() -> None:
    try:
        await app.set_bot_commands([
            BotCommand("start", "Open Alien4K control panel"),
            BotCommand("rip", "Probe & rip URL: /rip <url>"),
            BotCommand("platforms", "Browse all 28 OTT platforms"),
            BotCommand("proxies", "Rotate & refresh metadata proxy APIs"),
            BotCommand("cookie", "Upload cookies.txt (incl. youtube.com)"),
            BotCommand("ping", "Check region & engine health"),
            BotCommand("help", "Usage guide"),
        ])
    except Exception as exc:
        log.warning("set_bot_commands skipped: %s", exc)


@app.on_message(filters.command(["start", "help"]) & filters.private)
async def cmd_start(client: Client, message: Message) -> None:
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    await message.reply_text(
        f"⚡ **Alien4K Ripper** (`{RENDER_REGION}` · `{CONTAINER_EXT.upper()}`)\n"
        f"• Proxy API: `{PROXY_POOL.active_api}` ({len(PROXY_POOL.live)} live)\n"
        f"• JS Runtime: `{YTDLP_JS_RUNTIME}` | Subs: `{'ON' if EMBED_SUBS else 'OFF'}`\n"
        f"• OTT Catalog: `{len(PLATFORMS)}` services"
    )


@app.on_message(filters.command("platforms") & filters.private)
async def cmd_platforms(client: Client, message: Message) -> None:
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    job_id = uuid.uuid4().hex[:8]
    sess = RipSession(job_id=job_id, user_id=message.from_user.id, url="")
    STORE.save(sess, message.chat.id)
    await message.reply_text(
        "📺 **Supported OTT Services**",
        reply_markup=build_platforms_keyboard(job_id, sess.platform_key),
    )


@app.on_message(filters.command("proxies") & filters.private)
async def cmd_proxies(client: Client, message: Message) -> None:
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    st = await message.reply_text("⠋ Rotating proxy APIs...")
    cnt = await asyncio.to_thread(PROXY_POOL.refresh, True)
    await st.edit_text(f"🌐 API: `{PROXY_POOL.active_api}` | Live: `{cnt}`")


@app.on_message(filters.command("ping") & filters.private)
async def cmd_ping(client: Client, message: Message) -> None:
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    yt_cookie = YOUTUBE_COOKIE_PATH.exists() and YOUTUBE_COOKIE_PATH.stat().st_size > 0
    await message.reply_text(
        f"📡 Region: `{RENDER_REGION}` | Port: `{PORT}` | YT Cookie: `{'yes' if yt_cookie else 'no'}`"
    )


@app.on_message(filters.command("cookie") & filters.private)
async def cmd_cookie(client: Client, message: Message) -> None:
    if not is_authorized(message.from_user.id if message.from_user else None):
        return
    AWAITING_COOKIE_USERS.add(message.from_user.id)
    await message.reply_text(
        f"🍪 Send `cookies.txt` (name it `youtube.com_cookies.txt` for YouTube, "
        f"or default `{DEFAULT_COOKIE_PATH}`)."
    )


@app.on_message(filters.document & filters.private)
async def handle_cookie(client: Client, message: Message) -> None:
    uid = message.from_user.id if message.from_user else 0
    if not is_authorized(uid):
        return
    fname = (message.document.file_name or "").lower()
    if uid not in AWAITING_COOKIE_USERS and not fname.endswith(".txt"):
        return
    if "youtube" in fname:
        dest = YOUTUBE_COOKIE_PATH
    elif "cookie" in fname:
        dest = COOKIE_DIR / sanitize_filename(message.document.file_name)
    else:
        dest = DEFAULT_COOKIE_PATH
    await message.download(file_name=str(dest))
    AWAITING_COOKIE_USERS.discard(uid)
    await message.reply_text(f"✅ Saved `{dest}`.")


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
    st = await message.reply_text(f"⠋ Probing metadata (`{RENDER_REGION}`)...")
    try:
        data, videos, audios, meta_src = await asyncio.to_thread(
            probe_metadata_with_failover, url, cookie
        )
    except Exception as exc:
        await st.edit_text(f"❌ `{exc}`")
        return

    job_id = uuid.uuid4().hex[:8]
    te = [a["id"] for a in audios if a["lang"].startswith(("te", "tel"))]
    low = url.lower()
    plat_key = (
        "YOUTUBE"
        if is_no_proxy_url(url)
        else (
            "JIOHOTSTAR"
            if "hotstar" in low
            else ("AMZN" if "primevideo" in low or "amazon" in low else ("NETFLIX" if "netflix" in low else "WEB-DL"))
        )
    )
    sess = RipSession(
        job_id=job_id,
        user_id=message.from_user.id,
        url=data.get("webpage_url") or url,
        platform_key=plat_key,
        title=sanitize_filename(data.get("title") or "Release"),
        source=plat_key,
        videos=videos,
        audios=audios,
        selected_video=videos[0]["id"] if videos else None,
        selected_audios=te[:1] if te else ([audios[0]["id"]] if audios else []),
        metadata_proxy=meta_src,
    )
    STORE.save(sess, message.chat.id)
    await st.edit_text(format_session_summary(sess), reply_markup=build_selector_keyboard(sess))


@app.on_callback_query()
async def handle_callback(client: Client, query: CallbackQuery) -> None:
    raw = query.data or ""
    parts = raw.split(":")
    if len(parts) < 2:
        await query.answer()
        return
    action, job_id = parts[0], parts[1]
    loaded = STORE.load(job_id)
    if not loaded:
        await query.answer("Session expired — send /rip <url> again.", show_alert=True)
        return
    sess, chat_id = loaded

    if action == "pmenu":
        await query.answer()
        await query.message.edit_reply_markup(
            reply_markup=build_platforms_keyboard(job_id, sess.platform_key)
        )
    elif action == "back":
        await query.answer()
        await query.message.edit_text(
            format_session_summary(sess), reply_markup=build_selector_keyboard(sess)
        )
    elif action == "p" and len(parts) == 3 and parts[2].isdigit():
        idx = int(parts[2])
        if 0 <= idx < len(PLATFORM_ITEMS):
            _, key = PLATFORM_ITEMS[idx]
            sess.platform_key = key
            sess.source = key
            STORE.save(sess, chat_id)
            await query.answer(f"Platform: {key}")
            if sess.url:
                await query.message.edit_text(
                    format_session_summary(sess), reply_markup=build_selector_keyboard(sess)
                )
            else:
                await query.message.edit_reply_markup(
                    reply_markup=build_platforms_keyboard(job_id, key)
                )
    elif action == "v" and len(parts) == 3 and parts[2].isdigit():
        idx = int(parts[2])
        if 0 <= idx < len(sess.videos):
            sess.selected_video = sess.videos[idx]["id"]
            STORE.save(sess, chat_id)
            await query.answer(f"Video: {sess.videos[idx]['label']}")
            await query.message.edit_text(
                format_session_summary(sess), reply_markup=build_selector_keyboard(sess)
            )
    elif action == "a" and len(parts) == 3 and parts[2].isdigit():
        idx = int(parts[2])
        if 0 <= idx < len(sess.audios):
            aid = sess.audios[idx]["id"]
            if aid in sess.selected_audios:
                sess.selected_audios.remove(aid)
            else:
                sess.selected_audios.append(aid)
            STORE.save(sess, chat_id)
            await query.answer("Audio updated")
            await query.message.edit_text(
                format_session_summary(sess), reply_markup=build_selector_keyboard(sess)
            )
    elif action == "r":
        await query.answer("Re-probing...")
        cookie = find_cookie_for_url(sess.url)
        try:
            data, v, a, src = await asyncio.to_thread(
                probe_metadata_with_failover, sess.url, cookie
            )
            sess.videos, sess.audios, sess.metadata_proxy = v, a, src
            STORE.save(sess, chat_id)
            await query.message.edit_text(
                format_session_summary(sess), reply_markup=build_selector_keyboard(sess)
            )
        except Exception as exc:
            await query.message.edit_text(f"❌ Re-probe failed: `{exc}`")
    elif action == "x":
        STORE.delete(job_id)
        await query.answer("Cancelled")
        await query.message.edit_text("🛑 Cancelled.")
    elif action == "g":
        if job_id in ACTIVE_RUNS:
            await query.answer("Already downloading...", show_alert=True)
            return
        await query.answer("Starting pipeline...")
        asyncio.create_task(run_pipeline(query.message, sess))


async def run_pipeline(msg: Message, sess: RipSession) -> None:
    ACTIVE_RUNS.add(sess.job_id)
    job_dir = WORK_DIR / sess.job_id
    out_name = f"{sess.title}.{sess.year}.{sess.source}.{CONTAINER_EXT.upper()}-{sess.tag}.{CONTAINER_EXT}"
    final_media = job_dir / out_name
    try:
        vid_map = {v["id"]: v for v in sess.videos}
        aud_map = {a["id"]: a for a in sess.audios}
        vid = vid_map.get(sess.selected_video or "") or (sess.videos[0] if sess.videos else None)
        auds = [aud_map[aid] for aid in sess.selected_audios if aid in aud_map]
        cookie = find_cookie_for_url(sess.url)
        if not vid:
            raise RuntimeError("No video track in session.")

        v_file = await _download_track(vid, job_dir, "video", cookie, msg, sess)
        a_files = [
            await _download_track(at, job_dir, f"audio_{i}", cookie, msg, sess)
            for i, at in enumerate(auds)
        ]
        sub_files = await fetch_subtitles(sess.url, cookie, job_dir / "subs")

        await msg.edit_text(f"🔧 **Lossless Muxing `{CONTAINER_EXT.upper()}` (`ffmpeg -c copy`)...**")
        ff_cmd = ["ffmpeg", "-y", "-i", str(v_file)]
        for af in a_files:
            ff_cmd += ["-i", str(af)]
        for sf in sub_files:
            ff_cmd += ["-i", str(sf)]

        ff_cmd += ["-map", "0:v:0"]
        for i in range(len(a_files)):
            ff_cmd += ["-map", f"{i+1}:a:0?"]
        if not a_files:
            ff_cmd += ["-map", "0:a?"]

        sub_input_offset = 1 + len(a_files)
        for s_idx in range(len(sub_files)):
            ff_cmd += ["-map", f"{sub_input_offset + s_idx}:0"]

        ff_cmd += ["-c:v", "copy", "-c:a", "copy"]
        if sub_files:
            ff_cmd += ["-c:s", "mov_text" if CONTAINER_EXT == "mp4" else "srt"]
        ff_cmd.append(str(final_media))

        proc = await asyncio.create_subprocess_exec(
            *ff_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        ff_out, _ = await proc.communicate()
        if proc.returncode != 0 or not final_media.exists():
            # Retry without embedded subs in case of ASS/VTT container mismatch
            retry_cmd = [
                "ffmpeg", "-y", "-i", str(v_file),
                *[x for af in a_files for x in ("-i", str(af))],
                "-map", "0:v:0",
                *[x for i in range(len(a_files)) for x in ("-map", f"{i+1}:a:0?")],
                *(["-map", "0:a?"] if not a_files else []),
                "-c", "copy", str(final_media),
            ]
            p2 = await asyncio.create_subprocess_exec(
                *retry_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
            )
            await p2.communicate()
            if p2.returncode != 0 or not final_media.exists():
                raise RuntimeError(f"ffmpeg mux failed: {ff_out.decode(errors='ignore')[-200:]}")

        parts = await asyncio.to_thread(split_file_if_needed, final_media)
        for idx, part in enumerate(parts, start=1):
            up_start, last_edit = time.monotonic(), 0.0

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

        STORE.delete(sess.job_id)
        await msg.edit_text(f"✅ Done: `{out_name}` ({len(parts)} part(s)).")
    except Exception as exc:
        await msg.edit_text(f"❌ Pipeline error:\n`{str(exc)[:500]}`")
    finally:
        ACTIVE_RUNS.discard(sess.job_id)
        shutil.rmtree(job_dir, ignore_errors=True)


# ---------------- Render Web Service Health Server ----------------
async def start_health_server() -> Optional[asyncio.AbstractServer]:
    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await reader.read(1024)
            body = json.dumps(
                {
                    "status": "ok",
                    "region": RENDER_REGION,
                    "api": PROXY_POOL.active_api,
                    "live": len(PROXY_POOL.live),
                    "js_runtime": YTDLP_JS_RUNTIME,
                }
            ).encode()
            writer.write(
                f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    try:
        srv = await asyncio.start_server(handle, "0.0.0.0", PORT)
        log.info("Health server on 0.0.0.0:%s", PORT)
        return srv
    except Exception as exc:
        log.warning("Health server skipped on %s: %s", PORT, exc)
        return None


async def main() -> None:
    warm_binaries()
    srv = await start_health_server()
    try:
        await app.start()
        await register_bot_commands()
        live = await asyncio.to_thread(PROXY_POOL.refresh, False)
        log.info(
            "Online | region=%s | api=%s | live=%s | js=%s",
            RENDER_REGION,
            PROXY_POOL.active_api,
            live,
            YTDLP_JS_RUNTIME,
        )
        await asyncio.Event().wait()
    finally:
        try:
            await app.stop()
        except Exception:
            pass
        if srv:
            srv.close()
            await srv.wait_closed()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception:
        log.critical("Fatal error:\n%s", traceback.format_exc())
        raise SystemExit(1)
