import asyncio
import json
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from spotify_downloader.apify import ACTOR, API, Apify
from spotify_downloader.audio import AudioError, run_media
from spotify_downloader.bot import Cache, Downloader


KEY = "A" * 22
SECOND = "B" * 22
HOST = "media.example.org"
ITEM = {
    "trackId": KEY, "trackName": "Title", "artistNames": ["Artist"], "albumName": "Album",
    "coverImageUrl": "https://i.scdn.co/image/test",
    "media": {"downloadUrl": f"https://{HOST}/audio.mp3"},
}
PRICING = {"data": {"pricingInfos": [{"startedAt": "2020-01-01T00:00:00Z",
                                     "pricingModel": "PAY_PER_EVENT"}]}}
SUCCESS = {"data": {"id": "run123", "status": "SUCCEEDED", "defaultDatasetId": "data123"}}


def reply(data, status=200):
    response = MagicMock(status=status)
    response.__aenter__.return_value = response
    response.json = AsyncMock(return_value=data)
    return response


def provider(http):
    return Apify(http, "fake-token", f"{KEY},{SECOND}", HOST, "0.02", "2")


class ApifyTests(unittest.IsolatedAsyncioTestCase):
    async def test_starts_one_bounded_run_and_polls_dataset(self):
        http = MagicMock()
        http.request.side_effect = [
            reply(PRICING), reply({"data": {"id": "run123", "status": "RUNNING"}}, 201),
            reply(SUCCESS), reply([ITEM]),
        ]
        budget = AsyncMock(return_value=True)
        with patch("spotify_downloader.apify.asyncio.sleep", new_callable=AsyncMock):
            track = await provider(http).find(KEY, budget)
        self.assertEqual((track.title, track.artist, track.album), ("Title", "Artist", "Album"))
        budget.assert_awaited_once_with(KEY, 2)
        calls = http.request.call_args_list
        self.assertEqual([call.args[0] for call in calls], ["GET", "POST", "GET", "GET"])
        self.assertEqual(calls[1].args[1], API + ACTOR + "/runs")
        self.assertEqual(calls[1].kwargs["params"],
                         {"timeout": 90, "maxItems": 1, "maxTotalChargeUsd": 0.02})
        self.assertEqual(calls[1].kwargs["json"],
                         {
                             "includeAudioPreview": False, "includeSavedMp3File": False,
                             "maxTracks": 1, "trackUrls": [f"https://open.spotify.com/track/{KEY}"],
                             "maxTracksPerSearch": 5, "explicitContent": "all",
                         })
        self.assertEqual(calls[3].kwargs["params"], {"limit": 2})
        for call in calls:
            self.assertEqual(call.kwargs["headers"], {"Authorization": "Bearer fake-token"})
            self.assertFalse(call.kwargs["allow_redirects"])

    async def test_track_permissions_and_spending_reject_before_start(self):
        http = MagicMock()
        budget = AsyncMock(return_value=True)
        with self.assertRaisesRegex(AudioError, "not approved"):
            await provider(http).find("Z" * 22, budget)
        http.request.assert_not_called()
        for pricing in (
            {"pricingModel": "FLAT_PRICE_PER_MONTH"},
            {"pricingModel": "PRICE_PER_DATASET_ITEM", "pricePerUnitUsd": 0.1},
            {"pricingModel": "PAY_PER_EVENT", "isPPEPlatformUsagePaidByUser": True},
        ):
            http.request.return_value = reply({"data": {"pricingInfos": [
                {"startedAt": "2020-01-01T00:00:00Z", **pricing},
            ]}})
            with self.assertRaisesRegex(AudioError, "pricing"):
                await provider(http).find(KEY, budget)
        budget.assert_not_awaited()
        self.assertTrue(all(call.args[0] == "GET" for call in http.request.call_args_list))

    async def test_does_not_repeat_an_ambiguous_paid_start(self):
        http = MagicMock()
        http.request.side_effect = [reply(PRICING), aiohttp.ClientConnectionError("private URL")]
        budget = AsyncMock(return_value=True)
        with self.assertRaisesRegex(AudioError, "did not respond") as error:
            await provider(http).find(KEY, budget)
        self.assertNotIn("private URL", str(error.exception))
        self.assertEqual([call.args[0] for call in http.request.call_args_list], ["GET", "POST"])

    async def test_rejects_multiple_results_or_mismatched_download_urls(self):
        http = MagicMock()
        http.request.side_effect = [reply(PRICING), reply(SUCCESS, 201), reply([ITEM, ITEM])]
        with self.assertRaisesRegex(AudioError, "exactly one"):
            await provider(http).find(KEY, AsyncMock(return_value=True))
        actor = provider(http)
        with self.assertRaisesRegex(AudioError, "different recording"):
            actor.track(ITEM | {"trackId": SECOND}, KEY)
        with self.assertRaisesRegex(AudioError, "outside"):
            actor.track(ITEM | {"media": {"downloadUrl": "https://media.example.org.evil.example/audio"}}, KEY)

    async def test_sqlite_budget_reserves_once_and_survives_reopen(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "cache.sqlite3"
            first, second = Cache(path, 100), Cache(path, 100)
            await first.open()
            results = await asyncio.gather(first.reserve_apify(KEY, 2), second.reserve_apify(KEY, 2))
            self.assertEqual(results.count(True), 1)
            self.assertTrue(await second.reserve_apify(SECOND, 2))
            self.assertFalse(await Cache(path, 100).reserve_apify("C" * 22, 2))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg needed")
    async def test_cache_precedes_api_and_media_uses_no_token(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            cache = Cache(root / "cache.sqlite3", 100)
            await cache.open()
            fixture, cover = root / "fixture.mp3", root / "cover.png"
            await run_media("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1",
                            str(fixture))
            await run_media("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=navy:s=64x64",
                            "-frames:v", "1", "-threads", "1", str(cover))

            def asset(path):
                response = reply(None)
                media = response.__aenter__.return_value
                media.content_length = path.stat().st_size
                media.content = MagicMock()
                media.content.iter_chunked.return_value.__aiter__.return_value = [path.read_bytes()]
                return response

            http = MagicMock()
            http.request.side_effect = [reply(PRICING), reply(SUCCESS, 201), reply([ITEM])]
            http.get.side_effect = [asset(fixture), asset(cover)]
            service = Downloader({7}, {}, root, cache, http, apify=provider(http))
            paths = []

            async def upload(file, *, title, performer):
                path = Path(file.path)
                paths.append(path)
                self.assertEqual((title, performer), ("Title", "Artist"))
                probe = json.loads(await run_media(
                    "ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path),
                ))
                self.assertEqual(probe["streams"][0]["codec_name"], "mp3")
                self.assertEqual(probe["streams"][1]["disposition"]["attached_pic"], 1)
                self.assertEqual(probe["format"]["tags"]["album"], "Album")
                return SimpleNamespace(audio=SimpleNamespace(file_id="uploaded"))

            first = SimpleNamespace(answer_audio=AsyncMock(side_effect=upload))
            await service.deliver(first, KEY)
            self.assertTrue(paths and not paths[0].parent.exists())
            cached = SimpleNamespace(answer_audio=AsyncMock())
            await service.deliver(cached, KEY)
            cached.answer_audio.assert_awaited_once_with("uploaded")
            self.assertEqual(http.request.call_count, 3)
            for request, url in zip(http.get.call_args_list, (ITEM["media"]["downloadUrl"],
                                                            ITEM["coverImageUrl"]), strict=True):
                self.assertEqual(request.args, (url,))
                self.assertEqual(request.kwargs, {"allow_redirects": False})

    async def test_expired_asset_does_not_trigger_another_paid_run(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            cache = Cache(root / "cache.sqlite3", 100)
            await cache.open()
            http = MagicMock()
            http.request.side_effect = [
                reply(PRICING), reply(SUCCESS, 201), reply([ITEM]), reply(PRICING),
            ]
            service = Downloader({7}, {}, root, cache, http, apify=provider(http))
            with patch("spotify_downloader.bot.get_asset", side_effect=AudioError("expired")):
                with self.assertRaisesRegex(AudioError, "expired"):
                    await service.prepare(KEY, root)
                with self.assertRaisesRegex(AudioError, "cooldown"):
                    await service.prepare(KEY, root)
            self.assertEqual(sum(call.args[0] == "POST" for call in http.request.call_args_list), 1)
