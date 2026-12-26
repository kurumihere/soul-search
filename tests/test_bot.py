import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from soul_search.bot import Bot, ResultCache
from soul_search.messages import language, translate as tr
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
