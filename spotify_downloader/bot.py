import asyncio
import logging
import os
import shutil
import sqlite3
import sys
import time
from contextlib import closing, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from weakref import WeakValueDictionary

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import FSInputFile, Message
from aiogram.utils.token import TokenValidationError
from dotenv import load_dotenv

from .apify import Apify
from .audio import AudioError, Track, TELEGRAM_LIMIT, get_asset, load_catalog, prepare_mp3, run_media, track_id
from .discovery import Discovery, DiscoveryError
from .youtube import YoutubeDiscovery


log = logging.getLogger(__name__)


class Cache:
    def __init__(self, path: Path, bot_id: int):
        self.path = path
        self.bot_id = bot_id

    def query(self, sql: str, *parameters: object) -> tuple | None:
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            return db.execute(sql, parameters).fetchone()

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(self.query, """
            CREATE TABLE IF NOT EXISTS audio_cache (
                bot_id INTEGER NOT NULL,
                track_id TEXT NOT NULL,
                file_id TEXT NOT NULL,
                PRIMARY KEY (bot_id, track_id)
            )
        """)

    async def reserve_apify(self, key: str, daily_limit: int) -> bool:
        def reserve():
            now = int(time.time())
            with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS apify_runs (
                        bot_id INTEGER NOT NULL, track_id TEXT NOT NULL, started INTEGER NOT NULL
                    )
                """)
                db.execute("DELETE FROM apify_runs WHERE started <= ?", (now - 86400,))
                count, recent = db.execute("""
                    SELECT COUNT(*), MAX(CASE WHEN track_id = ? THEN started END)
                    FROM apify_runs WHERE bot_id = ?
                """, (key, self.bot_id)).fetchone()
                if count >= daily_limit or recent is not None and recent > now - 600:
                    return False
                db.execute("INSERT INTO apify_runs VALUES (?, ?, ?)", (self.bot_id, key, now))
                return True

        return await asyncio.to_thread(reserve)

    async def get(self, key: str) -> str | None:
        row = await asyncio.to_thread(self.query,
            "SELECT file_id FROM audio_cache WHERE bot_id = ? AND track_id = ?",
            self.bot_id, key)
        return row[0] if row else None

    async def put(self, key: str, file_id: str) -> None:
        await asyncio.to_thread(self.query,
            "INSERT OR REPLACE INTO audio_cache VALUES (?, ?, ?)", self.bot_id, key, file_id)

    async def remove(self, key: str) -> None:
        await asyncio.to_thread(self.query,
            "DELETE FROM audio_cache WHERE bot_id = ? AND track_id = ?", self.bot_id, key)


class Downloader:
    def __init__(
        self, allowed: set[int], catalog: dict[str, Track], root: Path, cache: Cache,
        http: aiohttp.ClientSession, discovery: Discovery | None = None,
        *, spotdl_tags: bool = False, youtube: YoutubeDiscovery | None = None,
        spotdl_python: str = sys.executable, apify: Apify | None = None,
    ):
        self.allowed = allowed
        self.catalog = catalog
        self.root = root
        self.cache = cache
        self.http = http
        self.discovery = discovery
        self.spotdl_tags = spotdl_tags
        self.spotdl_python = spotdl_python
        self.youtube = youtube
        self.apify = apify
        self.slots = asyncio.Semaphore(2)
        self.locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def handle(self, message: Message) -> None:
        if message.chat.type != "private":
            return
        if message.from_user is None or message.from_user.id not in self.allowed:
            return
        key = track_id(message.text or "")
        if key is None:
            await self.notify(message, "Send a Spotify track link.")
            return
        status = None
        try:
            status = await message.answer("⏳ Downloading...")
            lock = self.locks.setdefault(key, asyncio.Lock())
            async with lock:
                await self.deliver(message, key)
        except AudioError as error:
            await self.notify(message, str(error))
        except (aiohttp.ClientError, TimeoutError, OSError, sqlite3.Error, TelegramAPIError):
            log.warning("Track delivery failed.")
            await self.notify(message, "Audio delivery failed. Try again.")
        finally:
            if status is not None:
                with suppress(TelegramAPIError):
                    await status.delete()

    async def deliver(self, message: Message, key: str) -> None:
        file_id = await self.cache.get(key)
        if file_id:
            try:
                await message.answer_audio(file_id)
                return
            except TelegramBadRequest as error:
                reason = error.message.casefold()
                if not any(marker in reason for marker in (
                    "wrong file identifier", "wrong remote file identifier",
                    "file reference expired", "file_reference_expired",
                    "invalid file id", "file not found",
                )):
                    raise
                await self.cache.remove(key)
        async with self.slots:
            with TemporaryDirectory(prefix="spotify-downloader-") as directory:
                path, track = await self.prepare(key, Path(directory))
                if self.spotdl_tags:
                    await run_media(
                        self.spotdl_python, "-m", "spotify_downloader.spotdl_tags",
                        str(path), key, track.title, track.artist, track.album,
                    )
                    if path.stat().st_size > TELEGRAM_LIMIT:
                        raise AudioError("Audio is too large for Telegram.")
                sent = await message.answer_audio(
                    FSInputFile(path, filename="track.mp3"),
                    title=track.title[:64], performer=track.artist[:64],
                )
        if sent.audio is not None:
            try:
                await self.cache.put(key, sent.audio.file_id)
            except sqlite3.Error:
                log.warning("Could not save Telegram audio to cache.")

    async def prepare(self, key: str, scratch: Path) -> tuple[Path, Track]:
        fallback = self.catalog.get(key)
        if self.apify is not None and fallback is None:
            track = await self.apify.find(key, self.cache.reserve_apify)
            try:
                source = await get_asset(track.source, self.root, scratch / "source",
                                         self.http, TELEGRAM_LIMIT)
            except (AudioError, aiohttp.ClientError, TimeoutError):
                raise AudioError("Apify download unavailable or expired. No automatic retry was started.") from None
            return await prepare_mp3(track, self.root, scratch, self.http, downloaded=source), track
        failure = None
        for directory, provider in (("youtube", self.youtube), ("jamendo", self.discovery)):
            if provider is None:
                continue
            try:
                track = await provider.find(key)
                if track is not None:
                    remote = scratch / directory
                    remote.mkdir()
                    if provider is self.youtube:
                        return await self.youtube.retrieve(track, remote), track
                    return await prepare_mp3(track, self.root, remote, self.http), track
            except (DiscoveryError, AudioError, aiohttp.ClientError, TimeoutError) as error:
                failure = error
        if fallback is None:
            if isinstance(failure, AudioError):
                raise failure
            if failure is not None:
                log.warning("Authorized provider lookup or download failed.")
                raise AudioError("Source unavailable. Try again.") from None
            raise AudioError("Track unavailable from authorized sources.")
        return await prepare_mp3(fallback, self.root, scratch, self.http), fallback

    @staticmethod
    async def notify(message: Message, text: str) -> None:
        with suppress(TelegramAPIError):
            await message.answer(text)


async def main() -> None:
    load_dotenv()
    token = os.environ.get("BOT_TOKEN", "").strip()
    try:
        allowed = {int(part.strip()) for part in os.environ["ALLOWED_USER_IDS"].split(",")}
        if not allowed or min(allowed) <= 0:
            raise ValueError
        if not token:
            raise ValueError
        bot = Bot(token, session=AiohttpSession(timeout=90))
    except (KeyError, ValueError, TokenValidationError):
        log.error("Set BOT_TOKEN and a comma-separated list of positive ALLOWED_USER_IDS.")
        raise SystemExit(1)
    async with bot.session:
        catalog_path = Path(os.environ.get("CATALOG_PATH", "data/catalog.json")).resolve()
        try:
            catalog = load_catalog(catalog_path)
        except FileNotFoundError:
            catalog = {}
        except (OSError, ValueError, TypeError):
            log.error("Could not read the authorized catalog. Check CATALOG_PATH and its entries.")
            raise SystemExit(1)
        if not all(shutil.which(command) for command in ("ffmpeg", "ffprobe")):
            log.error("Install FFmpeg and ffprobe and add them to PATH.")
            raise SystemExit(1)
        cache = Cache(Path(os.environ.get("CACHE_PATH", "data/cache.sqlite3")), bot.id)
        await cache.open()
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=90, connect=10, sock_read=15), trust_env=True,
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as http:
            apify = None
            apify_token = os.environ.get("APIFY_API_TOKEN", "").strip()
            if apify_token:
                try:
                    apify = Apify(
                        http, apify_token, os.environ.get("APIFY_ALLOWED_TRACK_IDS", ""),
                        os.environ["APIFY_MEDIA_HOSTS"], os.environ.get("APIFY_MAX_USD_PER_RUN", "0.02"),
                        os.environ.get("APIFY_DAILY_RUN_LIMIT", "10"),
                    )
                except (KeyError, ValueError, TypeError):
                    log.error("Check optional Apify track IDs, media hosts, and budget.")
                    raise SystemExit(1) from None
            service = Downloader(allowed, catalog, catalog_path.parent, cache, http, apify=apify)
            dispatcher = Dispatcher()
            dispatcher.message.register(service.handle)
            await bot.me()
            log.info("Spotify Downloader is polling.")
            await dispatcher.start_polling(
                bot, allowed_updates=["message"], tasks_concurrency_limit=16,
                close_bot_session=False,
            )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # Library exceptions can contain HTTP details. Only log fixed application messages.
    logging.getLogger("aiogram").addHandler(logging.NullHandler())
    logging.getLogger("aiogram").propagate = False
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception:
        log.error("Bot startup or polling failed. Check Telegram access and configuration.")
        raise SystemExit(1) from None
