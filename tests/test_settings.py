import unittest
from unittest.mock import Mock

from soul_search.bot import Bot, ChatSettings, ResultCache, Results
from soul_search.messages import translate as tr
from soul_search.soulseek import rank


class SettingsTests(unittest.TestCase):
    def test_format_change_expires_old_buttons_and_refreshes_return_link(self):
        app = Bot.__new__(Bot)
        app.settings = Mock()
        app.settings.read.return_value = ChatSettings()
        app.telegram = Mock()
        app.send = Mock()
        app.download = Mock()
        files = [{"filename": f"song.{ext}", "size": 1} for ext in ("mp3", "flac")]
        results = Results("old", rank([{"files": files}], "song", False), False)
        app.results = ResultCache()
        app.results.put(1, results)

        app.choose(1, "settings:codec:flac", 22)
        menu = app.telegram.json.call_args.kwargs["json"]
        back = menu["reply_markup"]["inline_keyboard"][-1][0]["callback_data"]
        self.assertEqual(back, f"{results.key}:p0")
        app.choose(1, "old:best", 11)
        app.send.assert_called_once_with(1, tr("expired"))
        app.download.assert_not_called()
        app.choose(1, back, 22)
        app.choose(1, f"{results.key}:best", 22)
        app.download.assert_called_once_with(1, [results.items[0]], False, "flac")
