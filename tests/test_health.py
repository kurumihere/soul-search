import unittest
from unittest.mock import patch

import requests

from soul_search import health


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.poll = self.enterContext(patch.object(health, "LAST_POLL"))
        self.enterContext(patch.object(health.time, "time", return_value=100))
        self.enterContext(patch.dict(health.os.environ, SLSKD_API_KEY="test"))
        self.online = self.enterContext(patch.object(health.Soulseek, "online", return_value=True))

    def test_waits_for_successful_poll_and_rejects_stale_poll(self):
        self.poll.stat.side_effect = FileNotFoundError
        self.assertFalse(health.ready())
        self.poll.stat.side_effect = None
        self.poll.stat.return_value.st_mtime = 10
        self.assertFalse(health.ready())
        self.online.assert_not_called()

    def test_requires_soulseek_login_and_recent_poll(self):
        self.poll.stat.return_value.st_mtime = 75
        self.assertTrue(health.ready())
        self.online.return_value = False
        self.assertFalse(health.ready())
        self.online.side_effect = requests.Timeout
        self.assertFalse(health.ready())
