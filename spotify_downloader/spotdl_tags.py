"""Use spotDL's tagger on a local MP3 prepared by an authorized provider."""

import sys
from pathlib import Path
from unittest.mock import patch

from mutagen.id3 import ID3


def tag(path: Path, key: str, title: str, artist: str, album: str) -> None:
    # spotDL initializes its configuration directory on import. Keep it with the
    # temporary audio in this isolated worker process.
    with patch.object(Path, "home", return_value=path.parent):
        from spotdl.types.song import Song
        from spotdl.utils.metadata import embed_metadata

    song = Song.from_missing_data(
        song_id=key, url=f"https://open.spotify.com/track/{key}",
        name=title, artists=[artist], artist=artist, album_artist=artist,
        album_name=album, date="", publisher="", isrc="",
    )
    # The existing MP3 already contains any available authorized cover and license credit.
    embed_metadata(path, song, skip_album_art=True)
    tags = ID3(path)
    for frame in ("TRCK", "TPOS", "TENC", "TDRC", "TSRC"):
        tags.delall(frame)
    tags.save(path, v2_version=3)


if __name__ == "__main__":
    tag(Path(sys.argv[1]), *sys.argv[2:])
