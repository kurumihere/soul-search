import logging
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import PureWindowsPath
from urllib.parse import quote

import requests

from .http_client import Client
from .media import source_identity, words

LOG = logging.getLogger("soul-search")


FORMATS = {
    ".flac": 4,
    ".alac": 3,
    ".wav": 3,
    ".ape": 3,
    ".wv": 3,
    ".m4a": 2,
    ".opus": 2,
    ".ogg": 2,
    ".mp3": 1,
    ".aac": 1,
}


ASSETS = {".jpg", ".jpeg", ".png", ".cue", ".log"}
LOSSLESS = {".flac", ".alac", ".wav", ".ape", ".wv"}


@lru_cache(maxsize=16384)
def similar_word(term, candidate):
    return SequenceMatcher(None, term, candidate, autojunk=False).ratio() >= 0.8


def match_quality(terms, path_words):
    exact = set(path_words)
    if exact.issuperset(terms):
        return 3

    joined = {
        "".join(path_words[index : index + length])
        for index in range(len(path_words))
        for length in (2, 3)
        if index + length <= len(path_words)
    }
    variants = exact | joined
    quality = 2
    for index, term in enumerate(terms):
        if (
            term in variants
            or (index > 0 and terms[index - 1] + term in exact)
            or (index + 1 < len(terms) and term + terms[index + 1] in exact)
        ):
            continue
        if len(term) < 4:
            return 0
        if not any(
            abs(len(term) - len(candidate)) <= 2 and similar_word(term, candidate) for candidate in variants
        ):
            return 0
        quality = 1
    return quality


def searchable(terms):
    return any(len(term) >= 2 for term in terms)


def extension(file):
    return PureWindowsPath(file["filename"]).suffix.lower()


def peer_order(peer):
    return (
        bool(peer.get("hasFreeUploadSlot")),
        peer.get("uploadSpeed") or 0,
        -(peer.get("queueLength") or 0),
    )


def audio_quality(file):
    codec = extension(file)
    sample_rate = file.get("sampleRate") or 0
    bitrate = file.get("bitRate") or 0
    if codec in LOSSLESS or (codec == ".m4a" and file.get("bitDepth")):
        return (1, file.get("bitDepth") or 0, sample_rate, FORMATS[codec])
    return (0, bitrate, sample_rate, FORMATS[codec])


@dataclass
class Candidate:
    peer: dict
    path: PureWindowsPath
    file: dict
    album_size: int = 0


def alternate_sources(selected, candidates):
    title, artist = source_identity(selected.path)
    if not artist:
        return [selected]
    identity = tuple("".join(words(part)) for part in (title, artist))
    duration = selected.file.get("length")
    peers = {selected.peer["username"]}
    sources = [selected]
    for candidate in candidates:
        peer = candidate.peer["username"]
        if peer in peers or extension(candidate.file) != extension(selected.file):
            continue
        other_title, other_artist = source_identity(candidate.path)
        if not other_artist or identity != tuple(
            "".join(words(part)) for part in (other_title, other_artist)
        ):
            continue
        other_duration = candidate.file.get("length")
        if not duration or not other_duration:
            if candidate.file["size"] != selected.file["size"]:
                continue
        elif abs(duration - other_duration) > 3:
            continue
        sources.append(candidate)
        peers.add(peer)
        if len(sources) == 4:
            break
    return sources


def source_key(item):
    return item.peer.get("username"), item.path, item.file["size"]


def rank(responses, query, album, normalized=()):
    terms = tuple(dict.fromkeys(words(query)))
    keyword_set = set(terms)
    artist, *requested = re.split(r"\s+(?:-+|[–—])\s+", query, maxsplit=1)
    title_terms = tuple(words(requested[0])) if requested else ()
    artist_words = words(artist) if requested else []

    @lru_cache(maxsize=2500)
    def quality(path):
        return match_quality(terms, words(str(path)))

    matches = []
    for peer in responses:
        folders = {}
        folder_tracks = {}
        for file in peer.get("files") or []:
            if not file.get("filename") or not file.get("size") or extension(file) not in FORMATS:
                continue
            path = PureWindowsPath(file["filename"])
            match_path = path.parent if album else path.with_suffix("")
            if not quality(match_path):
                continue
            item = Candidate(peer, path, file)
            if album:
                key = (path.parent, extension(file))
                tracks = folder_tracks.setdefault(key, set())
                if path in tracks:
                    continue
                tracks.add(path)
                group = folders.get(key)
                total = group.album_size if group else 0
                if group is None or audio_quality(file) > audio_quality(group.file):
                    group = folders[key] = item
                group.album_size = total + file["size"]
            else:
                matches.append(item)
        matches.extend(item for key, item in folders.items() if len(folder_tracks[key]) >= 2)

    def score(item):
        if album:
            title = item.path.parent.name
            performer = item.path.parent.parent.name
            if requested and " - " in title:
                performer, title = title.split(" - ", 1)
        else:
            title, performer = source_identity(item.path)
        exact_artist = bool(artist_words and "".join(artist_words) == "".join(words(performer or "")))
        title_words = words(title)
        title_match = match_quality(title_terms, title_words) if title_terms else 0
        whole_title = "".join(title_terms or terms) == "".join(title_words)
        title_keywords = set(title_words)
        title_hits = len(keyword_set.intersection(title_keywords))
        suffix_hits = next(
            (index for index, term in enumerate(reversed(terms)) if term not in title_keywords), len(terms)
        )
        match_path = item.path.parent if album else item.path.with_suffix("")
        lossless, *specs = audio_quality(item.file)
        preferred = album or source_key(item) not in normalized
        return (
            quality(match_path),
            whole_title,
            exact_artist,
            title_match,
            suffix_hits,
            title_hits,
            lossless,
            preferred,
            *specs,
            *peer_order(item.peer),
        )

    return sorted(matches, key=score, reverse=True)


class SoulseekOffline(Exception):
    pass


class SoulseekSearchError(Exception):
    pass


class TransferCancelled(Exception):
    pass


class TransferControl:
    def __init__(self):
        self.key = uuid.uuid4().hex
        self.cancelled = threading.Event()
        self.lock = threading.Lock()
        self.publishing = False

    def cancel(self):
        with self.lock:
            if self.publishing:
                return False
            self.cancelled.set()
            return True

    def check(self):
        if self.cancelled.is_set():
            raise TransferCancelled()

    def begin_publishing(self):
        with self.lock:
            self.check()
            self.publishing = True


class Soulseek(Client):
    def __init__(self, base, headers=None):
        super().__init__(base, headers)
        # slskd accepts only one batch submission at a time.
        self.enqueue_lock = threading.Lock()
        self.normalized = deque(maxlen=1024)

    def online(self):
        return self.json("GET", "/server")["isLoggedIn"]

    def reconnect(self):
        if self.online():
            return True
        self.json("PUT", "/server")
        for _ in range(10):
            time.sleep(1)
            if self.online():
                return True
        return False

    def search(self, query, album):
        terms = words(query)
        if not searchable(terms):
            return []
        queries = [" ".join(terms)]
        anchors = [term for term in terms if len(term) >= 4]
        if len(terms) > 1 and anchors:
            queries.extend((anchors[0], max(anchors, key=len)))
        elif len(terms) == 1 and len(terms[0]) >= 5:
            suffix_length = max(3, len(terms[0]) // 2)
            queries.append("*" + terms[0][-suffix_length:])
        parts = re.split(r"\s+(?:-+|[–—])\s+", query, maxsplit=1)
        artist_terms, title_terms = map(words, parts) if len(parts) == 2 and not album else ([], [])
        title_query = " ".join(title_terms)
        if title_terms:
            if len(artist_terms) == 1 and len(artist_terms[0]) >= 6:
                artist = artist_terms[0]
                suffix = artist[-(len(artist) // 2) :]
                queries.insert(1, " ".join(["*" + suffix, *title_terms]))
            if searchable(title_terms):
                queries.append(title_query)
        peers = {}
        results = []
        attempted = set()
        expanded_artist = False
        while queries:
            variant = queries.pop(0)
            if variant in attempted:
                continue
            attempted.add(variant)
            try:
                responses = self.search_responses(variant)
            except requests.RequestException, SoulseekOffline, SoulseekSearchError:
                if not results:
                    raise
                LOG.info("Returning results collected before a Soulseek search failed")
                break
            for peer in responses:
                entry = peers.setdefault(peer["username"], {**peer, "files": {}})
                for file in peer.get("files") or []:
                    entry["files"][file["filename"]] = file
            responses = [{**peer, "files": peer["files"].values()} for peer in peers.values()]
            results = rank(responses, query, album, set(self.normalized))
            if len({item.peer["username"] for item in results}) >= 3:
                break
            if results and len(title_terms) > 1:
                # Once we have a match, look for more copies by title instead of querying a broad single word.
                queries = [pending for pending in queries if " " in pending]
            if len(artist_terms) == 1 and not expanded_artist:
                for item in results:
                    _, artist = source_identity(item.path)
                    expanded = words(artist or "")
                    if len(expanded) > 1 and "".join(expanded) == artist_terms[0]:
                        queries.insert(0, " ".join(expanded + title_terms))
                        expanded_artist = True
                        break
        return results

    def search_responses(self, query):
        if not self.online():
            raise SoulseekOffline()
        try:
            data = self.json(
                "POST",
                "/searches",
                json={"searchText": query, "searchTimeout": 12000, "responseLimit": 100, "fileLimit": 2500},
            )
        except requests.HTTPError as error:
            if error.response is not None and error.response.status_code == 409 and not self.online():
                raise SoulseekOffline() from error
            raise
        route = f"/searches/{data['id']}"
        try:
            state = data
            for seconds, stop_on_timeout in ((30, True), (8, False)):
                deadline = time.monotonic() + seconds
                while not state.get("endedAt") and time.monotonic() < deadline:
                    time.sleep(1)
                    state = self.json("GET", route)
                if state.get("endedAt"):
                    break
                if stop_on_timeout and not state.get("isComplete"):
                    self.json("PUT", route)
            if not state.get("endedAt"):
                raise SoulseekSearchError("Search results were not finalized")
            if not self.online():
                raise SoulseekOffline()
            if "Errored" in state.get("state", ""):
                raise SoulseekSearchError("slskd reported a search error")
            return self.json("GET", f"{route}/responses", timeout=60)
        finally:
            try:
                self.json("DELETE", route)
            except requests.RequestException:
                LOG.warning("Could not remove search")

    def directory(self, item, timeout=30):
        user = quote(item.peer["username"], safe="")
        folder = item.path.parent
        entries = self.json(
            "POST", f"/users/{user}/directory", json={"directory": str(folder)}, timeout=timeout
        )
        files = []
        for entry in entries:
            for file in entry.get("files") or []:
                name = PureWindowsPath(file["filename"])
                if not name.parent.name:
                    file = {**file, "filename": str(folder / name)}
                if PureWindowsPath(file["filename"]).parent == folder:
                    files.append(file)
        return files

    def selection(self, item, album, codec="all"):
        if not album:
            return [item.file]
        files = [
            file for file in self.directory(item) if extension(file) in FORMATS or extension(file) in ASSETS
        ]
        if codec != "all":
            files = [file for file in files if extension(file) in ASSETS or extension(file)[1:] == codec]
        if sum(extension(file) in FORMATS for file in files) < 2:
            raise ValueError("Folder does not contain an album")
        return files

    def download(self, item, files, job, idle_timeout=150, progress=None, control=None):
        if control:
            control.check()
        batch_id = job.name
        destination = f"{job.parent.name}/{job.name}"
        payload = {
            "id": batch_id,
            "username": item.peer["username"],
            "files": [{"filename": f["filename"], "size": f["size"]} for f in files],
            "options": {"destination": destination},
        }
        user = quote(item.peer["username"], safe="")
        route = f"/transfers/downloads/batches/{batch_id}"
        transfers = []
        try:
            while not self.enqueue_lock.acquire(timeout=0.25):
                if control:
                    control.check()
            try:
                if control:
                    control.check()
                try:
                    new_batch = self.json("POST", "/transfers/downloads/batches", timeout=35, json=payload)
                except requests.ReadTimeout as error:
                    try:
                        new_batch = {"batch": self.json("GET", route, timeout=5)}
                    except requests.RequestException:
                        raise error from None
            finally:
                self.enqueue_lock.release()
            transfers = (new_batch.get("batch") or {}).get("transfers") or []
            if new_batch.get("failures"):
                raise ValueError("slskd could not enqueue all files in the batch")
            deadline = time.monotonic() + idle_timeout
            last_bytes = 0
            while time.monotonic() < deadline:
                if control:
                    control.check()
                transfers = self.json("GET", route).get("transfers") or []
                if any(t.get("endedAt") and "Succeeded" not in t["state"] for t in transfers):
                    states = ", ".join(sorted({t["state"] for t in transfers if t.get("endedAt")}))
                    raise ValueError(f"Soulseek transfer ended with state {states}")
                if len(transfers) == len(files) and all("Succeeded" in t["state"] for t in transfers):
                    # slskd records success before moving the files into the download directory.
                    expected = sum(t["bytesTransferred"] for t in transfers)
                    for _ in range(40):
                        if control:
                            control.check()
                        completed = [
                            file for file in job.rglob("*") if file.is_file() and not file.is_symlink()
                        ]
                        if (
                            len(completed) == len(files)
                            and sum(f.stat().st_size for f in completed) == expected
                        ):
                            return completed
                        if control:
                            control.cancelled.wait(0.25)
                        else:
                            time.sleep(0.25)
                    raise ValueError("slskd reported success but the downloaded files were not ready")
                received = sum(t.get("bytesTransferred") or 0 for t in transfers)
                if progress:
                    progress(received)
                if received > last_bytes:
                    deadline = time.monotonic() + idle_timeout
                    last_bytes = received
                if control:
                    control.cancelled.wait(2)
                    control.check()
                else:
                    time.sleep(2)
            raise ValueError("Peer transfer timed out")
        finally:
            for transfer in transfers:
                cancelling = control and control.cancelled.is_set()
                if not transfer.get("endedAt") or (cancelling and "Succeeded" not in transfer["state"]):
                    try:
                        self.json("DELETE", f"/transfers/downloads/{user}/{transfer['id']}")
                    except requests.RequestException:
                        LOG.warning("Could not cancel transfer")
