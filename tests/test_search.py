import unittest
from unittest.mock import Mock, patch

import requests

from soul_search.soulseek import Soulseek


class SearchTests(unittest.TestCase):
    @patch("soul_search.soulseek.time.sleep")
    def test_poll_timeout_removes_search_even_when_cleanup_fails(self, sleep):
        client = Soulseek("http://unused")
        client.online = Mock(return_value=True)
        client.json = Mock(side_effect=[{"id": "abc"}, requests.Timeout(), requests.ConnectionError()])
        with self.assertLogs("soul-search", "WARNING"), self.assertRaises(requests.Timeout):
            client.search_responses("song")
        client.json.assert_called_with("DELETE", "/searches/abc")
