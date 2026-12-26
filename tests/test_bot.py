import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from soul_search.bot import Bot, ResultCache
from soul_search.messages import language
from soul_search.messages import translate as tr
from soul_search.settings import SettingsStore
from soul_search.soulseek import rank


class BotTests(unittest.TestCase):
    def setUp(self):
        self.app = Bot.__new__(Bot)
        self.app.admin = 42
        self.app.results = ResultCache()
        self.app.telegram = Mock()
        self.app.soulseek = Mock()
        self.app.send = Mock()
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.app.settings = SettingsStore(Path(folder) / "settings.sqlite3")
        self.addCleanup(language.reset, language.set("en"))

    def test_short_queries_are_rejected_before_progress_in_both_languages(self):
        for locale in ("en", "ru"):
            language.set(locale)
            for query in ("d", "я", "a b", "/album x", "!", "1_2"):
                self.app.send.reset_mock()
                self.app.handle(1, query)
                self.app.send.assert_called_once_with(1, tr("short_query"))
        self.app.soulseek.search.assert_not_called()

    def test_invalid_commands_and_length(self):
        for query in ("", "/album", "/album /help", "/unknown", "a" * 161):
            self.app.handle(1, query)
            self.app.send.assert_called_once_with(1, tr("invalid_query"))
            self.app.send.reset_mock()
        self.app.soulseek.search.assert_not_called()

    def test_two_characters_and_album_whitespace(self):
        self.app.soulseek.search.return_value = []
        for query, term, album in (("11", "11", False), ("/album\n  Ёж", "Ёж", True)):
            self.app.handle(1, query)
            self.app.soulseek.search.assert_called_with(term, album)
            self.app.send.assert_called_with(1, tr("no_results"))

    def test_reconnect_is_restricted_to_admin(self):
        self.app.handle(1, "/reconnect")
        self.app.soulseek.reconnect.assert_not_called()
        self.app.send.assert_called_with(1, tr("admin_only"))
        self.app.handle(42, "/reconnect")
        self.app.soulseek.reconnect.assert_called_once_with()
        self.app.send.assert_called_with(42, tr("reconnected"))

    def test_help_language_and_format_persist_per_chat(self):
        self.app.handle(1, "/start")
        self.assertIn(tr("help"), self.app.telegram.json.call_args.kwargs["json"]["text"])
        self.app.choose(1, "settings:language:ru", 10)
        self.app.choose(1, "settings:codec:mp3", 10)
        self.app.handle(1, "/help")
        self.app.send.assert_called_with(1, tr("help"))
        self.assertEqual(language.get(), "ru")
        self.assertEqual(self.app.settings.read(1).codec, "mp3")
        self.assertEqual(self.app.settings.read(2).codec, "all")
        self.app.choose(1, "settings:language:auto", 10, "en")
        self.assertEqual(language.get(), "en")

    def test_pagination_and_filter_use_original_track_index(self):
        files = [{"filename": f"Song {i}.flac", "size": 1} for i in range(8)]
        files.append({"filename": "Song 9.mp3", "size": 1})
        self.app.soulseek.search.return_value = rank([{"username": "peer", "files": files}], "Song", False)
        self.app.handle(1, "Song")
        results = self.app.results.get(1)
        self.app.choose(1, f"{results.key}:p1", 10)
        self.assertIn("Song 9", self.app.telegram.json.call_args.kwargs["json"]["text"])
        self.app.choose(1, f"{results.key}:fmp3", 10)
        self.app.download = Mock()
        self.app.choose(1, f"{results.key}:8", 10)
        self.app.download.assert_called_once_with(1, [results.items[8]], False, "mp3")
