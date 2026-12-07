import importlib.util
import json
import os
import shutil
import sqlite3
import ssl
import sys
import unittest
from contextlib import closing
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from spotify_downloader.audio import AudioError, Track, prepare_mp3, run_media
from spotify_downloader.bot import Cache, Downloader
from spotify_downloader.youtube import (
    FIELDS, WORKER, YoutubeDiscovery, select_download,
)


from spotify_downloader.yt_dlp_worker import open_database_in_memory


KEY = "A" * 22
CHANNEL = "UC" + "B" * 22
HOST = "audio.example.org"
SOURCE = f"https://{HOST}/release.flac"
ART = f"https://{HOST}/art.png"
LICENSE = "https://creativecommons.org/licenses/by/4.0/"
SPOTIFY = {"name": "Song", "artists": [{"name": "Artist"}],
           "album": {"name": "Album"}, "duration_ms": 1000}
VIDEO = {
    "id": "abcdefghijk", "title": "Song", "duration": 1, "channel_id": CHANNEL,
    "availability": "public", "live_status": "not_live",
    "description": f"Artist: Artist\nAlbum: Album\nDownload: {SOURCE}\nArtwork: {ART}\nLicense: {LICENSE}",
}


class YoutubeTests(unittest.IsolatedAsyncioTestCase):
    def test_requires_matching_recording_trusted_publisher_and_permission(self):
        track = select_download(SPOTIFY, [VIDEO], {CHANNEL}, HOST)
        self.assertEqual((track.source, track.artwork), (SOURCE, ART))
        self.assertIn(LICENSE, track.attribution)
        for changes in (
            {"availability": "needs_auth"}, {"channel_id": "UC" + "C" * 22},
            {"live_status": "was_live"}, {"duration": 10}, {"track": "Song (Remix)"},
            {"description": VIDEO["description"].replace("Album: Album", "Album: Different")},
            {"description": VIDEO["description"].replace(f"License: {LICENSE}", "")},
            {"description": VIDEO["description"].replace(SOURCE, "https://youtube.com/watch?v=abcdefghijk")},
            {"description": VIDEO["description"] + f"\nDownload: {SOURCE}"},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(select_download(SPOTIFY, [VIDEO | changes], {CHANNEL}, HOST))
        self.assertIsNone(select_download(SPOTIFY, [VIDEO, VIDEO | {"id": "bcdefghijkl"}],
                                          {CHANNEL}, HOST))

    async def test_firefox_used_for_metadata_only_and_errors_are_sanitized(self):
        with TemporaryDirectory() as directory:
            profile = Path(directory)
            (profile / "cookies.sqlite").touch()
            spotify = AsyncMock()
            spotify.spotify_track.return_value = SPOTIFY
            provider = YoutubeDiscovery(spotify, profile, CHANNEL, f"https://{HOST}")
            with patch("spotify_downloader.youtube.run_media",
                       return_value=json.dumps(VIDEO).encode()) as command:
                track = await provider.find(KEY)
            self.assertEqual(track.source, SOURCE)
            args = command.await_args.args
            self.assertIn(f"firefox:{profile}", args)
            self.assertIn("--skip-download", args)
            self.assertIn("--no-cookies", args)
            self.assertNotIn("--cookies", args)
            self.assertNotIn("--extract-audio", args)
            with patch("spotify_downloader.youtube.run_media", side_effect=AudioError("sensitive")):
                with self.assertRaisesRegex(AudioError, r"^YouTube lookup failed\.") as failure:
                    await provider.find(KEY)
                self.assertNotIn("sensitive", str(failure.exception))

    def test_cookie_database_snapshot_stays_in_memory(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            profile_db = root / "cookies.sqlite"
            scratch = root / "scratch"
            scratch.mkdir()
            with closing(sqlite3.connect(profile_db)) as db, db:
                db.execute("CREATE TABLE moz_cookies (name TEXT)")
                db.execute("INSERT INTO moz_cookies VALUES ('example')")
            with closing(open_database_in_memory(str(profile_db), str(scratch)).connection) as db:
                self.assertEqual(db.execute("SELECT name FROM moz_cookies").fetchone(), ("example",))
                self.assertEqual(db.execute("PRAGMA database_list").fetchone()[2], "")
            self.assertEqual(list(scratch.iterdir()), [])

    @unittest.skipUnless(importlib.util.find_spec("yt_dlp"), "Optional yt-dlp is required")
    async def test_installed_yt_dlp_prints_only_selected_metadata(self):
        with TemporaryDirectory() as directory:
            fixture = Path(directory) / "info.json"
            fixture.write_text(json.dumps(VIDEO | {
                "url": "https://example.org/unused.mp4", "ext": "mp4",
                "http_headers": {"Cookie": "example-private-header"},
            }))
            result = await run_media(
                sys.executable, str(WORKER), "--ignore-config",
                "--skip-download", "--load-info-json", str(fixture), "--print", FIELDS,
            )
            self.assertEqual(json.loads(result)["description"], VIDEO["description"])
            self.assertNotIn(b"example-private-header", result)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg needed")
    async def test_publisher_download_is_converted_uploaded_cached_and_cleaned(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            await run_media("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1",
                            str(root / "track.flac"))
            await run_media("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=64x64",
                            "-frames:v", "1", "-threads", "1", str(root / "art.png"))

            def response(path):
                context = MagicMock()
                reply = context.__aenter__.return_value
                reply.status = 200
                reply.content_length = path.stat().st_size
                reply.content = MagicMock()
                reply.content.iter_chunked.return_value.__aiter__.return_value = [path.read_bytes()]
                return context

            http = MagicMock()
            http.get.return_value = response(root / "art.png")
            cache = Cache(root / "cache.sqlite3", bot_id=100)
            await cache.open()
            spotify = AsyncMock()
            spotify.spotify_track.return_value = SPOTIFY
            spotify.http = http
            (root / "cookies.sqlite").touch()
            youtube = YoutubeDiscovery(spotify, root, CHANNEL, f"https://{HOST}")
            bot = Downloader({7}, {}, root, cache, http, youtube=youtube)
            paths = []

            async def upload(file, *, title, performer):
                path = Path(file.path)
                paths.append(path)
                self.assertEqual((title, performer), ("Song", "Artist"))
                probe = json.loads(await run_media("ffprobe", "-v", "error", "-show_format",
                                                   "-show_streams", "-of", "json", str(path)))
                self.assertEqual(probe["streams"][0]["codec_name"], "mp3")
                self.assertEqual(probe["streams"][1]["disposition"]["attached_pic"], 1)
                self.assertEqual(probe["format"]["tags"]["album"], "Album")
                return SimpleNamespace(audio=SimpleNamespace(file_id="uploaded"))

            async def worker(*args):
                if args[2] == "publisher-download":
                    self.assertEqual(args[3], SOURCE)
                    Path(args[4]).write_bytes((root / "track.flac").read_bytes())
                    return b""
                return json.dumps(VIDEO).encode()

            message = SimpleNamespace(answer_audio=AsyncMock(side_effect=upload))
            with patch("spotify_downloader.youtube.run_media", side_effect=worker) as command:
                await bot.deliver(message, KEY)
            self.assertEqual(command.await_count, 2)
            http.get.assert_called_once_with(ART, allow_redirects=False)
            self.assertFalse(paths[0].parent.parent.exists())
            cached = SimpleNamespace(answer_audio=AsyncMock())
            await bot.deliver(cached, KEY)
            cached.answer_audio.assert_awaited_once_with("uploaded")
            spotify.spotify_track.assert_awaited_once_with(KEY)

    async def test_jamendo_fallback_runs_on_primary_auth_failure(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            youtube = AsyncMock()
            youtube.find.side_effect = AudioError("YouTube lookup failed.")
            jamendo = AsyncMock()
            jamendo.find.return_value = Track("master.flac", "Song", "Artist", "Album")
            service = Downloader({7}, {}, root, Cache(root / "cache.sqlite3", 100), MagicMock(),
                                 jamendo, youtube=youtube)
            with patch("spotify_downloader.bot.prepare_mp3", return_value=root / "track.mp3"):
                self.assertEqual((await service.prepare(KEY, root))[1], jamendo.find.return_value)
            jamendo.find.assert_awaited_once_with(KEY)

    @unittest.skipUnless(
        importlib.util.find_spec("yt_dlp") and all(
            shutil.which(cmd) for cmd in ("openssl", "ffmpeg", "ffprobe")
        ), "Optional yt-dlp, OpenSSL and FFmpeg are required",
    )
    async def test_real_https_transfer_and_mp3_decode(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            await run_media("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1",
                            str(root / "track.flac"))
            cert, key = root / "test-ca.pem", root / "test-key.pem"
            await run_media(
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                "-keyout", str(key), "-out", str(cert),
            )

            class QuietPublisher(SimpleHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

            handler = partial(QuietPublisher, directory=root)
            with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(cert, key)
                server.socket = context.wrap_socket(server.socket, server_side=True)
                thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
                thread.start()
                try:
                    source = f"https://127.0.0.1:{server.server_port}/track.flac"
                    path = root / "downloaded"
                    with patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}):
                        await run_media(sys.executable, str(WORKER), "publisher-download",
                                        source, str(path), "1000000")
                    self.assertEqual(path.read_bytes(), (root / "track.flac").read_bytes())
                    track = Track(source, "Generated Tone", "Local Test", "Test Recording")
                    output = await prepare_mp3(track, root, root, MagicMock(), downloaded=path)
                    probe = await run_media("ffprobe", "-v", "error", "-select_streams", "a:0",
                                            "-show_entries", "stream=codec_name", "-of", "csv=p=0",
                                            str(output))
                    self.assertEqual(probe.strip(), b"mp3")
                    await run_media("ffmpeg", "-v", "error", "-i", str(output), "-f", "null", "-")
                finally:
                    server.shutdown()
                    thread.join()
