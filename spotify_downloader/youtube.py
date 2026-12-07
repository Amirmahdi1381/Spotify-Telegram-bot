"""Find creator-authorized downloads using YouTube metadata."""

import asyncio
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

from .audio import AudioError, SOURCE_LIMIT, Track, prepare_mp3, run_media
from .discovery import LICENSE, Discovery, DiscoveryError, normalized


CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
WORKER = Path(__file__).with_name("yt_dlp_worker.py")
FIELDS = "%(.{id,channel_id,availability,live_status,title,track,artist,artists,album,duration,description})j"
STREAM_DOMAINS = ("youtube.com", "youtu.be", "youtube-nocookie.com", "googlevideo.com")


def https_host(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        if (parts.scheme == "https" and parts.hostname and parts.username is None
                and parts.port in (None, 443) and not re.search(r"[\s\\\\]", url)):
            return parts.hostname
    except ValueError:
        pass
    return None


def select_download(spotify: dict, entries: list[dict], channels: set[str], host: str) -> Track | None:
    title = spotify["name"]
    artist = ", ".join(credit["name"] for credit in spotify["artists"])
    album = spotify["album"]["name"]
    if not all(normalized(value) and "\x00" not in value for value in (title, artist, album)):
        return None

    matches = {}
    for video in entries:
        video_id = video.get("id")
        if (not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id)
                or video.get("channel_id") not in channels or video.get("availability") != "public"
                or video.get("live_status") != "not_live"):
            continue

        fields = {}
        for line in (video.get("description") or "").splitlines():
            label, separator, value = line.partition(":")
            if separator:
                fields.setdefault(label.strip().lower(), []).append(value.strip())

        # Ignore conflicting declarations and match artist, title, album and known duration exactly.
        requested = ("download", "license", "artwork", "track", "artist", "album")
        if any(len(fields.get(label, [])) > 1 for label in requested):
            continue
        metadata = {label: fields.get(label, [""])[0] for label in requested}
        video_artists = video.get("artists") or []
        identified = (
            video.get("track") or metadata["track"] or video.get("title"),
            ", ".join(video_artists) or video.get("artist") or metadata["artist"],
            video.get("album") or metadata["album"],
        )
        if any(not isinstance(value, str) or normalized(value) != normalized(expected)
               for value, expected in zip(identified, (title, artist, album))):
            continue
        duration = spotify.get("duration_ms")
        video_duration = video.get("duration")
        if duration is not None and (
            not isinstance(video_duration, (int, float)) or abs(video_duration * 1000 - duration) > 1000
        ):
            continue
        source, artwork, license_url = (metadata[label] for label in ("download", "artwork", "license"))
        if https_host(source) != host or not LICENSE.fullmatch(license_url):
            continue
        if artwork and https_host(artwork) != host:
            continue
        credit = f"{title} — {artist} | https://www.youtube.com/watch?v={video_id} | {license_url} | Prepared as MP3 for Telegram"
        matches[video_id] = Track(source, title, artist, album, artwork, credit)

    return next(iter(matches.values())) if len(matches) == 1 else None


class YoutubeDiscovery:
    def __init__(
        self, spotify: Discovery, profile: Path, channels: str, origin: str,
        *, python: str = sys.executable,
    ):
        self.spotify = spotify
        self.profile = profile
        self.python = python
        self.channels = {channel.strip() for channel in channels.split(",")}
        self.host = https_host(origin)
        if (not self.host or urlsplit(origin).path not in ("", "/")
                or urlsplit(origin).query or urlsplit(origin).fragment
                or any(self.host == domain or self.host.endswith("." + domain)
                       for domain in STREAM_DOMAINS)
                or not all(CHANNEL_ID.fullmatch(channel) for channel in self.channels)):
            raise ValueError("Invalid trusted YouTube channels or download origin")

    async def find(self, key: str) -> Track | None:
        message = "YouTube lookup failed. Check the network and renew the dedicated Firefox sign-in."
        try:
            async with asyncio.timeout(25):
                spotify = await self.spotify.spotify_track(key)
                if spotify is None:
                    return None
            if not (self.profile / "cookies.sqlite").is_file():
                raise AudioError(message)
            artist = ", ".join(credit["name"] for credit in spotify["artists"])
            query = f'ytsearch8:{spotify["name"]} {artist} {spotify["album"]["name"]}'
            metadata = await run_media(
                self.python, str(WORKER),
                "--ignore-config", "--no-cache-dir", "--no-plugin-dirs", "--no-remote-components",
                "--no-cookies", "--cookies-from-browser", f"firefox:{self.profile}",
                "--skip-download", "--no-playlist", "--no-check-formats", "--retries", "0",
                "--extractor-retries", "0", "--socket-timeout", "6", "--print", FIELDS,
                "--", query,
            )
            entries = [json.loads(line) for line in metadata.splitlines() if line.strip()]
            return select_download(spotify, entries, self.channels, self.host)
        except (aiohttp.ClientError, DiscoveryError, AudioError, OSError, TimeoutError,
                TypeError, KeyError, ValueError, AttributeError):
            raise AudioError(message) from None

    async def retrieve(self, track: Track, scratch: Path) -> Path:
        if https_host(track.source) != self.host:
            raise AudioError("Publisher download is outside the configured origin.")
        output = scratch / "source"
        try:
            await run_media(
                self.python, str(WORKER), "publisher-download",
                track.source, str(output), str(SOURCE_LIMIT),
            )
        except (AudioError, TimeoutError, OSError):
            raise AudioError("Publisher download failed. Check the download link and network.") from None
        try:
            return await prepare_mp3(
                track, scratch, scratch, self.spotify.http, downloaded=output,
            )
        except AudioError as error:
            if str(error) == "Audio processing failed.":
                raise AudioError("FFmpeg could not convert the publisher file to MP3.") from None
            raise
        except (TimeoutError, OSError):
            raise AudioError("MP3 conversion failed. Check FFmpeg and the source file.") from None
