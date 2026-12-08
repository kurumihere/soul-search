import json
from contextvars import ContextVar
from pathlib import Path

language = ContextVar("language", default="en")
locale_dir = Path(__file__).with_name("locales")
MESSAGES = {locale: json.loads((locale_dir / f"{locale}.json").read_text(encoding="utf-8"))
            for locale in ("en", "ru")}


def locale_for(code):
    return "ru" if (code or "").lower().split("-", 1)[0] == "ru" else "en"


def translate(key, **values):
    return MESSAGES[language.get()][key].format(**values)


def byte_units():
    return MESSAGES[language.get()]["units"]
