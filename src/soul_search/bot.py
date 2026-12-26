import asyncio
import logging
import mimetypes
import os
import shutil
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from html import escape
from pathlib import Path
from traceback import walk_tb
from zipfile import ZIP_STORED, ZipFile

import requests
from telethon import TelegramClient
from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeFilename, PeerUser

from .health import LAST_POLL
from .http_client import Client
from .media import (
    COVER_LIMIT,
    artwork,
    audio_metadata,
    audio_specs,
    audio_thumbnail,
    clean_name,
    cover_priority,
    display_title,
    nearby_cover,
    safe_title,
    track_identity,
    words,
)
from .messages import byte_units, language, locale_for
from .messages import translate as tr
from .settings import ChatSettings, SettingsStore
from .soulseek import (
    FORMATS,
    Candidate,
    Soulseek,
    SoulseekOffline,
    SoulseekSearchError,
    TransferCancelled,
    TransferControl,
    alternate_sources,
    extension,
    searchable,
    source_key,
)

ROOT = Path("/downloads")
TELEGRAM_UPLOAD_LIMIT = 1_990_000_000
MAX_JOB = 1_000_000_000
PAGE_SIZE = 8
MAX_ACTIVE_CHATS = 4
LANGUAGE_OPTIONS = {"auto": None, "ru": "Русский", "en": "English"}
LOG = logging.getLogger("soul-search")
JOB_STAGE = ContextVar("job_stage", default="dispatch")


def failure_details(error):
    # Exception messages and source lines may contain request URLs or user data.
    location = "unknown"
    for frame, line in walk_tb(error.__traceback__):
        module = frame.f_globals.get("__name__", "")
        if module.startswith("soul_search.") or module == __name__:
            filename = Path(frame.f_code.co_filename).name
            location = f"{filename}:{line} ({frame.f_code.co_name})"
    reason = type(error).__name__
    if isinstance(error, requests.HTTPError) and error.response is not None:
        reason += f" (HTTP {error.response.status_code})"
    return f"{reason} at {location}"


def format_bytes(size):
    units = byte_units()
    for divisor, unit in zip((1024**3, 1024**2, 1024), reversed(units[1:]), strict=True):
        if size >= divisor:
            return f"{size / divisor:.1f}".rstrip("0").rstrip(".") + f" {unit}"
    return f"{size} {units[0]}"


def transfer_progress(received, total):
    percent = min(100, received * 100 // total)
    filled = percent // 10
    bar = "━" * filled + "─" * (10 - filled)
    return f"{bar}  {percent}%\n{format_bytes(min(received, total))} / {format_bytes(total)}"


@dataclass
class Results:
    key: str
    items: list[Candidate]
    album: bool
    codec: str = "all"
    preferred: str = "all"

    def apply_preference(self, codec):
        self.preferred = codec
        self.codec = codec if codec in self.formats() else "all"

    def matching(self):
        return [
            (index, item)
            for index, item in enumerate(self.items)
            if self.codec == "all" or extension(item.file)[1:] == self.codec
        ]

    def formats(self):
        options = sorted({extension(item.file)[1:] for item in self.items})
        return ["all", *options]

    def format_menu(self):
        buttons = []
        for option in self.formats():
            label = tr("all_formats") if option == "all" else option.upper()
            if option == self.codec:
                label = f"✅ {label}"
            buttons.append({"text": label, "callback_data": f"{self.key}:f{option}"})
        rows = [buttons[index : index + 3] for index in range(0, len(buttons), 3)]
        rows.append([{"text": tr("back_to_results"), "callback_data": f"{self.key}:p0"}])
        return {"text": tr("choose_format"), "reply_markup": {"inline_keyboard": rows}}

    def page(self, index):
        matching = self.matching()
        pages = (len(matching) + PAGE_SIZE - 1) // PAGE_SIZE
        if not 0 <= index < pages:
            raise ValueError("Invalid result page")
        start = index * PAGE_SIZE
        active = tr("all") if self.codec == "all" else self.codec.upper()
        buttons = [
            [
                {"text": tr("format", name=active), "callback_data": f"{self.key}:formats"},
                {"text": tr("best"), "callback_data": f"{self.key}:best"},
            ]
        ]
        heading = tr("results", count=len(matching), page=index + 1, total=pages)
        if self.preferred not in self.formats():
            heading += "\n" + tr("preferred_unavailable", name=self.preferred.upper())
        lines = [escape(heading)]
        choices = []
        for position, (number, item) in enumerate(matching[start : start + PAGE_SIZE], start + 1):
            track, artist = track_identity(item.path)
            title = clean_name(item.path.parent.name) if self.album else track
            title = " ".join(title.split())
            if len(title) > 180:
                title = title[:179] + "…"
            artist = tr("artist_unknown") if not artist else " ".join(artist.split())[:100]
            codec = extension(item.file)[1:].upper()
            queue = item.peer.get("queueLength") or 0
            speed = item.peer.get("uploadSpeed") or 0
            rate = format_bytes(speed) + tr("per_second") if speed else tr("unknown_speed")
            size = (
                tr("at_least", size=format_bytes(item.album_size))
                if self.album
                else format_bytes(item.file["size"])
            )
            details = [codec]
            if not self.album:
                details.extend(audio_specs(item.file))
                if seconds := item.file.get("length"):
                    minutes, seconds = divmod(seconds, 60)
                    details.append(f"{minutes}:{seconds:02d}")
            transfer = [size]
            if not item.peer.get("hasFreeUploadSlot"):
                transfer.append(tr("queue", count=queue) if queue else tr("queued"))
            transfer.append(rate)
            lines.append(
                f"<b>{position}. {escape(title, quote=False)}</b>\n{escape(artist, quote=False)}\n"
                f"<code>{escape(' | '.join(details))}</code>\n{escape(' | '.join(transfer))}"
            )
            choices.append({"text": str(position), "callback_data": f"{self.key}:{number}"})
        buttons.extend(choices[offset : offset + 4] for offset in range(0, len(choices), 4))
        nav = []
        if index:
            nav.append({"text": tr("back"), "callback_data": f"{self.key}:p{index - 1}"})
        if index + 1 < pages:
            nav.append({"text": tr("next"), "callback_data": f"{self.key}:p{index + 1}"})
        if nav:
            buttons.append(nav)
        buttons.append([{"text": tr("settings"), "callback_data": "settings:open"}])
        return {
            "text": "\n\n".join(lines),
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": buttons},
        }


class ResultCache:
    def __init__(self, capacity=64, ttl=1800):
        self.capacity = capacity
        self.ttl = ttl
        self.entries = OrderedDict()
        self.lock = threading.Lock()

    def expire(self):
        with self.lock:
            cutoff = time.monotonic() - self.ttl
            while self.entries:
                timestamp, _ = next(iter(self.entries.values()))
                if timestamp > cutoff:
                    break
                self.entries.popitem(last=False)

    def get(self, chat_id):
        with self.lock:
            entry = self.entries.pop(chat_id, None)
            now = time.monotonic()
            if entry is None or now - entry[0] >= self.ttl:
                return None
            self.entries[chat_id] = (now, entry[1])
            return entry[1]

    def discard(self, chat_id):
        with self.lock:
            self.entries.pop(chat_id, None)

    def put(self, chat_id, results):
        with self.lock:
            self.entries[chat_id] = (time.monotonic(), results)
            self.entries.move_to_end(chat_id)
            if len(self.entries) > self.capacity:
                self.entries.popitem(last=False)


class Bot:
    def __init__(self):
        self.admin = int(os.environ["TELEGRAM_USER_ID"])
        self.token = os.environ["TELEGRAM_BOT_TOKEN"]
        local_api = os.environ.get("TELEGRAM_LOCAL_API_URL", "").rstrip("/")
        self.upload_limit = TELEGRAM_UPLOAD_LIMIT
        self.api_id = int(os.environ["TELEGRAM_API_ID"])
        self.api_hash = os.environ["TELEGRAM_API_HASH"]
        endpoint = f"{local_api or 'https://api.telegram.org'}/bot{self.token}"
        self.updates = Client(endpoint)
        self.telegram = Client(endpoint)
        self.soulseek = Soulseek(
            "http://127.0.0.1:5030/api/v0", headers={"X-API-Key": os.environ["SLSKD_API_KEY"]}
        )
        self.contact = ""
        self.results = ResultCache()
        self.transfers = {}
        self.settings = SettingsStore("/var/lib/soul-search/settings.sqlite3")
        self.mtproto_lock = threading.Lock()

    def send(self, chat_id, text):
        return self.telegram.json("POST", "/sendMessage", data={"chat_id": chat_id, "text": text})

    def settings_menu(self, chat_id, panel="open", show_help=False):
        settings = self.settings.read(chat_id)
        locale_label = LANGUAGE_OPTIONS[settings.locale] or tr("automatic")
        codec_label = tr("all_formats") if settings.codec == "all" else settings.codec.upper()
        if panel == "language":
            title = tr("choose_language")
            choices = [(code, label or tr("automatic")) for code, label in LANGUAGE_OPTIONS.items()]
            selected = settings.locale
        elif panel == "codec":
            title = tr("choose_preferred_format")
            choices = [("all", tr("all_formats")), *((codec[1:], codec[1:].upper()) for codec in FORMATS)]
            selected = settings.codec
        else:
            title = tr("settings")
            if show_help:
                title = tr("help") + "\n\n" + title
            rows = [
                [{"text": tr("language_setting", name=locale_label), "callback_data": "settings:language"}],
                [{"text": tr("preferred_setting", name=codec_label), "callback_data": "settings:codec"}],
            ]
            if results := self.results.get(chat_id):
                rows.append([{"text": tr("back_to_results"), "callback_data": f"{results.key}:p0"}])
            return {"text": title, "reply_markup": {"inline_keyboard": rows}}

        buttons = [
            {"text": f"✅ {label}" if key == selected else label, "callback_data": f"settings:{panel}:{key}"}
            for key, label in choices
        ]
        rows = [buttons[index : index + 3] for index in range(0, len(buttons), 3)]
        rows.append([{"text": tr("back"), "callback_data": "settings:open"}])
        return {"text": title, "reply_markup": {"inline_keyboard": rows}}

    def download_progress(self, chat_id, title, total, control):
        headline = display_title(title)[:200]
        status = tr("waiting")
        keyboard = {"inline_keyboard": [[{"text": tr("cancel"), "callback_data": f"cancel:{control.key}"}]]}
        message = self.telegram.json(
            "POST",
            "/sendMessage",
            json={
                "chat_id": chat_id,
                "text": f"{headline}\n{status}",
                "reply_markup": keyboard,
            },
        )
        message_id = message["result"]["message_id"]
        last_edit = time.monotonic()
        edit_lock = threading.Lock()

        def update(value, final=False):
            nonlocal status, last_edit
            with edit_lock:
                if control.cancelled.is_set() and not final:
                    return
                now = time.monotonic()
                if isinstance(value, int):
                    if not value or now - last_edit < 4:
                        return
                    value = transfer_progress(value, total)
                if status == value and not final:
                    return
                last_edit = now
                try:
                    self.telegram.json(
                        "POST",
                        "/editMessageText",
                        timeout=5,
                        json={
                            "chat_id": chat_id,
                            "message_id": message_id,
                            "text": f"{headline}\n{value}",
                            "reply_markup": {"inline_keyboard": []} if final else keyboard,
                        },
                    )
                    status = value
                except requests.RequestException:
                    LOG.info("Unable to update download progress")

        def remove(fallback):
            try:
                self.telegram.json(
                    "POST",
                    "/deleteMessage",
                    timeout=5,
                    json={
                        "chat_id": chat_id,
                        "message_id": message_id,
                    },
                )
            except requests.RequestException:
                LOG.info("Unable to remove download progress")
                update(fallback, final=True)

        return update, remove

    def mtproto_client(self):
        return TelegramClient(
            "/var/lib/soul-search/telegram",
            self.api_id,
            self.api_hash,
            receive_updates=False,
            timeout=10,
            connection_retries=2,
        )

    async def deliver(self, chat_id, path, update, control, identity=None):
        attributes: list[DocumentAttributeFilename | DocumentAttributeAudio] = [
            DocumentAttributeFilename(path.name)
        ]
        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        options = {"force_document": True, "attributes": attributes, "mime_type": mime_type}
        codec = path.suffix.lower()
        if codec in {".flac", ".mp3", ".m4a"}:
            tags = audio_metadata(path, identity)
            attributes.append(
                DocumentAttributeAudio(
                    duration=tags.get("duration", 0),
                    title=tags["title"],
                    performer=tags.get("performer"),
                )
            )
            options["force_document"] = False
            if tags["specs"]:
                specs = " | ".join([codec[1:].upper(), *tags["specs"]])
                options["caption"] = f"<code>{escape(specs)}</code>"
                options["parse_mode"] = "html"
            if codec == ".flac":
                options["mime_type"] = "audio/flac"
            if thumbnail := audio_thumbnail(path):
                options["thumb"] = thumbnail

        update(f"{tr('uploading')}\n{transfer_progress(0, path.stat().st_size)}")
        last_edit = time.monotonic()

        async def progress(sent, total):
            nonlocal last_edit
            now = time.monotonic()
            if sent == total or now - last_edit >= 4:
                status = transfer_progress(sent, total)
                await asyncio.to_thread(update, f"{tr('uploading')}\n{status}")
                last_edit = now

        client = self.mtproto_client()

        async def upload():
            # Telethon returns a coroutine when the event loop is already running.
            await client.start(bot_token=self.token)  # pyright: ignore[reportGeneralTypeIssues]
            # Telethon awaits async progress callbacks despite its synchronous type hint.
            return await client.upload_file(
                path,
                part_size_kb=512,
                progress_callback=progress,  # pyright: ignore[reportArgumentType]
            )

        try:
            async with asyncio.timeout(1800):
                control.check()
                uploading = asyncio.create_task(upload())
                try:
                    while not uploading.done():
                        await asyncio.wait((uploading,), timeout=0.5)
                        control.check()
                    uploaded = uploading.result()
                finally:
                    if not uploading.done():
                        uploading.cancel()
                        await asyncio.gather(uploading, return_exceptions=True)
                control.begin_publishing()
                await asyncio.to_thread(update, tr("publishing"), True)
                await client.send_file(PeerUser(chat_id), uploaded, **options)
        finally:
            await client.disconnect()  # pyright: ignore[reportGeneralTypeIssues]

    def fetch_neighbor(self, item, work, control):
        try:
            control.check()
            files = [
                file
                for file in self.soulseek.directory(item, timeout=12)
                if cover_priority(file["filename"]) and 0 < file["size"] <= COVER_LIMIT
            ]
        except requests.RequestException, OSError, KeyError, ValueError:
            LOG.info("Unable to browse the peer's directory for covers")
            return None
        files.sort(key=lambda file: -cover_priority(file["filename"]))
        for file in files[:3]:
            job = work / str(uuid.uuid4())
            try:
                completed = self.soulseek.download(item, [file], job, idle_timeout=20, control=control)
                if cover := nearby_cover(completed):
                    return cover
            except requests.RequestException, OSError, ValueError:
                LOG.info("Peer's cover was unavailable")
        return None

    def handle(self, chat_id, text):
        if text == "/reconnect":
            if chat_id != self.admin:
                self.send(chat_id, tr("admin_only"))
                return
            JOB_STAGE.set("reconnect")
            connected = self.soulseek.reconnect()
            self.send(chat_id, tr("reconnected") if connected else tr("reconnect_failed"))
            return
        if text in {"/start", "/settings"}:
            self.telegram.json(
                "POST",
                "/sendMessage",
                json={"chat_id": chat_id, **self.settings_menu(chat_id, show_help=text == "/start")},
            )
            return
        if text == "/help":
            self.send(chat_id, tr("help"))
            return
        query = text.strip()
        album = query.split(maxsplit=1)[:1] == ["/album"]
        if album:
            query = query.removeprefix("/album").strip()
        if not query or query.startswith("/") or len(query) > 160:
            self.send(chat_id, tr("invalid_query"))
            return
        if not searchable(words(query)):
            self.send(chat_id, tr("short_query"))
            return
        JOB_STAGE.set("show search progress")
        self.send(chat_id, tr("searching"))
        self.results.discard(chat_id)
        JOB_STAGE.set("search")
        candidates = [
            item
            for item in self.soulseek.search(query, album)
            if (item.album_size if album else item.file["size"]) <= MAX_JOB
        ]
        JOB_STAGE.set("show results")
        if not candidates:
            self.send(chat_id, tr("no_results"))
            return
        results = Results(uuid.uuid4().hex, candidates, album)
        results.apply_preference(self.settings.read(chat_id).codec)
        self.results.put(chat_id, results)
        self.telegram.json("POST", "/sendMessage", json={"chat_id": chat_id, **results.page(0)})

    def choose_settings(self, chat_id, action, device_locale):
        panel, _, value = action.partition(":")
        if panel not in {"open", "language", "codec"}:
            return None
        if not value:
            return self.settings_menu(chat_id, panel)
        settings = self.settings.read(chat_id)
        if panel == "language" and value in LANGUAGE_OPTIONS:
            settings = ChatSettings(value, settings.codec)
            language.set(device_locale if value == "auto" else value)
        elif panel == "codec" and (value == "all" or f".{value}" in FORMATS):
            settings = ChatSettings(settings.locale, value)
        else:
            return None
        self.settings.save(chat_id, settings)
        if panel == "codec" and (results := self.results.get(chat_id)):
            results.apply_preference(value)
            results.key = uuid.uuid4().hex
        return self.settings_menu(chat_id)

    def choose(self, chat_id, data, message_id, device_locale="en"):
        key, _, action = data.partition(":")
        if key == "settings":
            if menu := self.choose_settings(chat_id, action, device_locale):
                self.telegram.json(
                    "POST", "/editMessageText", json={"chat_id": chat_id, "message_id": message_id, **menu}
                )
            return
        results = self.results.get(chat_id)
        if not results or key != results.key:
            self.send(chat_id, tr("expired"))
            return
        if action == "formats":
            menu = results.format_menu()
        elif action.startswith("f") and action[1:] in results.formats():
            results.codec = action[1:]
            results.key = uuid.uuid4().hex
            menu = results.page(0)
        elif action.startswith("p") and action[1:].isdigit():
            menu = results.page(int(action[1:]))
        elif action == "best":
            self.download(chat_id, [item for _, item in results.matching()], results.album, results.codec)
            return
        elif action.isdigit() and int(action) in dict(results.matching()):
            item = results.items[int(action)]
            sources = [item] if results.album else alternate_sources(item, results.items)
            self.download(chat_id, sources, results.album, extension(item.file)[1:])
            return
        else:
            return
        self.telegram.json(
            "POST", "/editMessageText", json={"chat_id": chat_id, "message_id": message_id, **menu}
        )

    def download(self, chat_id, candidates, album, codec="all"):
        JOB_STAGE.set("create download directory")
        work = ROOT / str(uuid.uuid4())
        work.mkdir()
        control = TransferControl()
        self.transfers[chat_id] = control
        update = None
        remove_progress = None
        try:
            tried = set()
            oversized = False
            for item in candidates:
                control.check()
                peer = item.peer["username"]
                if peer in tried:
                    continue
                if not album and item.file["size"] > self.upload_limit:
                    oversized = True
                    continue
                if len(tried) >= 4:
                    break
                tried.add(peer)
                job = work / str(uuid.uuid4())
                try:
                    JOB_STAGE.set("select files")
                    selected_codec = extension(item.file)[1:] if album else codec
                    files = self.soulseek.selection(item, album, selected_codec)
                    size = sum(f["size"] for f in files)
                    if size > min(MAX_JOB, self.upload_limit):
                        oversized = True
                        continue
                    identity = None if album else track_identity(item.path)
                    title = identity[0] if identity is not None else item.path.parent.name
                    control.check()
                except (requests.RequestException, ValueError, OSError) as error:
                    self.log_download_failure(len(tried), error)
                    continue
                JOB_STAGE.set("show download progress")
                if remove_progress:
                    remove_progress(tr("trying_source"))
                update, remove_progress = self.download_progress(chat_id, title, size, control)
                try:
                    JOB_STAGE.set("download from peer")
                    completed = self.soulseek.download(item, files, job, progress=update, control=control)
                except (requests.RequestException, ValueError, OSError) as error:
                    control.check()
                    self.log_download_failure(len(tried), error)
                    continue
                JOB_STAGE.set("prepare files")
                update(tr("preparing"))
                artwork(
                    completed,
                    job if album else None,
                    self.contact,
                    item.path,
                    None if album else lambda item=item: self.fetch_neighbor(item, work, control),
                    on_normalized=lambda item=item: self.soulseek.normalized.append(source_key(item)),
                )
                control.check()
                if album:
                    output = work / (safe_title(item.path.parent.name) + ".zip")
                    JOB_STAGE.set("archive album")
                    with ZipFile(output, "w", ZIP_STORED) as archive:
                        for file in sorted(job.rglob("*")):
                            control.check()
                            if file.is_file() and not file.is_symlink():
                                archive.write(file, file.relative_to(job))
                else:
                    output = completed[0]
                if output.stat().st_size > self.upload_limit:
                    oversized = True
                    update(tr("too_large_status"), final=True)
                    continue
                try:
                    JOB_STAGE.set("wait for upload")
                    update(tr("waiting_upload"))
                    while not self.mtproto_lock.acquire(timeout=0.5):
                        control.check()
                    try:
                        control.check()
                        JOB_STAGE.set("upload to Telegram")
                        asyncio.run(self.deliver(chat_id, output, update, control, identity))
                    finally:
                        self.mtproto_lock.release()
                except TransferCancelled:
                    raise
                except Exception:
                    update(tr("upload_failed"), final=True)
                    raise
                JOB_STAGE.set("show completion")
                remove_progress(tr("sent"))
                return
            control.check()
            JOB_STAGE.set("show download failure")
            if oversized:
                message = tr("too_large", limit=self.upload_limit // 1_000_000)
            elif any(candidate.peer["username"] not in tried for candidate in candidates):
                message = tr("download_failed")
            else:
                message = tr("sources_failed")
            if update:
                update(message, final=True)
            else:
                self.send(chat_id, message)
        except TransferCancelled:
            JOB_STAGE.set("show cancellation")
            if update:
                update(tr("cancelled"), final=True)
            else:
                self.send(chat_id, tr("cancelled"))
        finally:
            self.transfers.pop(chat_id, None)
            shutil.rmtree(work)

    @staticmethod
    def log_download_failure(attempt, error):
        LOG.info("Peer attempt %d failed during %s: %s", attempt, JOB_STAGE.get(), failure_details(error))

    def cancel_transfer(self, chat_id, key):
        control = self.transfers.get(chat_id)
        if control is None or control.key != key or not control.cancel():
            return tr("cancel_unavailable")
        return tr("cancelling")

    def job(self, chat_id, handler, *args):
        stage_token = JOB_STAGE.set("dispatch")
        try:
            handler(chat_id, *args)
        except SoulseekOffline:
            self.send(chat_id, tr("offline"))
        except SoulseekSearchError as error:
            LOG.warning(
                "Job %s failed during %s: %s", handler.__name__, JOB_STAGE.get(), failure_details(error)
            )
            self.send(chat_id, tr("search_failed"))
        except Exception as error:
            LOG.error(
                "Job %s failed during %s: %s", handler.__name__, JOB_STAGE.get(), failure_details(error)
            )
            try:
                self.send(chat_id, tr("job_failed"))
            except requests.RequestException:
                LOG.warning("Couldn't notify Telegram user")
        finally:
            JOB_STAGE.reset(stage_token)

    def bot_info(self):
        for attempt in range(15):
            try:
                return self.updates.json("GET", "/getMe")["result"]
            except requests.RequestException:
                if attempt == 14:
                    raise
                time.sleep(2)
        raise RuntimeError("Telegram startup retries exhausted")

    def run(self):
        self.contact = "https://t.me/" + self.bot_info()["username"]
        LOG.info("Bot revision %s", os.getenv("BUILD_REVISION", "local"))
        LAST_POLL.unlink(missing_ok=True)
        offset = None
        active = {}
        with ThreadPoolExecutor(max_workers=MAX_ACTIVE_CHATS) as pool:
            while True:
                try:
                    self.results.expire()
                    updates = self.updates.json(
                        "GET",
                        "/getUpdates",
                        timeout=40,
                        params={
                            "offset": offset,
                            "timeout": 25,
                            "allowed_updates": '["message","callback_query"]',
                        },
                    )
                    LAST_POLL.touch()
                    for update in updates["result"]:
                        offset = update["update_id"] + 1
                        callback = update.get("callback_query")
                        message = callback.get("message", {}) if callback else update.get("message", {})
                        if not message:
                            continue
                        chat = message.get("chat", {})
                        if chat.get("type") != "private" or not chat.get("id"):
                            continue
                        chat_id = chat["id"]
                        sender = callback.get("from", {}) if callback else message.get("from", {})
                        if sender.get("id") != chat_id:
                            continue
                        device_locale = locale_for(sender.get("language_code"))
                        preferred_locale = self.settings.read(chat_id).locale
                        language.set(device_locale if preferred_locale == "auto" else preferred_locale)
                        active = {key: job for key, job in active.items() if not job.done()}
                        busy = (
                            "busy_chat"
                            if chat_id in active
                            else "busy_bot"
                            if len(active) >= MAX_ACTIVE_CHATS
                            else None
                        )
                        if callback:
                            answer = {"callback_query_id": callback["id"]}
                            data = callback.get("data") or ""
                            if data.startswith("cancel:"):
                                answer["text"] = self.cancel_transfer(chat_id, data.removeprefix("cancel:"))
                                self.updates.json("POST", "/answerCallbackQuery", json=answer)
                                continue
                            if busy:
                                answer["text"] = tr(busy)
                            self.updates.json("POST", "/answerCallbackQuery", json=answer)
                            handler = self.choose
                            args = (data, message["message_id"], device_locale)
                        else:
                            text = message.get("text", "").strip()
                            if not text:
                                continue
                            if busy:
                                self.send(chat_id, tr(busy))
                            handler, args = self.handle, (text,)
                        if not busy:
                            active[chat_id] = pool.submit(
                                copy_context().run, self.job, chat_id, handler, *args
                            )
                except requests.RequestException as error:
                    LOG.warning("Telegram polling failed: %s", type(error).__name__)
                    time.sleep(4)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        Bot().run()
    except (KeyError, ValueError, requests.RequestException) as error:
        LOG.error("Startup failed: %s", type(error).__name__)
        raise SystemExit(1) from None
