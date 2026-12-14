import logging
import re
import time
import unicodedata
from base64 import b64decode, b64encode
from io import BytesIO
from pathlib import PureWindowsPath

import requests
from mutagen import File as audio_file, MutagenError
from mutagen.aac import AAC
from mutagen.apev2 import APEBinaryValue, APEv2, APEv2File
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, ID3FileType
from mutagen.mp4 import MP4, MP4Cover
from mutagen.ogg import OggFileType
from mutagen.wave import WAVE
from PIL import Image, ImageOps

from .http_client import Client
from .messages import translate as tr

LOG = logging.getLogger("soul-search")


COVER_LIMIT = 10_000_000
COVER_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png"}
TAG_ERRORS = (OSError, MutagenError, ValueError)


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


def artist_folders(path):
    folders = [display_title(part).strip() for part in path.parent.parts
               if part and not part.startswith("@@") and part != path.anchor]
    folders = [part for part in folders
               if not re.match(r"^(?:music(?:share| library)?|audio|downloads|shares?|flac|mp3|cd\s*\d+|disc\s*\d+)\b",
                               part, re.IGNORECASE)]
    return folders


def source_identity(path):
    return parse_identity(track_title(path.stem), artist_folders(path))


def parse_identity(title, folders):
    segments = [part.strip() for part in title.split(" - ") if part.strip()]
    if len(segments) >= 2:
        artist = segments[0]
        # Artist - Album - 02 - Track is common in ripped collections.
        index = 1
        if len(segments) >= 4 and segments[-2].isdigit():
            index = len(segments) - 1
        return " - ".join(segments[index:]), artist
    return title, folder_artist(folders)


def folder_artist(folders):
    if folders:
        release = folders[-1].split(" - ", 1)
        if len(release) == 2 and not re.fullmatch(r"(?:19|20)\d\d", release[0]):
            return release[0]
        if len(folders) >= 2:
            return folders[-2]
        if not re.search(r"\b(?:19|20)\d\d\b", folders[0]):
            return folders[0]
    return None


def clean_name(value):
    return " ".join(display_title(value).replace("_", " ").split())


def artist_name(value):
    name = clean_name(value)
    return re.sub(r"^\[([^\[\]]+)\]$", r"\1", name).strip()


def split_credit(value):
    # A numbered filename can place the performer before the track title.
    name = clean_name(value)
    numbered = re.sub(r"^(?:\(\d{1,3}\)|\[\d{1,3}\])\s*[-.:]?\s*", "", name)
    title = track_title(numbered) if numbered == name else numbered
    credit = re.fullmatch(r"\[([^\[\]]+)\]\s+(.+)", title)
    if credit and title != name:
        return credit[2], credit[1].strip()
    return title or name, None


def track_identity(path, *, for_cover=False):
    title, credit = split_credit(path.stem)
    folders = [clean_name(part) for part in artist_folders(path)]
    if credit:
        # Keep directory credits separate from the performer for album lookups.
        artist = artist_name(folder_artist(folders) or "")
        lone_album = len(folders) == 1 and not folders[0].startswith("[") and " - " not in folders[0]
        if not artist or artist.casefold() == "tlmc" or lone_album:
            artist = credit
        elif not for_cover and words(credit) != words(artist):
            artist = f"{artist} / {credit}"
    else:
        title, artist = parse_identity(title, folders)
        artist = artist_name(artist or "")
        if artist.casefold() == "tlmc":
            artist = ""
    return title, artist or None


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
        try:
            with file.open("rb") as stream:
                cover = image_cover(stream.read(COVER_LIMIT + 1))
            if cover:
                return cover
        except OSError:
            LOG.info("Unable to read a downloaded cover")
    return None


def image_cover(data):
    if not data or len(data) > COVER_LIMIT:
        return None
    try:
        with Image.open(BytesIO(data), formats=list(COVER_FORMATS)) as image:
            mime = COVER_FORMATS[image.format]
            image.verify()
        return mime, data
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        return None


def cover_releases(mb, album, artist, title):
    def search(resource, query, limit):
        params = {"query": query, "fmt": "json", "limit": limit}
        for delay in (2, 4):
            try:
                return mb.json("GET", resource, params=params)
            except requests.HTTPError as error:
                if error.response is None or error.response.status_code != 503:
                    raise
                time.sleep(delay)
        return mb.json("GET", resource, params=params)

    def quoted(value):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def matches(entry, name):
        return words(entry["title"]) == words(name) and any(
            words(credit.get("name", "")) == words(artist) for credit in entry.get("artist-credit", []))

    if album:
        query = f"releasegroup:{quoted(album)} AND artist:{quoted(artist)}"
        groups = search("/release-group", query, 10)["release-groups"]
        exact = [group for group in groups if matches(group, album)]
        if len(exact) == 1:
            yield "release-group", exact[0]["id"]
    elif title:
        query = f"recording:{quoted(title)} AND artistname:{quoted(artist)} AND status:official"
        recordings = search("/recording", query, 25)["recordings"]
        releases = [release for recording in recordings if matches(recording, title)
                    for release in recording.get("releases", [])
                    if release.get("status", "Official") == "Official"
                    and not release.get("release-group", {}).get("secondary-types")]
        for release in sorted(releases, key=lambda entry: entry.get("date") or "9999"):
            group = release.get("release-group", {})
            yield ("release-group", group["id"]) if group.get("id") else ("release", release["id"])


def download_cover(client, url):
    with client.session.get(url, stream=True, timeout=12) as response:
        if response.status_code == 404:
            return None
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_content(chunk_size=65536):
            data.extend(chunk)
            if len(data) > COVER_LIMIT:
                return None
        return image_cover(bytes(data))


def vocadb_cover(album, artist, title, headers):
    api = Client("https://vocadb.net/api", headers=headers)
    songs = api.json("GET", "/songs", params={
        "query": title, "nameMatchMode": "Exact", "fields": "Names,Artists,Albums", "maxEntries": 10,
    }, timeout=8)["items"]
    title_words, artist_words, album_words = words(title), words(artist), words(album)

    def has_artist(song):
        for credit in song.get("artists") or []:
            entry = credit.get("artist") or {}
            names = [credit.get("name") or "", entry.get("name") or "",
                     *((entry.get("additionalNames") or "").split(","))]
            if any(words(name) == artist_words for name in names):
                return True
        return False

    albums = {}
    for song in songs:
        names = [song["name"], *(name["value"] for name in song.get("names") or [])]
        if any(words(name) == title_words for name in names) and has_artist(song):
            for entry in song.get("albums") or []:
                albums[entry["id"]] = entry
    same_title = [entry for entry in albums.values() if words(entry["name"]) == album_words]
    candidates = same_title or list(albums.values())
    if len(candidates) != 1:
        return None
    identifier = candidates[0]["id"]
    release = api.json("GET", f"/albums/{identifier}", params={"fields": "MainPicture"}, timeout=8)
    url = (release.get("mainPicture") or {}).get("urlThumb") or ""
    if url.startswith("https://static.vocadb.net/img/Album/"):
        return download_cover(api, url)
    return None


def itunes_match(api, album, artist, title, duration=None):
    results = api.json("GET", "/search", params={
        "term": f"{artist} {title}", "entity": "song", "limit": 10,
    }, timeout=8)["results"]
    albums = {}
    for song in results:
        if (words(song.get("artistName", "")) != words(artist)
                or words(song.get("trackName", "")) != words(title)
                or (album and words(song.get("collectionName", "")) != words(album))):
            continue
        if duration is not None:
            millis = song.get("trackTimeMillis")
            if not isinstance(millis, int) or abs(millis - duration * 1000) > 2000:
                continue
        if song.get("collectionId"):
            key = song["collectionId"]
            if duration is not None:
                key = (key, song.get("discNumber"), song.get("trackNumber"))
            albums[key] = song
    if len(albums) != 1:
        return None
    return next(iter(albums.values()))


def itunes_cover(album, artist, title, headers):
    api = Client("https://itunes.apple.com", headers=headers)
    if song := itunes_match(api, album, artist, title):
        return itunes_picture(api, song)


def itunes_picture(api, song):
    url = song.get("artworkUrl100") or ""
    if re.fullmatch(r"https://is[0-9]+-ssl\.mzstatic\.com/image/thumb/.+/100x100bb\.jpg", url):
        return download_cover(api, url.removesuffix("100x100bb.jpg") + "500x500bb.jpg")
    return None


def lookup_cover(album, artist, title, contact):
    if not artist or not (album or title):
        return None
    agent = {"User-Agent": f"SoulSearch/0.1 ({contact})"}
    mb = Client("https://musicbrainz.org/ws/2", headers=agent)
    archive = Client("https://coverartarchive.org", headers=agent)
    try:
        releases = dict.fromkeys(cover_releases(mb, album, artist, title))
        for kind, identifier in list(releases)[:3]:
            if cover := download_cover(archive, f"{archive.base}/{kind}/{identifier}/front-500"):
                return cover
    except (requests.RequestException, KeyError):
        LOG.info("MusicBrainz or Cover Art Archive was unavailable")
    if title:
        try:
            if cover := vocadb_cover(album, artist, title, agent):
                return cover
        except (requests.RequestException, KeyError):
            LOG.info("VocaDB was unavailable")
        return itunes_cover(album, artist, title, agent)
    return None


def cover_track(path):
    options = [AAC, MP4] if path.suffix.lower() == ".aac" else None
    track = audio_file(path, options=options)
    if isinstance(track, AAC):
        # Raw AAC can carry ID3 tags before the ADTS frames.
        ape = APEv2File(path)
        return ape if ape.tags is not None else ID3FileType(path)
    if isinstance(track, (FLAC, ID3FileType, WAVE, MP4, OggFileType, APEv2File)):
        return track
    return None


def front_pictures(track):
    tags = track.tags
    if isinstance(track, FLAC):
        yield from (picture.data for picture in track.pictures if picture.type == 3 and picture.data)
    elif isinstance(tags, ID3):
        yield from (picture.data for picture in tags.getall("APIC") if picture.type == 3 and picture.data)
    elif isinstance(track, MP4):
        yield from (data for data in track.get("covr", []) if data)
    elif isinstance(tags, APEv2):
        picture = tags.get("Cover Art (Front)")
        if isinstance(picture, APEBinaryValue):
            _, _, data = bytes(picture).partition(b"\0")
            if data:
                yield data
    elif isinstance(track, OggFileType):
        for encoded in track.get("metadata_block_picture", []):
            try:
                picture = Picture(b64decode(encoded))
            except TAG_ERRORS:
                continue
            if picture.type == 3 and picture.data:
                yield picture.data
        for encoded in track.get("coverart", []):
            try:
                if data := b64decode(encoded):
                    yield data
            except ValueError:
                continue


def embed_cover(track, mime, data):
    picture = Picture()
    picture.type, picture.mime, picture.data = 3, mime, data
    if isinstance(track, FLAC):
        track.add_picture(picture)
    else:
        if track.tags is None:
            track.add_tags()
        if isinstance(track.tags, ID3):
            # APIC frames are keyed by description, so preserve frames for other artwork.
            description = "Cover"
            while "APIC:" + description in track.tags:
                description += " "
            track.tags.add(APIC(mime=mime, type=3, desc=description, data=data))
        elif isinstance(track, MP4):
            image_format = MP4Cover.FORMAT_JPEG if mime == "image/jpeg" else MP4Cover.FORMAT_PNG
            track["covr"] = [MP4Cover(data, imageformat=image_format)]
        elif isinstance(track.tags, APEv2):
            name = b"cover.jpg" if mime == "image/jpeg" else b"cover.png"
            track["Cover Art (Front)"] = name + b"\0" + data
        elif isinstance(track, OggFileType):
            track["metadata_block_picture"] = [*track.get("metadata_block_picture", []),
                                               b64encode(picture.write()).decode("ascii")]
    track.save()


def cover_identity(track, remote_path, album_download):
    def tag(vorbis, id3, mp4):
        if isinstance(track.tags, ID3):
            frames = track.tags.getall(id3)
            return str(frames[0]).strip() if frames else ""
        if isinstance(track.tags, APEv2):
            return str(track.get(vorbis, "")).strip()
        values = track.get(mp4 if isinstance(track, MP4) else vorbis, [])
        return values[0].strip() if values else ""

    title, artist = track_identity(remote_path, for_cover=True)
    album = tag("album", "TALB", "\u00a9alb")
    for value in (tag("albumartist", "TPE2", "aART"), tag("artist", "TPE1", "\u00a9ART")):
        if value and artist_name(value).casefold() != "tlmc":
            artist = value
            break
    if not album and album_download:
        album = remote_path.parent.name
        prefix, separator, name = album.partition(" - ")
        if separator and words(prefix) == words(artist or ""):
            album = name
    tagged_title = tag("title", "TIT2", "\u00a9nam")
    return clean_name(album), artist_name(artist or ""), split_credit(tagged_title)[0] or title


def repair_flac(track, contact, needs_cover):
    identifiers = ("musicbrainz_albumid", "catalog number", "catalognumber", "barcode")
    if not track.tags or any(key in track.tags for key in identifiers):
        return None
    artist = track.get("artist", [""])[0]
    title = track.get("title", [""])[0]
    album = track.get("album", [""])[0]
    if not words(artist) or not words(title) or (album and words(album) != words(artist)):
        return None
    # A dated or numbered release may genuinely be self-titled.
    if album and any(track.get(key) for key in ("date", "year", "tracktotal", "totaltracks", "discnumber")):
        return None
    if words(track.get("albumartist", [artist])[0]) != words(artist):
        return None
    api = Client("https://itunes.apple.com", headers={"User-Agent": f"SoulSearch/0.1 ({contact})"})
    song = itunes_match(api, "", artist, title, track.info.length)
    if not song or not song.get("collectionName") or not song.get("trackNumber"):
        return None
    if words(album) != words(song["collectionName"]):
        track["album"] = song["collectionName"]
        track["tracknumber"] = str(song["trackNumber"])
    for key, value in (("albumartist", artist), ("date", (song.get("releaseDate") or "")[:10]),
                       ("genre", song.get("primaryGenreName")), ("tracknumber", song["trackNumber"])):
        if value and not track.get(key):
            track[key] = str(value)
    track.save()
    if needs_cover:
        return itunes_picture(api, song)


def artwork(files, folder, contact, remote_path, fetch_neighbor=None, on_normalized=None):
    tracks = {}
    missing = []
    embedded = None
    for file in files:
        if file.suffix.lower() in {".jpg", ".jpeg", ".png", ".cue", ".log"}:
            continue
        try:
            track = cover_track(file)
            if track is None:
                continue
            tracks[file] = track
            pictures = list(front_pictures(track))
            if not pictures:
                missing.append(track)
            elif embedded is None and folder:
                embedded = next((cover for data in pictures if (cover := image_cover(data))), None)
        except TAG_ERRORS:
            LOG.info("Unable to read artwork tags")
    matched_cover = None
    if not folder and len(tracks) == 1:
        track = next(iter(tracks.values()))
        if isinstance(track, FLAC):
            try:
                if on_normalized and track.get("normalized"):
                    on_normalized()
                matched_cover = repair_flac(track, contact, bool(missing))
            except (requests.RequestException, KeyError, *TAG_ERRORS):
                LOG.info("Unable to complete FLAC metadata")
    if not missing:
        return

    local_cover = nearby_cover(files)
    cover = local_cover or embedded or matched_cover
    try:
        if not cover and fetch_neighbor:
            cover = fetch_neighbor()
        if not cover:
            identities = [cover_identity(track, remote_path.parent / file.name if folder else remote_path, bool(folder))
                          for file, track in tracks.items()]
            identity = next((entry for entry in identities if entry[0] and entry[1]), None)
            identity = identity or next((entry for entry in identities if entry[1]), None)
            if identity:
                album, artist, title = identity
                if not folder and words(album) == words(artist):
                    album = ""
                cover = lookup_cover(album, artist, title, contact)
    except (requests.RequestException, KeyError, *TAG_ERRORS):
        LOG.info("Artwork lookup was unavailable")
    if not cover:
        return
    mime, data = cover
    for track in missing:
        try:
            embed_cover(track, mime, data)
        except TAG_ERRORS:
            LOG.info("Unable to embed artwork")
    if folder and not local_cover:
        name = "cover.jpg" if mime == "image/jpeg" else "cover.png"
        try:
            with (folder / name).open("xb") as stream:
                stream.write(data)
        except OSError:
            LOG.info("Unable to save a separate album cover")


def safe_title(title):
    return re.sub(r"[^\w .()-]", "_", title).strip(". ")[:90] or "Soulseek"


def audio_thumbnail(path):
    try:
        track = cover_track(path)
        if track is not None:
            for data in front_pictures(track):
                with Image.open(BytesIO(data)) as image:
                    image.thumbnail((320, 320))
                    preview = BytesIO()
                    ImageOps.exif_transpose(image).convert("RGB").save(preview, "JPEG", quality=85)
                if preview.tell() < 200_000:
                    preview.seek(0)
                    preview.name = "cover.jpg"
                    return preview
    except (*TAG_ERRORS, Image.DecompressionBombError):
        LOG.info("Unable to create a Telegram preview from embedded artwork")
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
                        name = split_credit(value)[0] if field == "title" else artist_name(value)
                        if name and (field == "title" or name.casefold() != "tlmc"):
                            fields[field] = name[:256]
    except (OSError, MutagenError):
        LOG.info("Unable to read audio metadata")
    return fields
