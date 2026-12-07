import asyncio
import importlib.util
import json
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessage, SendAudio, SendMessage
from aiogram.types import FSInputFile, Update

from spotify_downloader.audio import (
    AudioError, Track, encoding, get_asset, prepare_mp3, run_media, track_id,
)
from spotify_downloader.bot import Cache, Downloader
from spotify_downloader.discovery import DiscoveryError


KEY = "A" * 22
LINK = f"https://open.spotify.com/track/{KEY}"
TRACK = Track("master.flac", "Original Song", "Artist", "Studio Album")


class URLTests(unittest.TestCase):
    def test_normalizes_locale_and_tracking(self):
        self.assertEqual(track_id(f"  https://open.spotify.com/intl-fa/track/{KEY}/?si=x#y  "), KEY)

    def test_rejects_non_track_and_lookalike_links(self):
        for value in ("hello", "https://[", LINK + "/extra", LINK + " other",
                      LINK.replace("/track/", "/album/"), LINK.replace("/track/", "/playlist/"),
                      LINK.replace(".com", ".com.example.org"), LINK.replace(".com", ".com:80"),
                      LINK.replace("open.", "example@open."), LINK.replace("open.", "op\nen.")):
            with self.subTest(value=value):
                self.assertIsNone(track_id(value))

    def test_quality_settings(self):
        self.assertEqual(encoding({"codec_name": "mp3"}), ["-c:a", "copy"])
        self.assertEqual(encoding({"codec_name": "aac", "bit_rate": "126000"})[-1], "112k")
        self.assertEqual(encoding({"codec_name": "flac"})[-2:], ["-q:a", "0"])
        with self.assertRaises(AudioError):
            encoding({"codec_name": "aac"})


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg needed")
class MediaTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_conversion_with_album_art_and_metadata(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            await run_media("ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=1", str(root / "master.flac"))
            await run_media("ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=blue:s=64x64", "-frames:v", "1", "-threads", "1",
                            str(root / "cover.png"))
            track = Track(TRACK.source, TRACK.title, TRACK.artist, TRACK.album, "cover.png")
            path = await prepare_mp3(track, root, root, MagicMock())
            output = json.loads(await run_media(
                "ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path),
            ))
            self.assertEqual(output["streams"][0]["codec_name"], "mp3")
            self.assertEqual(output["streams"][1]["disposition"]["attached_pic"], 1)
            for tag in ("title", "artist", "album"):
                self.assertEqual(output["format"]["tags"][tag], getattr(track, tag))

    async def test_refuses_oversized_output(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            await run_media("ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "sine=duration=1", str(root / "master.flac"))
            with patch("spotify_downloader.audio.TELEGRAM_LIMIT", 1):
                with self.assertRaisesRegex(AudioError, "too large"):
                    await prepare_mp3(TRACK, root, root, MagicMock())


class SourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_https_stream_size_and_redirects(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            url = "https://downloads.example.org/audio.flac"
            http = MagicMock()
            response = http.get.return_value.__aenter__.return_value
            response.status = 200
            response.content_length = None
            response.content = MagicMock()
            response.content.iter_chunked.return_value.__aiter__.return_value = [b"a", b"bc"]
            path = await get_asset(url, root, root / "asset", http, 3)
            self.assertEqual(path.read_bytes(), b"abc")
            http.get.assert_called_once_with(url, allow_redirects=False)
            with self.assertRaisesRegex(AudioError, "too large"):
                await get_asset(url, root, root / "asset", http, 2)
            response.status = 302
            with self.assertRaisesRegex(AudioError, "unavailable"):
                await get_asset(url, root, root / "asset", http, 3)


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cache = Cache(self.root / "cache.sqlite3", bot_id=100)
        await self.cache.open()
        self.service = Downloader({7}, {KEY: TRACK}, self.root, self.cache, MagicMock())

    def message(self, text=LINK, user=7, chat="private"):
        return SimpleNamespace(
            chat=SimpleNamespace(type=chat), from_user=SimpleNamespace(id=user), text=text,
            answer=AsyncMock(), answer_audio=AsyncMock(
                return_value=SimpleNamespace(audio=SimpleNamespace(file_id="telegram-id"))
            ),
        )

    async def test_ignores_non_private_and_unauthorized_messages(self):
        for message in (self.message(user=8), self.message(chat="group")):
            await self.service.handle(message)
            message.answer.assert_not_awaited()
            message.answer_audio.assert_not_awaited()

    async def test_unavailable_and_invalid_track(self):
        unavailable = self.message(text=LINK.replace(KEY, "B" * 22))
        await self.service.handle(unavailable)
        self.assertEqual(unavailable.answer.await_args.args, ("Track unavailable from authorized sources.",))
        unavailable.answer.return_value.delete.assert_awaited_once()
        invalid = self.message(text="hello")
        await self.service.handle(invalid)
        invalid.answer.assert_awaited_once_with("Send a Spotify track link.")

    async def test_dispatcher_sends_audio_and_deletes_status(self):
        dispatcher = Dispatcher()
        dispatcher.message.register(self.service.handle)
        update = Update.model_validate({
            "update_id": 1,
            "message": {
                "message_id": 1, "date": 0, "chat": {"id": 7, "type": "private"},
                "from": {"id": 7, "first_name": "Test", "is_bot": False}, "text": LINK,
            },
        })

        async def telegram(bot, method, **kwargs):
            if isinstance(method, SendMessage):
                self.assertEqual(method.text, "⏳ Downloading...")
                return update.message.model_copy(update={"message_id": 2}).as_(bot)
            if isinstance(method, SendAudio):
                self.assertIsInstance(method.audio, FSInputFile)
                self.assertEqual(method.title, TRACK.title)
                return SimpleNamespace(audio=SimpleNamespace(file_id="uploaded"))
            if isinstance(method, DeleteMessage):
                self.assertEqual(method.message_id, 2)
                return True
            self.fail(f"Unexpected Telegram call: {type(method).__name__}")

        bot = Bot(f"{100}:test")
        async with bot.session:
            with (
                patch.object(AiohttpSession, "make_request", side_effect=telegram) as api,
                patch("spotify_downloader.bot.prepare_mp3", return_value=self.root / "x.mp3"),
            ):
                await dispatcher.feed_update(bot, update)
        self.assertEqual([type(call.args[1]) for call in api.await_args_list],
                         [SendMessage, SendAudio, DeleteMessage])
        self.assertEqual(await self.cache.get(KEY), "uploaded")

    async def test_parallel_duplicates_use_one_download_and_clean_up(self):
        first, second = self.message(), self.message()
        paths = []

        async def convert(track, root, scratch, http):
            paths.append(scratch)
            await asyncio.sleep(0.01)
            return scratch / "audio.mp3"

        with patch("spotify_downloader.bot.prepare_mp3", side_effect=convert) as prepare:
            await asyncio.gather(self.service.handle(first), self.service.handle(second))
            prepare.assert_awaited_once()
        for message in (first, second):
            message.answer.assert_awaited_once_with("⏳ Downloading...")
            message.answer.return_value.delete.assert_awaited_once()
        payloads = [msg.answer_audio.await_args.args[0] for msg in (first, second)]
        self.assertEqual(sum(payload == "telegram-id" for payload in payloads), 1)
        self.assertFalse(paths[0].exists())

    async def test_expired_cache_is_replaced(self):
        await self.cache.put(KEY, "expired")
        message = self.message()
        message.answer_audio.side_effect = [
            TelegramBadRequest(SendAudio(chat_id=7, audio="expired"), "wrong file identifier"),
            message.answer_audio.return_value,
        ]
        with patch("spotify_downloader.bot.prepare_mp3", return_value=self.root / "x.mp3") as prepare:
            await self.service.handle(message)
            prepare.assert_awaited_once()
        self.assertEqual(await self.cache.get(KEY), "telegram-id")

    async def test_source_error_cleans_up_and_does_not_cache(self):
        message = self.message()
        paths = []

        async def fail(track, root, scratch, http):
            paths.append(scratch)
            (scratch / "partial").touch()
            raise aiohttp.ClientConnectionError("private source URL")
        with patch("spotify_downloader.bot.prepare_mp3", side_effect=fail):
            with self.assertLogs("spotify_downloader.bot", level="WARNING") as logs:
                await self.service.handle(message)
        self.assertNotIn("private source URL", str(logs.output))
        self.assertFalse(paths[0].exists())
        self.assertIsNone(await self.cache.get(KEY))
        message.answer.return_value.delete.assert_awaited_once()

    async def test_two_download_limit(self):
        keys = [letter * 22 for letter in "ABC"]
        self.service.catalog = dict.fromkeys(keys, TRACK)
        running = 0
        peak = 0

        async def convert(track, root, scratch, http):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.02)
            running -= 1
            return scratch / "track.mp3"

        with patch("spotify_downloader.bot.prepare_mp3", side_effect=convert):
            await asyncio.gather(*(self.service.handle(self.message(
                text=f"https://open.spotify.com/track/{key}")) for key in keys))
        self.assertEqual(peak, 2)

    async def test_automatic_delivery_without_catalog_then_cached_delivery(self):
        self.service.catalog.clear()
        self.service.discovery = AsyncMock()
        self.service.discovery.find.return_value = TRACK
        with patch("spotify_downloader.bot.prepare_mp3", return_value=self.root / "x") as prepare:
            await self.service.handle(self.message())
            prepare.assert_awaited_once()
            self.assertEqual(prepare.await_args.args[0], TRACK)
        cached = self.message()
        await self.service.handle(cached)
        cached.answer_audio.assert_awaited_once_with("telegram-id")
        self.service.discovery.find.assert_awaited_once_with(KEY)

    async def test_catalog_fallback_on_provider_failure(self):
        self.service.discovery = AsyncMock()
        self.service.discovery.find.side_effect = DiscoveryError()
        with patch("spotify_downloader.bot.prepare_mp3", return_value=self.root / "x") as prepare:
            await self.service.handle(self.message())
            self.assertEqual(prepare.await_args.args[0], TRACK)

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe") and importlib.util.find_spec("spotdl"),
        "Optional spotDL and FFmpeg are required",
    )
    async def test_spotdl_tags_automatic_result_before_upload_then_caches_and_cleans(self):
        await run_media("ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "sine=duration=1", str(self.root / "master.flac"))
        await run_media("ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "color=blue:s=64x64", "-frames:v", "1", "-threads", "1",
                        str(self.root / "cover.png"))
        track = Track(TRACK.source, TRACK.title, TRACK.artist, TRACK.album,
                      "cover.png", "Example Artist, CC BY 4.0")
        self.service.catalog.clear()
        self.service.discovery = AsyncMock()
        self.service.discovery.find.return_value = track
        self.service.spotdl_tags = True
        message = self.message()
        paths = []

        async def upload(file, **kwargs):
            path = Path(file.path)
            paths.append(path)
            from mutagen.id3 import ID3
            tags = ID3(path)
            self.assertEqual(str(tags["WOAS"]), LINK)
            self.assertEqual(str(tags["TIT2"]), track.title)
            self.assertEqual(str(tags["TPE1"]), track.artist)
            self.assertEqual(str(tags["TALB"]), track.album)
            self.assertTrue(tags.getall("APIC"))
            self.assertIn(track.attribution, str(tags["TXXX:comment"]))
            return SimpleNamespace(audio=SimpleNamespace(file_id="tagged-file-id"))

        message.answer_audio.side_effect = upload
        await self.service.handle(message)
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].parent.parent.exists())
        cached = self.message()
        await self.service.handle(cached)
        cached.answer_audio.assert_awaited_once_with("tagged-file-id")
        self.service.discovery.find.assert_awaited_once_with(KEY)
