import logging
import re
import unicodedata
from io import BytesIO
from pathlib import PureWindowsPath

import requests
from mutagen import File as audio_file, MutagenError
from mutagen.flac import FLAC, Picture
from PIL import Image, ImageOps

from .http_client import Client
from .messages import translate as tr

LOG = logging.getLogger("soul-search")


COVER_LIMIT = 10_000_000


def words(value):
    normalized = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return re.findall(r"[^\W_]+", normalized)


def display_title(value):
    return re.sub(r"-{2,}|[–—]", "-", value)


def track_title(value):
    value = display_title(value).strip()
    title = re.sub(r"^(?:(?:\d{1,2}-\d{1,3}|0\d{1,2})(?:\s*[-._:]\s*|\s+)|\d{1,3}\s*[-._:]\s*)",
                   "", value)
    return title.strip() or value


def track_identity(path):
    title = track_title(path.stem)
    segments = [part.strip() for part in display_title(title).split(" - ") if part.strip()]
    folders = [display_title(part).strip() for part in path.parent.parts
               if part and not part.startswith("@@") and part != path.anchor]
    folders = [part for part in folders
               if not re.match(r"^(?:music(?:share| library)?|audio|downloads|shares?|flac|mp3|cd\s*\d+|disc\s*\d+)\b",
                               part, re.IGNORECASE)]
    if len(segments) >= 2:
        artist = segments[0]
        # Artist - Album - 02 - Track is common in ripped collections.
        index = 1
        if len(segments) >= 4 and segments[-2].isdigit():
            index = len(segments) - 1
        return " - ".join(segments[index:]), artist
    if folders:
        release = folders[-1].split(" - ", 1)
        if len(release) == 2 and not re.fullmatch(r"(?:19|20)\d\d", release[0]):
            return title, release[0]
        if len(folders) >= 2:
            return title, folders[-2]
        if not re.search(r"\b(?:19|20)\d\d\b", folders[0]):
            return title, folders[0]
    return title, None


def audio_specs(file):
    details = []
    if depth := file.get("bitDepth"):
        details.append(tr("bit_depth", value=depth))
    if rate := file.get("sampleRate"):
        frequency = f"{rate / 1000:g}"
        details.append(tr("sample_rate", value=frequency))
    if bitrate := file.get("bitRate"):
        details.append(tr("bit_rate", value=bitrate))
    return details


def cover_priority(name):
    path = PureWindowsPath(str(name))
    if path.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
        return 0
    title = words(path.stem)
    if any(part in title for part in ("back", "rear", "booklet", "disc", "tray", "obi")):
        return 0
    return 3 if any(part in title for part in ("cover", "front", "folder", "artwork")) else 1


def nearby_cover(files):
    images = sorted((file for file in files if cover_priority(file)),
                    key=lambda file: (-cover_priority(file), file.name.casefold()))
    for file in images:
        with file.open("rb") as stream:
            data = stream.read(COVER_LIMIT + 1)
        if len(data) > COVER_LIMIT:
            continue
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg", data
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png", data
    return None


def lookup_cover(track, contact):
    album = (track.get("album") or [""])[0]
    artist = (track.get("albumartist") or track.get("artist") or [""])[0]
    if not artist or not album:
        return None
    agent = {"User-Agent": f"SoulSearch/0.1 ({contact})"}
    mb = Client("https://musicbrainz.org/ws/2", agent)
    album_query, artist_query = (value.replace("\\", "\\\\").replace('"', '\\"')
                                 for value in (album, artist))
    groups = mb.json("GET", "/release-group", params={"fmt": "json", "limit": 10,
        "query": f'releasegroup:"{album_query}" AND artist:"{artist_query}"'})["release-groups"]
    exact = [g for g in groups if words(g["title"]) == words(album) and
             any(words(a.get("name", "")) == words(artist) for a in g.get("artist-credit", []))]
    if len(exact) != 1:
        return None
    cover_api = Client("https://coverartarchive.org", headers=agent)
    with cover_api.session.get(f"{cover_api.base}/release-group/{exact[0]['id']}/front-500",
                               stream=True, timeout=12) as cover:
        cover.raise_for_status()
        mime = cover.headers.get("Content-Type", "").split(";")[0]
        if mime in {"image/jpeg", "image/png"}:
            data = cover.raw.read(COVER_LIMIT + 1, decode_content=True)
            if data and len(data) <= COVER_LIMIT:
                return mime, data
    return None


def artwork(files, folder, contact, fetch_neighbor=None):
    tracks = []
    for file in files:
        if file.suffix.lower() == ".flac":
            try:
                tracks.append(FLAC(file))
            except (OSError, MutagenError):
                LOG.info("Unable to read FLAC tags")
    missing = [track for track in tracks if not any(pic.type == 3 for pic in track.pictures)]
    if not missing:
        return bool(tracks)
    try:
        local_cover = nearby_cover(files)
        cover = local_cover
        if not cover and fetch_neighbor:
            cover = fetch_neighbor()
        if not cover:
            cover = next(((pic.mime, pic.data) for track in tracks for pic in track.pictures
                          if pic.type == 3 and pic.mime in {"image/jpeg", "image/png"} and pic.data), None)
        if not cover:
            cover = lookup_cover(missing[0], contact)
        if not cover:
            return False
        mime, data = cover
        for track in missing:
            picture = Picture()
            picture.type, picture.mime, picture.data = 3, mime, data
            track.add_picture(picture)
            track.save()
        if folder and not local_cover:
            name = "cover.jpg" if mime == "image/jpeg" else "cover.png"
            if not (folder / name).exists():
                (folder / name).write_bytes(data)
        return True
    except (requests.RequestException, OSError, MutagenError, KeyError, ValueError):
        LOG.info("Artwork lookup or tagging was unavailable")
        return False


def safe_title(title):
    return re.sub(r"[^\w .()-]", "_", title).strip(". ")[:90] or "Soulseek"


def flac_thumbnail(path):
    if path.suffix.lower() != ".flac":
        return None
    try:
        for picture in FLAC(path).pictures:
            if picture.type != 3 or not picture.data:
                continue
            with Image.open(BytesIO(picture.data)) as image:
                image.thumbnail((320, 320))
                preview = BytesIO()
                ImageOps.exif_transpose(image).convert("RGB").save(preview, "JPEG", quality=85)
            if preview.tell() < 200_000:
                return ("cover.jpg", preview.getvalue(), "image/jpeg")
    except (OSError, MutagenError, Image.DecompressionBombError):
        LOG.info("Unable to create Telegram preview from FLAC artwork")
    return None


def audio_metadata(path, identity=None):
    title, artist = identity or track_identity(PureWindowsPath(path.name))
    fields = {"title": title[:256], "specs": []}
    if artist:
        fields["performer"] = artist[:256]
    try:
        track = audio_file(path, easy=True)
        if track is not None:
            fields["duration"] = round(track.info.length)
            fields["specs"] = audio_specs({
                "bitDepth": getattr(track.info, "bits_per_sample", None),
                "sampleRate": getattr(track.info, "sample_rate", None),
                "bitRate": round((getattr(track.info, "bitrate", None) or 0) / 1000),
            })
            for values, field in ((track.get("title"), "title"),
                                  (track.get("artist") or track.get("albumartist"), "performer")):
                if values:
                    value = " / ".join(values).strip()
                    if value:
                        fields[field] = display_title(value)[:256]
    except (OSError, MutagenError):
        LOG.info("Unable to read audio metadata")
    return fields
