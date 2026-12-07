import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiofiles
import aiohttp


TRACK_ID = re.compile(r"[A-Za-z0-9]{22}")
TRACK_PATH = re.compile(r"/(?:intl-[A-Za-z]{2}(?:-[A-Za-z]{2})?/)?track/([A-Za-z0-9]{22})/?")
TELEGRAM_LIMIT = 50_000_000
SOURCE_LIMIT = 150_000_000
COVER_LIMIT = 10_000_000
AUDIO_FORMATS = "mp3,flac,wav,aiff,ogg,mov,mp4,m4a,3gp,3g2,mj2"
LOSSLESS_CODECS = {"flac", "alac"}


class AudioError(Exception):
    pass


def track_id(text: str) -> str | None:
    text = text.strip()
    if any(character.isspace() for character in text):
        return None
    try:
        url = urlsplit(text)
    except ValueError:
        return None
    if url.scheme not in {"https", "http"} or url.netloc.lower() != "open.spotify.com":
        return None
    match = TRACK_PATH.fullmatch(url.path)
    return match[1] if match else None


@dataclass(frozen=True)
class Track:
    source: str
    title: str
    artist: str
    album: str = ""
    artwork: str = ""
    attribution: str = ""


def load_catalog(path: Path) -> dict[str, Track]:
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError("Invalid catalog")
    catalog = {}
    for key, entry in raw.items():
        if not TRACK_ID.fullmatch(key) or not isinstance(entry, dict):
            raise ValueError("Invalid catalog")
        track = Track(**entry)
        for value in (track.source, track.title, track.artist, track.album, track.artwork, track.attribution):
            if not isinstance(value, str) or "\x00" in value:
                raise ValueError("Invalid catalog")
        if not all(value.strip() for value in (track.source, track.title, track.artist)):
            raise ValueError("Invalid catalog")
        catalog[key] = track
    return catalog


def jamendo_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return (parts.scheme == "https" and parts.username is None
                and parts.port in (None, 443) and
                (host == "jamendo.com" or host.endswith(".jamendo.com")))
    except ValueError:
        return False


async def get_asset(
    source: str, root: Path, destination: Path, http: aiohttp.ClientSession, limit: int,
    *, jamendo: bool = False,
) -> Path:
    try:
        url = urlsplit(source)
    except ValueError:
        raise AudioError("Authorized source is unavailable.") from None
    if not url.scheme and not url.netloc:
        path = (root / source).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise AudioError("Authorized source is unavailable.")
        if path.stat().st_size > limit:
            raise AudioError("Source file is too large.")
        return path
    if url.scheme != "https" or not url.hostname or url.username is not None:
        raise AudioError("Authorized source is unavailable.")
    for _ in range(4 if jamendo else 1):
        if jamendo and not jamendo_url(source):
            break
        async with http.get(source, allow_redirects=False) as response:
            location = response.headers.get("Location") if jamendo else None
            if location and response.status in (301, 302, 303, 307, 308):
                try:
                    source = urljoin(source, location)
                except ValueError:
                    break
                continue
            if response.status != 200:
                break
            if response.content_length is not None and response.content_length > limit:
                raise AudioError("Source file is too large.")
            size = 0
            async with aiofiles.open(destination, "wb") as file:
                async for chunk in response.content.iter_chunked(64 * 1024):
                    size += len(chunk)
                    if size > limit:
                        raise AudioError("Source file is too large.")
                    await file.write(chunk)
            return destination
    raise AudioError("Authorized source is unavailable.")


async def run_media(*args: str) -> bytes:
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout=45)
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()
    if process.returncode:
        raise AudioError("Audio processing failed.")
    return output


def encoding(stream: dict) -> list[str]:
    codec = stream["codec_name"]
    if codec == "mp3":
        return ["-c:a", "copy"]
    if codec in LOSSLESS_CODECS or codec.startswith("pcm_"):
        return ["-c:a", "libmp3lame", "-q:a", "0"]
    # Pick the highest standard MP3 bitrate at or below the source bitrate.
    try:
        bitrate = int(stream.get("bit_rate", 0))
    except (ValueError, TypeError):
        raise AudioError("Source quality could not be verified.") from None
    rates = (320, 256, 224, 192, 160, 128, 112, 96, 80, 64, 56, 48, 40, 32)
    for rate in rates:
        if rate * 1000 <= bitrate:
            return ["-c:a", "libmp3lame", "-b:a", f"{rate}k"]
    raise AudioError("Source quality could not be verified.")


async def prepare_mp3(
    track: Track, root: Path, scratch: Path, http: aiohttp.ClientSession,
    *, downloaded: Path | None = None,
) -> Path:
    source = downloaded
    if source is None:
        source = await get_asset(
            track.source, root, scratch / "source", http, SOURCE_LIMIT,
            jamendo=bool(track.attribution) and jamendo_url(track.source),
        )
    whitelist = ["-protocol_whitelist", "file", "-format_whitelist", AUDIO_FORMATS]
    probe = await run_media(
        "ffprobe", "-v", "error", *whitelist, "-show_entries",
        "stream=index,codec_type,codec_name,bit_rate:stream_disposition=attached_pic:format_tags=album",
        "-of", "json", str(source),
    )
    info = json.loads(probe)
    streams = info["streams"]
    tags = info.get("format", {}).get("tags", {})
    embedded_album = next((value for key, value in tags.items() if key.casefold() == "album"), "")
    album = track.album or embedded_album
    audio = next((stream for stream in streams if stream["codec_type"] == "audio"), None)
    if audio is None:
        raise AudioError("Source has no audio.")
    inputs = [*whitelist, "-i", str(source)]
    mappings = ["-map", f"0:{audio['index']}"]
    if track.artwork:
        cover = await get_asset(track.artwork, root, scratch / "cover", http, COVER_LIMIT)
        inputs += ["-protocol_whitelist", "file", "-format_whitelist", "jpeg_pipe,png_pipe",
                   "-i", str(cover)]
        mappings += ["-map", "1:v:0", "-c:v", "copy", "-disposition:v", "attached_pic"]
    else:
        picture = next(
            (stream for stream in streams
             if stream.get("disposition", {}).get("attached_pic")
             and stream["codec_name"] in {"mjpeg", "png"}),
            None,
        )
        if picture:
            mappings += ["-map", f"0:{picture['index']}", "-c:v", "copy",
                         "-disposition:v", "attached_pic"]
    output = scratch / "track.mp3"
    credit = ["-metadata", f"comment={track.attribution}"] if track.attribution else []
    await run_media(
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-filter_threads", "1", *inputs,
        *mappings, *encoding(audio), "-map_metadata", "-1", "-id3v2_version", "3",
        "-metadata", f"title={track.title}", "-metadata", f"artist={track.artist}",
        "-metadata", f"album={album}", *credit, str(output),
    )
    if output.stat().st_size > TELEGRAM_LIMIT:
        raise AudioError("Audio is too large for Telegram.")
    return output
