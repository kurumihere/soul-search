import threading
from typing import Any

import requests


class Client:
    def __init__(self, base, headers=None):
        self.base = base
        self.headers = headers or {}
        self.sessions = threading.local()

    @property
    def session(self):
        if not hasattr(self.sessions, "http"):
            session = requests.Session()
            session.trust_env = False
            session.headers.update(self.headers)
            self.sessions.http = session
        return self.sessions.http

    def json(self, method, path, *, timeout=15, **kwargs) -> Any:
        response = self.session.request(method, self.base + path, timeout=timeout, **kwargs)
        response.raise_for_status()
        return response.json() if response.content else None
