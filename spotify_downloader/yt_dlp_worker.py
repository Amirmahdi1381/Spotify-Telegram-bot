"""Isolated yt-dlp process for metadata lookup and authorized file download."""

import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def download(source: str, output: Path, limit: int) -> None:
    import yt_dlp
    from yt_dlp.networking import Response

    target = urlsplit(source)
    if target.scheme != "https" or not target.hostname or target.username is not None:
        raise ValueError("Expected an authorized HTTPS download link")
    opener = build_opener(NoRedirect())

    class DirectDownload(yt_dlp.YoutubeDL):
        def urlopen(self, request):
            if request.url != source or request.method != "GET":
                raise ValueError("Unexpected publisher download request")
            # This worker has no browser session or cookie jar for the publisher.
            reply = opener.open(Request(source, headers={"Accept-Encoding": "identity"}), timeout=12)
            if reply.status != 200:
                reply.close()
                raise ValueError("Publisher did not send a complete file")
            return Response(reply, source, reply.headers, reply.status)

    def limit_bytes(progress):
        if progress.get("downloaded_bytes", 0) > limit:
            raise ValueError("Publisher file exceeds the download limit")

    with DirectDownload({
        "quiet": True, "noprogress": True, "cachedir": False, "retries": 0,
        "continuedl": False, "min_filesize": 1, "max_filesize": limit,
        "progress_hooks": [limit_bytes],
    }, auto_init=False) as downloader:
        success, _ = downloader.dl(str(output), {"url": source, "protocol": "https"})
        if not success or not output.is_file() or not 0 < output.stat().st_size <= limit:
            raise ValueError("Publisher download did not produce a valid file")


def open_database_in_memory(database_path: str, _tmpdir: str) -> sqlite3.Cursor:
    """Let yt-dlp read a consistent Firefox snapshot without copying cookies to disk."""
    source = sqlite3.connect(Path(database_path).resolve().as_uri() + "?mode=ro", uri=True)
    snapshot = sqlite3.connect(":memory:")
    try:
        source.backup(snapshot)
    except BaseException:
        snapshot.close()
        raise
    finally:
        source.close()
    return snapshot.cursor()


if __name__ == "__main__":
    if sys.argv[1:2] == ["publisher-download"]:
        _, source, output, limit = sys.argv[1:]
        download(source, Path(output), int(limit))
    else:
        import yt_dlp.cookies

        with patch.object(yt_dlp.cookies, "_open_database_copy", open_database_in_memory):
            yt_dlp.main()
