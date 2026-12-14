import tempfile
import unittest
import wave
from io import BytesIO
from pathlib import Path, PureWindowsPath
from unittest.mock import MagicMock, Mock, patch

import requests
from mutagen.id3 import APIC, TIT2
from mutagen.wave import WAVE
from PIL import Image

from soul_search.media import artwork, audio_thumbnail, front_pictures, lookup_cover, repair_flac


class ArtworkTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        image = BytesIO()
        Image.new("RGB", (10, 10)).save(image, "PNG")
        self.cover = image.getvalue()
        self.lookup = self.enterContext(patch("soul_search.media.lookup_cover", return_value=None))

    def make_wav(self, name):
        path = self.root / name
        with wave.open(str(path), "wb") as stream:
            stream.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
            stream.writeframes(b"\0" * 100)
        return path

    def test_embeds_peer_cover_in_wav_and_preserves_existing_tags(self):
        track = self.make_wav("Song.wav")
        tagged = WAVE(track)
        tagged.add_tags()
        tagged.tags.add(TIT2(text=["Song"]))
        tagged.tags.add(APIC(mime="image/png", type=4, desc="Cover", data=self.cover))
        tagged.save()
        fetch_neighbor = Mock(return_value=("image/png", self.cover))
        remote_path = PureWindowsPath(r"Artist\Album\Song.wav")

        artwork([track], None, "contact", remote_path, fetch_neighbor)
        artwork([track], None, "contact", remote_path, fetch_neighbor)

        tagged = WAVE(track)
        self.assertEqual(list(front_pictures(tagged)), [self.cover])
        self.assertEqual(tagged.tags["APIC:Cover"].type, 4)
        self.assertEqual(tagged.tags["TIT2"].text, ["Song"])
        fetch_neighbor.assert_called_once_with()
        self.lookup.assert_not_called()

    def test_untagged_track_tries_online_lookup_using_remote_filename(self):
        track = self.make_wav("Song.wav")
        self.lookup.return_value = "image/png", self.cover
        artwork([track], None, "contact", PureWindowsPath(r"Music\Artist - Song.wav"))
        self.lookup.assert_called_once_with("", "Artist", "Song", "contact")
        self.assertEqual(list(front_pictures(WAVE(track))), [self.cover])

    def test_thumbnail_is_ready_to_upload_from_current_position(self):
        track = self.make_wav("Song.wav")
        self.lookup.return_value = "image/png", self.cover
        artwork([track], None, "contact", PureWindowsPath(r"Music\Artist - Song.wav"))

        with audio_thumbnail(track) as thumbnail:
            data = thumbnail.read()

        with Image.open(BytesIO(data)) as image:
            self.assertEqual(image.format, "JPEG")
            image.verify()

    def test_recording_lookup_downloads_cover_from_release_group(self):
        musicbrainz = Mock()
        musicbrainz.json.return_value = {"recordings": [
            {"title": "Song", "artist-credit": [{"name": "Artist"}],
             "releases": [{"date": "2010", "release-group": {"id": "compilation",
                                                            "secondary-types": ["Compilation"]}},
                          {"date": "2015", "release-group": {"id": "album"}}]},
        ]}
        archive = Mock(base="https://coverartarchive.org")
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.iter_content.return_value = [self.cover]
        archive.session.get.return_value = response
        with patch("soul_search.media.Client", side_effect=[musicbrainz, archive]):
            self.assertEqual(lookup_cover("", "Artist", "Song", "contact"), ("image/png", self.cover))
        archive.session.get.assert_called_once_with(
            "https://coverartarchive.org/release-group/album/front-500", stream=True, timeout=12)

    def test_vocadb_matches_song_and_artist_aliases_after_musicbrainz_error(self):
        musicbrainz = Mock()
        musicbrainz.json.side_effect = requests.ConnectionError()
        vocadb = Mock()
        url = "https://static.vocadb.net/img/Album/mainThumb/12770.jpg"
        vocadb.json.side_effect = [
            {"items": [
                {"name": "終末のミュートロギア", "names": [{"value": "Mythologia's End"}],
                 "artists": [{"name": "初音ミク", "artist": {"additionalNames": "Miku, Hatsune Miku"}}],
                 "albums": [{"id": 12770, "name": "Paranormal LEGACY"}]},
                {"name": "Mythologia's End", "artists": [{"name": "Other artist"}],
                 "albums": [{"id": 42, "name": "Different album"}]},
            ]},
            {"mainPicture": {"urlThumb": url}},
        ]
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.iter_content.return_value = [self.cover]
        vocadb.session.get.return_value = response

        with patch("soul_search.media.Client", side_effect=[musicbrainz, Mock(), vocadb]):
            self.assertEqual(lookup_cover("", "Hatsune Miku", "Mythologia's End", "contact"),
                             ("image/png", self.cover))
        vocadb.json.assert_called_with("GET", "/albums/12770", params={"fields": "MainPicture"}, timeout=8)
        vocadb.session.get.assert_called_once_with(url, stream=True, timeout=12)

    def test_vocadb_skips_ambiguous_albums(self):
        musicbrainz = Mock()
        musicbrainz.json.return_value = {"recordings": []}
        vocadb = Mock()
        vocadb.json.return_value = {"items": [
            {"name": "Song", "artists": [{"name": "Artist"}],
             "albums": [{"id": 1, "name": "Album one"}, {"id": 2, "name": "Album two"}]},
        ]}

        itunes = Mock()
        itunes.json.return_value = {"results": []}
        with patch("soul_search.media.Client", side_effect=[musicbrainz, Mock(), vocadb, itunes]):
            self.assertIsNone(lookup_cover("", "Artist", "Song", "contact"))
        vocadb.json.assert_called_once()
        vocadb.session.get.assert_not_called()

    def test_itunes_fallback_requires_an_unambiguous_match(self):
        artist = "Foreground Eclipse"
        title = "I Bet You'll Forget That Even If You Noticed That"
        album = "Each And Every Word Leaves Me Here Alone"
        base = "https://is1-ssl.mzstatic.com/image/thumb/Music116/artwork.jpg/"
        song = dict(artistName=artist, trackName=title, collectionName=album,
                    collectionId=1, artworkUrl100=base + "100x100bb.jpg")
        api = Mock()
        api.json.return_value = {"results": [
            song, dict(song, collectionId=2, collectionName="Other"),
            dict(song, collectionId=3, trackName="Storytellers"),
            dict(song, collectionId=4, artistName="Other"),
        ]}
        with (patch("soul_search.media.Client", return_value=api),
              patch("soul_search.media.cover_releases", side_effect=requests.ConnectionError),
              patch("soul_search.media.vocadb_cover", side_effect=requests.Timeout),
              patch("soul_search.media.download_cover", return_value=("image/png", self.cover)) as download):
            self.assertIsNone(lookup_cover("", artist, title, "contact"))
            self.assertEqual(lookup_cover(album, artist, title, "contact"), ("image/png", self.cover))
            download.assert_called_once_with(api, base + "500x500bb.jpg")


class MetadataTests(unittest.TestCase):
    def setUp(self):
        self.track = MagicMock()
        self.track.tags = {"artist": ["Artist"], "title": ["Song"], "album": ["Artist"],
                           "tracknumber": ["5"], "genre": ["Existing"]}
        self.track.get.side_effect = self.track.tags.get
        self.track.__setitem__.side_effect = self.track.tags.__setitem__
        self.track.info.length = 237.05
        self.song = dict(artistName="Artist", trackName="Song", trackTimeMillis=237053,
                         collectionId=123, collectionName="Album", trackNumber=4,
                         releaseDate="2011-12-30T12:00:00Z", primaryGenreName="Metal")
        self.api = self.enterContext(patch("soul_search.media.Client")).return_value

    def test_repairs_placeholder_album_and_keeps_existing_genre(self):
        self.api.json.return_value = {"results": [self.song]}
        repair_flac(self.track, "contact", False)
        self.track.save.assert_called_once()
        self.assertEqual(self.track.tags["album"], "Album")
        self.assertEqual(self.track.tags["tracknumber"], "4")
        self.assertEqual(self.track.tags["date"], "2011-12-30")
        self.assertEqual(self.track.tags["genre"], ["Existing"])

    def test_skips_ambiguous_matches_and_different_durations(self):
        for songs in ([self.song, dict(self.song, collectionId=124)],
                      [self.song, dict(self.song, trackNumber=8)],
                      [dict(self.song, trackTimeMillis=240053)]):
            self.api.json.return_value = {"results": songs}
            repair_flac(self.track, "contact", False)
        self.track.save.assert_not_called()
        self.track.__setitem__.assert_not_called()

    def test_protects_identified_self_titled_album(self):
        self.track.tags["date"] = ["2011"]
        repair_flac(self.track, "contact", False)
        self.api.json.assert_not_called()
        self.track.save.assert_not_called()
