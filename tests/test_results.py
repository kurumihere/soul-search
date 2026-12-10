import unittest

from soul_search.bot import Results
from soul_search.soulseek import rank


class QualityTests(unittest.TestCase):
    def test_quality_precedes_peer_speed_with_or_without_format_filter(self):
        copies = [
            {"filename": r"MP3\Artist - Song.mp3", "size": 1, "bitRate": 192},
            {"filename": r"MP3\Artist - Song.mp3", "size": 2, "bitRate": 320},
            {"filename": r"FLAC\Artist - Song.flac", "size": 3, "bitDepth": 16, "sampleRate": 44100},
            {"filename": r"FLAC\Artist - Song.flac", "size": 4, "bitDepth": 24, "sampleRate": 96000},
        ]
        peers = [{"username": str(index), "uploadSpeed": 1000 - index,
                  "hasFreeUploadSlot": index == 0, "files": [file]}
                 for index, file in enumerate(copies)]
        results = Results("search", rank(peers, "Artist - Song", album=False), False)
        self.assertEqual([item.file for _, item in results.matching()], copies[::-1])
        results.apply_preference("mp3")
        self.assertEqual([item.file for _, item in results.matching()], [copies[1], copies[0]])

    def test_album_quality_uses_available_track_specs_and_totals_all_tracks(self):
        first = {"filename": r"Artist - Album\01.flac", "size": 1}
        second = {"filename": r"Artist - Album\02.flac", "size": 2, "bitDepth": 24, "sampleRate": 96000}
        album, = rank([{"files": [first, second]}], "Artist - Album", album=True)
        self.assertEqual(album.file, second)
        self.assertEqual(album.album_size, 3)
