import sqlite3
from contextlib import closing
from dataclasses import dataclass


@dataclass(frozen=True)
class ChatSettings:
    locale: str = "auto"
    codec: str = "all"


class SettingsStore:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS chat_settings ("
                "chat_id INTEGER PRIMARY KEY, locale TEXT NOT NULL, codec TEXT NOT NULL)"
            )

    def read(self, chat_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT locale, codec FROM chat_settings WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        return ChatSettings(*row) if row else ChatSettings()

    def save(self, chat_id, settings):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO chat_settings VALUES (?, ?, ?) "
                "ON CONFLICT(chat_id) DO UPDATE SET locale = excluded.locale, codec = excluded.codec",
                (chat_id, settings.locale, settings.codec),
            )
