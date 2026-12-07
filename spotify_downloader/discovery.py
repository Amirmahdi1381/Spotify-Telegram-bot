import asyncio
import json
import re
import unicodedata
from html.parser import HTMLParser

import aiohttp

from .audio import Track, jamendo_url, track_id


SPOTIFY_OEMBED = "https://open.spotify.com/oembed"
SPOTIFY_TRACKS = "https://open.spotify.com/track"
PAGE_LIMIT = 512 * 1024
JAMENDO_TRACKS = "https://api.jamendo.com/v3.0/tracks/"
# These licenses permit redistribution of the converted audio with attribution.
LICENSE = re.compile(r"https?://creativecommons\.org/(?:publicdomain/zero/1\.0|licenses/by/[234]\.0)/?")


class DiscoveryError(Exception):
    pass


def normalized(value: str) -> str:
    # Preserve version qualifiers, punctuation and diacritics.
    return " ".join(unicodedata.normalize("NFC", value).casefold().split())


class PublicTrackPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.meta: dict[str, str] = {}
        self.recording: dict = {}
        self.schema: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "meta":
            key = attributes.get("property") or attributes.get("name")
            value = attributes.get("content")
            if key and value:
                self.meta.setdefault(key, value)
        if tag == "script" and attributes.get("type") == "application/ld+json":
            self.schema = []

    def handle_data(self, data: str) -> None:
        if self.schema is not None:
            self.schema.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "script" or self.schema is None:
            return
        try:
            item = json.loads("".join(self.schema))
            if isinstance(item, dict) and item.get("@type") == "MusicRecording":
                self.recording = item
        except ValueError:
            pass
        self.schema = None


def public_metadata(key: str, embed: dict, html: str) -> dict | None:
    page = PublicTrackPage()
    page.feed(html)
    if "og:url" in page.meta and track_id(page.meta["og:url"]) != key:
        return None

    recording = page.recording
    title = recording.get("name") or page.meta.get("og:title")
    artists = recording.get("byArtist") or []
    if isinstance(artists, dict):
        artists = [artists]
    artist_names = [credit["name"] for credit in artists
                    if isinstance(credit, dict) and isinstance(credit.get("name"), str)]
    album_data = recording.get("inAlbum")
    album = album_data.get("name") if isinstance(album_data, dict) else None

    # Spotify's public Open Graph description can carry artist and album together.
    description = page.meta.get("og:description", "")
    release = re.fullmatch(r"(.+?) · (.+?) · Song(?: · [0-9]{4})?", description)
    if release:
        if not artist_names:
            artist_names = [release[1]]
        if not album:
            album = release[2]
    if not title or not album or not artist_names:
        return None

    artist = ", ".join(artist_names)
    embed_title = embed["title"]
    if normalized(embed_title) not in {
        normalized(title), normalized(f"{title} - song and lyrics by {artist}"),
    }:
        return None

    metadata = {"name": title, "artists": [{"name": name} for name in artist_names],
                "album": {"name": album}}
    seconds = page.meta.get("music:duration", "")
    if re.fullmatch(r"[1-9][0-9]{0,5}", seconds):
        metadata["duration_ms"] = int(seconds) * 1000
    isrc = recording.get("isrcCode") or page.meta.get("music:isrc", "")
    if isinstance(isrc, str) and re.fullmatch(r"[A-Za-z]{2}[A-Za-z0-9]{3}[0-9]{7}", isrc):
        metadata["external_ids"] = {"isrc": isrc}
    return metadata


class Discovery:
    def __init__(self, http: aiohttp.ClientSession, jamendo_id: str):
        self.http = http
        self.jamendo_id = jamendo_id

    async def spotify_track(self, key: str) -> dict | None:
        url = f"{SPOTIFY_TRACKS}/{key}"
        async with self.http.get(
            SPOTIFY_OEMBED, params={"url": url}, allow_redirects=False,
        ) as response:
            if response.status in (401, 403, 404):
                return None
            if response.status != 200:
                raise DiscoveryError
            embed = await response.json()
        if not isinstance(embed.get("title"), str) or not embed["title"].strip():
            return None

        # oEmbed commonly exposes only the title. Read public page metadata for the release.
        async with self.http.get(url, allow_redirects=False) as response:
            if response.status in (401, 403, 404):
                return None
            if response.status != 200:
                raise DiscoveryError
            head = bytearray()
            async for chunk in response.content.iter_chunked(16 * 1024):
                head.extend(chunk[:PAGE_LIMIT - len(head)])
                if b"</head>" in head.lower() or len(head) == PAGE_LIMIT:
                    break
        return public_metadata(key, embed, head.decode("utf-8", errors="replace"))

    async def find(self, key: str) -> Track | None:
        try:
            async with asyncio.timeout(25):
                spotify = await self.spotify_track(key)
                if spotify is None:
                    return None
                async with self.http.get(
                    JAMENDO_TRACKS, params={
                        "client_id": self.jamendo_id, "format": "json", "limit": 50,
                        "name": spotify["name"],
                        "artist_name": ", ".join(credit["name"] for credit in spotify["artists"]),
                        "audiodlformat": "flac",
                    }, allow_redirects=False,
                ) as response:
                    if response.status != 200:
                        raise DiscoveryError
                    data = await response.json()
                if data["headers"]["status"] != "success":
                    raise DiscoveryError
                # A full page may hide another match, so fail closed.
                if len(data["results"]) >= 50:
                    return None
                return select_recording(spotify, data["results"])
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError,
                IndexError, AttributeError) as error:
            raise DiscoveryError from error


def select_recording(spotify: dict, candidates: list[dict]) -> Track | None:
    title = spotify["name"]
    artist = ", ".join(credit["name"] for credit in spotify["artists"])
    album = spotify["album"]["name"]
    if not all(normalized(value) and "\x00" not in value for value in (title, artist, album)):
        return None
    spotify_isrc = spotify.get("external_ids", {}).get("isrc", "").upper()
    duration = spotify.get("duration_ms")
    matches = []
    for row in candidates:
        try:
            if any(normalized(row[field]) != normalized(expected) for field, expected in (
                ("name", title), ("artist_name", artist), ("album_name", album),
            )):
                continue
            if duration is not None and abs(int(row["duration"]) * 1000 - duration) > 1000:
                continue
            candidate_isrc = row.get("isrc", "").upper()
            if spotify_isrc and candidate_isrc and spotify_isrc != candidate_isrc:
                continue
            matches.append(row)
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
    if len(matches) != 1:
        return None
    match = matches[0]
    source = match.get("audiodownload")
    license_url = match.get("license_ccurl")
    if (match.get("audiodownload_allowed") is not True or not jamendo_url(source)
            or not isinstance(license_url, str) or not LICENSE.fullmatch(license_url)):
        return None
    track_id = str(match.get("id", ""))
    if not re.fullmatch(r"[0-9]+", track_id):
        return None
    credit = (
        f"{match['name']} — {match['artist_name']} | https://www.jamendo.com/track/{track_id}"
        f" | {license_url} | Prepared as MP3 for Telegram"
    )
    return Track(source, title, artist, album, attribution=credit)
