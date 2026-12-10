import threading

import requests


class Client:
    def __init__(self, base, headers=None, *, trust_env=False):
        self.base = base
        self.headers = headers or {}
        self.trust_env = trust_env
        self.sessions = threading.local()

    @property
    def session(self):
        if not hasattr(self.sessions, "http"):
            session = requests.Session()
            session.trust_env = self.trust_env
            session.headers.update(self.headers)
            self.sessions.http = session
        return self.sessions.http

    def json(self, method, path, *, timeout=15, **kwargs):
        response = self.session.request(method, self.base + path, timeout=timeout, **kwargs)
        response.raise_for_status()
        return response.json() if response.content else None
