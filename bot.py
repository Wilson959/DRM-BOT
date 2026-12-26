import asyncio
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
from urllib.parse import urljoin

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
ARIA2_CONNS = int(os.environ.get("ARIA2_CONNS", "16"))

COOKIE_DIR.mkdir(parents=True, exist_ok=True)
WORK_DIR.mkdir(parents=True, exist_ok=True)
DEFAULT_COOKIE_PATH = COOKIE_DIR / "www.hotstar.com_cookies.txt"
SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]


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
        manifest_url = f.get("manifest_url") or ""

        if vcodec != "none" and height > 0:
            videos.append(
                {
                    "id": str(fid),
                    "label": f"{height}p",
                    "codec": vcodec.split(".")[0],
                    "tbr": tbr,
                    "height": int(height),
                    "url": furl,
                    "manifest_url": manifest_url,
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
                    "manifest_url": manifest_url,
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


def _build_aria2_headers(headers: dict) -> List[str]:
    args: List[str] = []
    for k, v in (headers or {}).items():
        if k and v:
            args.append(f"--header={k}: {v}")
    return args


def _fetch_m3u8_segments(playlist_url: str, headers: dict, cookie_path: Optional[Path]) -> List[str]:
    req = urllib.request.Request(playlist_url, headers=headers or {})
    if cookie_path and cookie_path.exists():
        # Basic Cookie header fallback if needed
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
    # If it's a media playlist, return resolved segment URLs
    if uris and not any(u.endswith(".m3u8") or ".m3u8?" in u for u in uris[:3]):
        return [urljoin(playlist_url, u) for u in uris]
    return []


async def _run_aria2_file(
    url: str,
    out_path: Path,
    headers: dict,
    msg: Message,
    label: str,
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
    tail_lines: List[str] = []
    last_edit = 0.0
    pct, speed, frame = 0.0, "0 B/s", 0

    assert proc.stdout is not None
    async for raw in proc.stdout:
        line = raw.decode(errors="ignore").strip()
        if line:
            tail_lines.append(line)
            tail_lines = tail_lines[-6:]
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
                f"`{'▰' * int(pct/100*12) + '▱' * (12 - int(pct/100*12))}` **{pct:.1f}%** | `{speed}`"
            )
            last_edit = now

    rc = await proc.wait()
    if rc != 0 or not out_path.exists():
        raise RuntimeError(f"aria2c {label} failed (rc={rc}): {' | '.join(tail_lines[-2:])}")
    return out_path


async def _run_aria2_segments(
    segments: List[str],
    seg_dir: Path,
    headers: dict,
    msg: Message,
    label: str,
) -> Path:
    seg_dir.mkdir(parents=True, exist_ok=True)
    list_file = seg_dir / "segments.txt"
    entries = []
    for idx, seg_url in enumerate(segments):
        entries.append(f"{seg_url}\n  out={idx:06d}.seg")
    list_file.write_text("\n".join(entries), encoding="utf-8")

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
    tail_lines: List[str] = []
    last_edit = 0.0
    frame = 0

    assert proc.stdout is not None
    async for raw in proc.stdout:
        line = raw.decode(errors="ignore").strip()
        if line:
            tail_lines.append(line)
            tail_lines = tail_lines[-6:]
        now = time.monotonic()
        if now - last_edit >= 2.5:
            done = len(list(seg_dir.glob("*.seg")))
            pct = (done / max(1, len(segments))) * 100.0
            spin = SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]
            frame += 1
            await msg.edit_text(
                f"{spin} **aria2c Segments — {label}**\n"
                f"`{'▰' * int(pct/100*12) + '▱' * (12 - int(pct/100*12))}` **{pct:.1f}%** ({done}/{len(segments)})"
            )
            last_edit = now

    rc = await proc.wait()
    seg_files = sorted(seg_dir.glob("*.seg"))
    if rc != 0 and not seg_files:
        raise RuntimeError(f"aria2c segment DL failed (rc={rc}): {' | '.join(tail_lines[-2:])}")

    merged = seg_dir.parent / f"{label}_merged.bin"
    with merged.open("wb") as dst:
        for sf in seg_files:
            dst.write(sf.read_bytes())
    return merged


async def _download_track_with_aria2(
    track: dict,
    out_dir: Path,
    base_name: str,
    cookie_path: Optional[Path],
    msg: Message,
) -> Path:
    t_url = track["url"]
    headers = track.get("headers") or {}
    proto = (track.get("protocol") or "").lower()

    if "m3u8" in proto or ".m3u8" in t_url.lower():
        segments = await asyncio.to_thread(_fetch_m3u8_segments, t_url, headers, cookie_path)
        if segments:
            return await _run_aria2_segments(segments, out_dir / f"{base_name}_segs", headers, msg, base_name)

    return await _run_aria2_file(t_url, out_dir / f"{base_name}.bin", headers, msg, base_name)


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

        cookie_path = None
        for c in sorted(COOKIE_DIR.glob("*.txt")):
            if c.stat().st_size > 0:
                cookie_path = c
                break

        if vid_track:
            # Direct proxy-free aria2c multi-connection download for video + selected audios
            vid_file = await _download_track_with_aria2(vid_track, job_dir, "video", cookie_path, msg)
            aud_files: List[Path] = []
            for idx, at in enumerate(aud_tracks):
                af = await _download_track_with_aria2(at, job_dir, f"audio_{idx}", cookie_path, msg)
                aud_files.append(af)

            await msg.edit_text("🔧 **Muxing video + audio into MKV (`ffmpeg -c copy`)...**")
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
                # Fallback to direct yt-dlp without proxy if raw segments weren't muxable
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
        else:
            raise RuntimeError("No video track available in session.")

        # Split >4 GB and upload via cbgram
        size = final_mkv.stat().st_size
        if size > MAX_PART_BYTES:
            parts_count = math.ceil(size / MAX_PART_BYTES)
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(final_mkv)],
                capture_output=True, text=True,
            )
            dur = float(probe.stdout.strip() or "0")
            seg_time = max(1, int(dur / parts_count)) if dur > 0 else 1800
            pattern = str(final_mkv.with_suffix("")) + ".part%03d.mkv"
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(final_mkv), "-c", "copy", "-map", "0", "-f", "segment", "-segment_time", str(seg_time), "-reset_timestamps", "1", pattern],
                check=True, capture_output=True, text=True,
            )
            parts = sorted(job_dir.glob(f"{final_mkv.stem}.part*.mkv"))
        else:
            parts = [final_mkv]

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
                    f"`{'▰' * int(pct/100*12) + '▱' * (12 - int(pct/100*12))}` **{pct:.1f}%** | `{spd}`"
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
