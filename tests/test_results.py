import unittest
from pathlib import PureWindowsPath
from unittest.mock import Mock, patch

from soul_search.bot import ResultCache, Results
from soul_search.media import audio_metadata, cover_identity, track_identity
from soul_search.soulseek import Candidate, rank, source_key


class QualityTests(unittest.TestCase):
    def test_quality_precedes_peer_speed_with_or_without_format_filter(self):
        copies = [
            {"filename": r"MP3\Artist - Song.mp3", "size": 1, "bitRate": 192},
            {"filename": r"MP3\Artist - Song.mp3", "size": 2, "bitRate": 320},
            {"filename": r"FLAC\Artist - Song.flac", "size": 3, "bitDepth": 16, "sampleRate": 44100},
            {"filename": r"FLAC\Artist - Song.flac", "size": 4, "bitDepth": 24, "sampleRate": 96000},
        ]
        peers = [
            {
                "username": str(index),
                "uploadSpeed": 1000 - index,
                "hasFreeUploadSlot": index == 0,
                "files": [file],
            }
            for index, file in enumerate(copies)
        ]
        results = Results("search", rank(peers, "Artist - Song", album=False), False)
        self.assertEqual([item.file for _, item in results.matching()], copies[::-1])
        results.apply_preference("mp3")
        self.assertEqual([item.file for _, item in results.matching()], [copies[1], copies[0]])

    def test_album_quality_uses_available_track_specs_and_totals_all_tracks(self):
        first = {"filename": r"Artist - Album\01.flac", "size": 1}
        second = {"filename": r"Artist - Album\02.flac", "size": 2, "bitDepth": 24, "sampleRate": 96000}
        (album,) = rank([{"files": [first, second]}], "Artist - Album", album=True)
        self.assertEqual(album.file, second)
        self.assertEqual(album.album_size, 3)


class FormattingTests(unittest.TestCase):
    def test_numbered_credits_and_versions(self):
        title = "I Bet You'll Forget That Even If You Noticed That"
        for prefix in ("(03)", "[04]", "01.", "02 -"):
            path = PureWindowsPath(rf"[Foreground Eclipse]\Album\{prefix} [Merami] {title}.flac")
            self.assertEqual(track_identity(path), (title, "Foreground Eclipse / Merami"))
            self.assertEqual(track_identity(path, for_cover=True), (title, "Foreground Eclipse"))
        version = title + " (I Was Still There)"
        path = PureWindowsPath(rf"TLMC\Album\(10) [Foreground Eclipse] {version}.flac")
        self.assertEqual(track_identity(path), (version, "Foreground Eclipse"))
        path = PureWindowsPath("Foreground_Eclipse - " + title.replace(" ", "_") + ".flac")
        self.assertEqual(track_identity(path), (title, "Foreground Eclipse"))

    def test_result_escapes_markup_and_separates_transfer_details(self):
        path = PureWindowsPath("A_&_B - Song_<Live>.flac")
        item = Candidate(
            {"hasFreeUploadSlot": True, "uploadSpeed": 1048576},
            path,
            {"filename": str(path), "size": 2097152, "length": 237, "bitDepth": 24, "sampleRate": 44100},
        )
        page = Results("key", [item], False).page(0)
        self.assertEqual(page["parse_mode"], "HTML")
        self.assertIn(
            "<b>1. Song &lt;Live&gt;</b>\nA &amp; B\n"
            "<code>FLAC | 24-bit | 44.1 kHz | 3:57</code>\n2 MiB | 1 MiB/s",
            page["text"],
        )

    def test_tags_are_normalized_without_writing_to_the_file(self):
        path = PureWindowsPath("song.flac")
        track = Mock(tags={}, info=Mock(length=237, bits_per_sample=16, sample_rate=44100, bitrate=0))
        track.get.side_effect = {
            "title": ["(03) Song_Name (Live)"],
            "artist": ["[Foreground_Eclipse]"],
            "album": ["Album_Name"],
        }.get
        with patch("soul_search.media.audio_file", return_value=track):
            fields = audio_metadata(path)
        self.assertEqual(fields["title"], "Song Name (Live)")
        self.assertEqual(fields["performer"], "Foreground Eclipse")
        self.assertEqual(
            cover_identity(track, path, False), ("Album Name", "Foreground Eclipse", fields["title"])
        )
        track.save.assert_not_called()

    def test_known_normalized_copy_follows_other_lossless_sources(self):
        peers = [
            {
                "username": str(depth),
                "files": [{"filename": "Artist - Song.flac", "size": depth, "bitDepth": depth}],
            }
            for depth in (16, 24)
        ]
        best, other = rank(peers, "Artist - Song", False)
        self.assertEqual(best.file["bitDepth"], 24)
        self.assertEqual(rank(peers, "Artist - Song", False, {source_key(best)}), [other, best])


class CacheTests(unittest.TestCase):
    @patch("soul_search.bot.time.monotonic")
    def test_expiry_and_eviction_follow_last_access(self, clock):
        cache = ResultCache(capacity=2, ttl=10)
        clock.return_value = 0
        cache.put(1, "first")
        cache.put(2, "second")
        clock.return_value = 5
        self.assertEqual(cache.get(1), "first")
        cache.put(3, "third")
        self.assertIsNone(cache.get(2))
        clock.return_value = 11
        cache.expire()
        self.assertEqual(cache.get(1), "first")
        clock.return_value = 15
        self.assertIsNone(cache.get(3))
        clock.return_value = 21
        cache.expire()
        self.assertFalse(cache.entries)


class RelevanceTests(unittest.TestCase):
    def test_exact_recording_beats_lossless_remix_and_wrong_artist(self):
        exact = {"filename": "Artist - Song.mp3", "size": 1}
        files = [
            {"filename": "Artist - Song (Remix).flac", "size": 2},
            {"filename": r"Artist\Other - Song.flac", "size": 2},
            exact,
        ]
        self.assertEqual(rank([{"files": files}], "Artist - Song", False)[0].file, exact)

    def test_album_requires_distinct_tracks_in_one_format(self):
        first = {"filename": r"Album\01.flac", "size": 1}
        copy = {"filename": r"Album\01.mp3", "size": 2}
        files = [first, first, copy]
        self.assertEqual(rank([{"files": files}], "Album", True), [])
        files.append({"filename": r"Album\02.flac", "size": 3})
        (album,) = rank([{"files": files}], "Album", True)
        self.assertEqual(album.album_size, 4)
