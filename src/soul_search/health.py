import os
import time
from pathlib import Path

import requests

from .soulseek import Soulseek

LAST_POLL = Path("/tmp/soul-search-poll")


def ready():
    # A successful long poll can take 25 seconds even when no messages arrive.
    try:
        if not 0 <= time.time() - LAST_POLL.stat().st_mtime < 90:
            return False
        client = Soulseek("http://127.0.0.1:5030/api/v0", headers={
            "X-API-Key": os.environ["SLSKD_API_KEY"]})
        return client.online()
    except (OSError, requests.RequestException, KeyError, TypeError, ValueError):
        return False


if __name__ == "__main__":
    raise SystemExit(0 if ready() else 1)
