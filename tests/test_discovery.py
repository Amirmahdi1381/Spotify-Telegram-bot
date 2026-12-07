import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock

from spotify_downloader.audio import AudioError, get_asset
from spotify_downloader.discovery import (
    Discovery, JAMENDO_TRACKS, SPOTIFY_OEMBED, SPOTIFY_TRACKS, public_metadata, select_recording,
)


KEY = "A" * 22
SPOTIFY = {
    "id": KEY, "name": "Song", "artists": [{"name": "Artist"}],
    "album": {"name": "Album"}, "duration_ms": 180500,
    "external_ids": {"isrc": "USABC1234567"},
}
CANDIDATE = {
    "id": "123", "name": "Song", "artist_name": "Artist", "album_name": "Album",
    "duration": 180, "audiodownload_allowed": True,
    "audiodownload": "https://api.jamendo.com/v3.0/tracks/file?track_id=123",
    "license_ccurl": "http://creativecommons.org/licenses/by/3.0/",
}


def reply(status, data):
    response = MagicMock(status=status)
    response.__aenter__.return_value = response
    response.json = AsyncMock(return_value=data)
    return response


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_oembed_and_page_supply_metadata_without_spotify_auth(self):
        http = MagicMock()
        page = reply(200, None)
        page.content.iter_chunked.return_value.__aiter__.return_value = [f"""
            <head>
            <meta property="og:url" content="{SPOTIFY_TRACKS}/{KEY}">
            <meta property="og:title" content="Song">
            <meta property="og:description" content="Artist · Album · Song · 2025">
            <meta property="music:duration" content="180">
            </head>
        """.encode()]
        http.get.side_effect = [
            reply(200, {"title": "Song", "html": "<iframe></iframe>"}), page,
            reply(200, {"headers": {"status": "success"}, "results": [CANDIDATE]}),
        ]
        track = await Discovery(http, "test-jamendo").find(KEY)
        self.assertEqual((track.title, track.artist, track.album), ("Song", "Artist", "Album"))
        self.assertEqual(track.source, CANDIDATE["audiodownload"])
        self.assertIn(CANDIDATE["license_ccurl"], track.attribution)
        http.post.assert_not_called()
        embed, track_page, search = http.get.call_args_list
        self.assertEqual(embed.args, (SPOTIFY_OEMBED,))
        self.assertEqual(embed.kwargs, {"params": {"url": f"{SPOTIFY_TRACKS}/{KEY}"},
                                        "allow_redirects": False})
        self.assertEqual(track_page.args, (f"{SPOTIFY_TRACKS}/{KEY}",))
        self.assertEqual(track_page.kwargs, {"allow_redirects": False})
        self.assertEqual(search.args, (JAMENDO_TRACKS,))
        self.assertEqual(search.kwargs["params"]["audiodlformat"], "flac")

    async def test_private_or_missing_public_track_stops_lookup(self):
        for status in (401, 403, 404):
            with self.subTest(status=status):
                http = MagicMock()
                http.get.return_value = reply(status, None)
                self.assertIsNone(await Discovery(http, "test-jamendo").find(KEY))
                http.get.assert_called_once()

    def test_public_metadata_rejects_missing_album_or_inconsistent_identity(self):
        html = """
            <meta property="og:title" content="Song">
            <meta property="og:description" content="Artist · Song · 2025">
        """
        self.assertIsNone(public_metadata(KEY, {"title": "Song"}, html))
        full = html.replace("Artist · Song", "Artist · Album · Song")
        self.assertIsNone(public_metadata(KEY, {"title": "Different Song"}, full))
        wrong = f'<meta property="og:url" content="{SPOTIFY_TRACKS}/{"B" * 22}">' + full
        self.assertIsNone(public_metadata(KEY, {"title": "Song"}, wrong))

    def test_structured_metadata_without_duration_requires_unique_jamendo_match(self):
        html = """
            <script type="application/ld+json">
            {"@type": "MusicRecording", "name": "Song",
             "byArtist": {"name": "Artist"}, "inAlbum": {"name": "Album"}}
            </script>
        """
        metadata = public_metadata(KEY, {"title": "Song"}, html)
        self.assertNotIn("duration_ms", metadata)
        self.assertIsNotNone(select_recording(metadata, [CANDIDATE]))
        self.assertIsNone(select_recording(metadata, [CANDIDATE, CANDIDATE | {"id": "456"}]))

    async def test_redirect_must_stay_on_jamendo(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            http = MagicMock()
            redirect = reply(302, None)
            redirect.headers = {"Location": "https://storage.jamendo.com/123"}
            asset = reply(200, None)
            asset.content_length = 1
            asset.content.iter_chunked.return_value.__aiter__.return_value = [b"a"]
            http.get.side_effect = [redirect, asset]
            path = await get_asset(CANDIDATE["audiodownload"], root, root / "asset", http, 1,
                                   jamendo=True)
            self.assertEqual(path.read_bytes(), b"a")
            http.reset_mock()
            redirect.headers = {"Location": "https://jamendo.com.example.org/123"}
            http.get.side_effect = [redirect]
            with self.assertRaises(AudioError):
                await get_asset(CANDIDATE["audiodownload"], root, path, http, 1, jamendo=True)
            http.get.assert_called_once()

    def test_requires_exact_unambiguous_download_with_approved_license(self):
        self.assertIsNotNone(select_recording(SPOTIFY, [CANDIDATE]))
        invalid = (
            {"name": "Song (Live)"}, {"album_name": "Singles"}, {"artist_name": "Cover Band"},
            {"duration": 190}, {"isrc": "USABC1234568"}, {"audiodownload_allowed": False},
            {"audiodownload_allowed": "true"}, {"license_ccurl": ""},
            {"license_ccurl": "https://creativecommons.org/licenses/by-nd/4.0/"},
            {"audiodownload": "", "audio": "https://storage.jamendo.com/stream"},
            {"audiodownload": "https://example.org/download"},
        )
        for changes in invalid:
            with self.subTest(changes=changes):
                self.assertIsNone(select_recording(SPOTIFY, [CANDIDATE | changes]))
        self.assertIsNone(select_recording(SPOTIFY, [CANDIDATE, CANDIDATE | {"id": "124"}]))
