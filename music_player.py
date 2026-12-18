"""Serve the Music.Player browser app and expose a read-only local media library."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import mimetypes
import os
import queue
import re
import secrets
import hmac
import ssl
import tempfile
import sys
from functools import lru_cache, partial
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit
from urllib.request import Request, urlopen
import webbrowser

SUPPORTED_MEDIA = {
    ".aac",
    ".aif",
    ".aiff",
    ".flac",
    ".m4a",
    ".mka",
    ".mkv",
    ".mov",
    ".mp3",
    ".mp4",
    ".oga",
    ".ogg",
    ".opus",
    ".wav",
    ".webm",
    ".wma",
}
MAX_UPLOAD_BYTES = 500 * 1024 * 1024
MAX_LYRICS_BYTES = 512 * 1024
MAX_ARTWORK_BYTES = 5 * 1024 * 1024
MAX_RADIO_RESPONSE_BYTES = 2 * 1024 * 1024
RADIO_DIRECTORY_HOSTS = (
    "de1.api.radio-browser.info",
    "nl1.api.radio-browser.info",
    "at1.api.radio-browser.info",
)
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}
WATCHED_SOURCE_EXTENSIONS = {".css", ".html", ".js", ".json", ".md", ".py", ".toml", ".yaml", ".yml"}
IGNORED_SOURCE_DIRECTORIES = {".git", ".venv", "__pycache__", "build", "dist", "node_modules", "venv"}


def source_revision(root: Path) -> str:
    digest = hashlib.sha256()
    root = root.resolve()
    for directory, subdirectories, filenames in os.walk(root, followlinks=False):
        subdirectories[:] = sorted(
            name for name in subdirectories
            if name not in IGNORED_SOURCE_DIRECTORIES and not (Path(directory) / name).is_symlink()
        )
        for filename in sorted(filenames):
            path = Path(directory) / filename
            if path.suffix.lower() not in WATCHED_SOURCE_EXTENSIONS or path.is_symlink():
                continue
            try:
                stat = path.stat()
                relative_path = path.relative_to(root).as_posix()
            except OSError:
                continue
            digest.update(f"{relative_path}\0{stat.st_mtime_ns}\0{stat.st_size}\n".encode("utf-8"))
    return digest.hexdigest()


def user_music_root() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "MusicPlayer" / "music"


def share_store_path() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "MusicPlayer" / "shares.json"


def safe_upload_filename(value: str) -> str:
    basename = value.replace("\\", "/").rsplit("/", 1)[-1].strip()
    suffix = Path(basename).suffix.lower()
    if suffix not in SUPPORTED_MEDIA:
        raise ValueError("Choose a supported audio or video format")

    stem = Path(basename).stem
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).strip(" .")
    if not stem:
        stem = "untitled"
    if stem.upper() in WINDOWS_RESERVED_NAMES:
        stem = f"_{stem}"
    stem = stem[:160].rstrip(" .") or "untitled"
    return f"{stem}{suffix}"


def tls_context() -> ssl.SSLContext:
    try:
        certificate_bundle = importlib.import_module("certifi").where()
    except ImportError:
        pass
    else:
        return ssl.create_default_context(cafile=certificate_bundle)
    return ssl.create_default_context()


def read_embedded_artwork(path: Path) -> tuple[bytes, str] | None:
    try:
        mutagen = importlib.import_module("mutagen")
        audio_file = mutagen.File(str(path), easy=False)
    except Exception:
        return None
    if audio_file is None:
        return None

    candidates = []
    tags = getattr(audio_file, "tags", None)
    if tags:
        getall = getattr(tags, "getall", None)
        if callable(getall):
            try:
                candidates.extend((frame.data, frame.mime) for frame in getall("APIC"))
            except Exception:
                pass
        try:
            candidates.extend((bytes(image), None) for image in tags.get("covr", []))
        except (TypeError, ValueError):
            pass
        try:
            candidates.extend((picture.data, picture.mime) for picture in audio_file.pictures)
        except (AttributeError, TypeError):
            pass
        try:
            picture_type = importlib.import_module("mutagen.flac").Picture
            encoded_pictures = tags.get("metadata_block_picture", [])
            if isinstance(encoded_pictures, str):
                encoded_pictures = [encoded_pictures]
            for encoded in encoded_pictures:
                picture = picture_type(importlib.import_module("base64").b64decode(encoded, validate=True))
                candidates.append((picture.data, picture.mime))
        except Exception:
            pass

    for data, declared_type in candidates:
        if not isinstance(data, bytes) or not data or len(data) > MAX_ARTWORK_BYTES:
            continue
        if data.startswith(b"\xff\xd8\xff"):
            return data, "image/jpeg"
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return data, "image/png"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return data, "image/gif"
        if declared_type in {"image/jpeg", "image/png", "image/gif", "image/webp"} and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return data, "image/webp"
    return None

def application_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def bundled_root() -> Path:
    return Path(getattr(sys, "_MEIPASS", application_root()))


def media_roots(root: Path) -> list[Path]:
    candidates = [root / "music", root / "Music", root]
    results: list[Path] = []
    for candidate in candidates:
        if candidate.is_dir():
            resolved = candidate.resolve()
            if resolved not in results:
                results.append(resolved)
    return results


def media_id(root_index: int, relative_path: Path) -> str:
    return f"{root_index}|{relative_path.as_posix()}"


@lru_cache(maxsize=4096)
def cached_track_metadata(path: str, modified_ns: int, size: int) -> dict:
    del modified_ns, size
    try:
        mutagen = importlib.import_module("mutagen")
        audio_file = mutagen.File(path, easy=True)
    except Exception:
        return {}
    if audio_file is None:
        return {}

    tags = getattr(audio_file, "tags", None) or {}

    def tag_text(name: str) -> str:
        value = tags.get(name)
        if isinstance(value, (list, tuple)):
            value = value[0] if value else None
        return str(value).strip() if value is not None else ""

    metadata = {
        key: tag_text(key)
        for key in ("title", "artist", "album", "albumartist", "genre", "date")
    }
    if metadata["date"]:
        metadata["year"] = metadata["date"][:4]
    metadata["replaygainGain"] = ""
    gain = tag_text("replaygain_track_gain")
    match = re.fullmatch(r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*dB\s*", gain, re.IGNORECASE)
    if match:
        metadata["replaygainGain"] = match.group(1)
    try:
        duration = float(audio_file.info.length)
        if duration > 0:
            metadata["duration"] = duration
    except (AttributeError, TypeError, ValueError):
        pass
    return metadata


def resolve_media_id(roots: list[Path], value: str, extensions: set[str]) -> Path:
    root_number, separator, relative_name = value.partition("|")
    if not separator or not relative_name:
        raise ValueError("Invalid media path")
    try:
        root = roots[int(root_number)]
    except (ValueError, IndexError) as error:
        raise ValueError("Invalid media folder") from error

    candidate = (root / unquote(relative_name)).resolve(strict=True)
    try:
        candidate.relative_to(root)
    except ValueError as error:
        raise ValueError("Path is outside the media folder") from error
    if not candidate.is_file() or candidate.suffix.lower() not in extensions:
        raise ValueError("Unsupported file")
    return candidate


class MusicRequestHandler(BaseHTTPRequestHandler):
    server_version = "MusicPlayer/1.0"
    shares: dict[str, dict] = {}
    shares_loaded = False

    @classmethod
    def load_shares(cls) -> None:
        if cls.shares_loaded:
            return
        try:
            stored = json.loads(share_store_path().read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                cls.shares = {
                    token: record
                    for token, record in stored.items()
                    if isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9_-]{64}", token)
                    and isinstance(record, dict)
                    and isinstance(record.get("track_id"), str)
                    and isinstance(record.get("password_salt"), str)
                    and isinstance(record.get("password_hash"), str)
                }
        except (OSError, json.JSONDecodeError):
            cls.shares = {}
        cls.shares_loaded = True

    @classmethod
    def save_shares(cls) -> None:
        path = share_store_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(cls.shares, indent=2), encoding="utf-8")
            temporary.replace(path)
        except OSError:
            pass

    def __init__(self, *args, web_root: Path, roots: list[Path], desktop_events=None, **kwargs):
        self.load_shares()
        self.web_root = web_root.resolve()
        self.roots = [root.resolve() for root in roots]
        self.upload_root = self.roots[0]
        self.desktop_events = desktop_events
        super().__init__(*args, **kwargs)

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        request = urlsplit(self.path)
        if request.path == "/api/tracks":
            self.send_json(self.list_tracks())
        elif request.path == "/api/dev-version":
            self.send_json({
                "enabled": not getattr(sys, "frozen", False),
                "version": source_revision(self.web_root.parent),
            })
        elif request.path == "/api/lyrics":
            self.send_lyrics(parse_qs(request.query).get("id", [""])[0])
        elif request.path == "/api/artwork":
            self.send_artwork(parse_qs(request.query).get("id", [""])[0])
        elif request.path == "/api/duplicates":
            self.send_duplicates()
        elif request.path == "/api/stations":
            self.send_stations(parse_qs(request.query))
        elif request.path == "/api/media":
            self.send_media(parse_qs(request.query).get("id", [""])[0])
        elif request.path == "/api/download":
            self.send_media(parse_qs(request.query).get("id", [""])[0], download=True)
        elif request.path == "/files/player/v2":
            self.send_file_v2_index()
        elif request.path.startswith("/files/player/v2/"):
            self.send_file_v2(request.path)
        elif request.path.startswith("/load/file/"):
            self.send_load_file(request.path)
        elif request.path.startswith("/share/"):
            self.send_share_gate(request.path)
        elif request.path == "/ytplayer/v2/url":
            self.send_youtube_v2(request.query)
        elif request.path in {"/radio/v2", "/drive/v2", "/youtube/v2", "/library/v2"}:
            self.send_static_file("/index.html")
        else:
            self.send_static_file(request.path)

    def do_POST(self) -> None:
        request = urlsplit(self.path)
        if request.path == "/api/share":
            self.create_share()
        elif request.path == "/api/share-unlock":
            self.unlock_share()
        elif request.path == "/api/upload":
            self.receive_upload(parse_qs(request.query).get("name", [""])[0])
        elif request.path == "/api/desktop-event":
            self.receive_desktop_event()
        else:
            self.send_error(404, "Endpoint not found")

    def list_tracks(self) -> dict:
        tracks = []
        seen_paths = set()
        for root_index, root in enumerate(self.roots):
            for directory, subdirectories, filenames in os.walk(root, followlinks=False):
                subdirectories[:] = sorted(
                    name
                    for name in subdirectories
                    if not name.startswith(".")
                    and not (Path(directory) / name).is_symlink()
                )
                for filename in sorted(filenames, key=str.casefold):
                    path = Path(directory) / filename
                    if path.suffix.lower() not in SUPPORTED_MEDIA or path.is_symlink():
                        continue
                    try:
                        resolved_path = path.resolve(strict=True)
                        if resolved_path in seen_paths:
                            continue
                        stat = path.stat()
                        relative_path = path.relative_to(root)
                    except OSError:
                        continue
                    seen_paths.add(resolved_path)
                    tracks.append(
                        {
                            "id": media_id(root_index, relative_path),
                            "name": path.name,
                            "extension": path.suffix.lower(),
                            "size": stat.st_size,
                            "modified": int(stat.st_mtime),
                            "type": "video" if path.suffix.lower() in {".mkv", ".mov", ".mp4", ".webm"} else "audio",
                            **cached_track_metadata(str(path), stat.st_mtime_ns, stat.st_size),
                        }
                    )
        tracks.sort(key=lambda track: track["name"].casefold())
        return {"tracks": tracks, "extensions": sorted(SUPPORTED_MEDIA)}

    def create_share(self) -> None:
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            if not 0 < content_length <= 4096:
                raise ValueError("Invalid share request")
            payload = json.loads(self.rfile.read(content_length))
            track_id = payload.get("trackId")
            password = payload.get("password")
            if not isinstance(track_id, str) or not isinstance(password, str):
                raise ValueError("Track and password are required")
            password = password.strip()
            if len(password) < 4 or len(password) > 128:
                raise ValueError("Password must contain 4 to 128 characters")
            resolve_media_id(self.roots, track_id, SUPPORTED_MEDIA)
        except (json.JSONDecodeError, OSError, ValueError) as error:
            self.send_json({"error": str(error) or "Invalid share request"}, status=400)
            return

        for _attempt in range(20):
            token = secrets.token_urlsafe(48)
            if re.fullmatch(r"[A-Za-z0-9_-]{64}", token) and token not in self.shares:
                break
        else:
            self.send_json({"error": "Could not create a share link"}, status=500)
            return

        salt = secrets.token_hex(16)
        password_hash = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 210000).hex()
        self.shares[token] = {"track_id": track_id, "password_salt": salt, "password_hash": password_hash}
        self.save_shares()
        self.send_json({"token": token, "url": f"/share/{token}"}, status=201)

    def unlock_share(self) -> None:
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            if not 0 < content_length <= 4096:
                raise ValueError("Invalid unlock request")
            payload = json.loads(self.rfile.read(content_length))
            token = payload.get("token")
            password = payload.get("password")
            if not isinstance(token, str) or not isinstance(password, str):
                raise ValueError("Invalid unlock request")
        except (json.JSONDecodeError, OSError, ValueError) as error:
            self.send_json({"error": str(error) or "Invalid unlock request"}, status=400)
            return

        record = self.shares.get(token)
        if record is None:
            self.send_json({"error": "Share link not found"}, status=404)
            return
        try:
            candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), record["password_salt"].encode("ascii"), 210000).hex()
        except (KeyError, UnicodeEncodeError, AttributeError):
            self.send_json({"error": "Share link is invalid"}, status=400)
            return
        if not hmac.compare_digest(candidate, record["password_hash"]):
            self.send_json({"error": "Incorrect password"}, status=401)
            return
        try:
            track = resolve_media_id(self.roots, record["track_id"], SUPPORTED_MEDIA)
        except (OSError, ValueError):
            self.send_json({"error": "Shared file is no longer available"}, status=404)
            return
        name = track.name
        self.send_json({"name": name, "url": f"/load/file/{quote(name, safe='')}"})

    def send_share_gate(self, request_path: str) -> None:
        token = unquote(request_path[len("/share/"):]).strip()
        record = self.shares.get(token)
        if record is None:
            self.send_error(404, "Share link not found")
            return
        title = "Protected Music.Player share"
        content = (
            "<!doctype html><html lang=\"en\"><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<title>{title}</title><style>"
            "html,body{margin:0;width:100%;height:100%;background:#07111f;color:#eef7ff;font-family:system-ui,sans-serif}"
            "body{display:grid;place-items:center}.gate{width:min(390px,calc(100vw - 36px));padding:28px;border:1px solid #294764;background:#0d1d31;border-radius:8px;text-align:center}"
            "h1{margin:0 0 8px;font-size:24px}p{margin:0 0 20px;color:#a0b5c8}.gate input{width:100%;height:44px;padding:0 12px;border:1px solid #294764;background:#07111f;color:#eef7ff}"
            "button{width:100%;height:44px;margin-top:10px;border:0;background:#78b7ff;color:#07111f;font-weight:700;cursor:pointer}.status{min-height:18px;margin-top:12px!important;color:#ff719a}"
            "</style><main class=\"gate\"><h1>Protected share</h1><p>Enter the password to open this file.</p>"
            "<input id=\"password\" type=\"password\" autocomplete=\"current-password\" placeholder=\"Password\" autofocus>"
            "<button id=\"unlock\" type=\"button\">UNLOCK</button><p class=\"status\" id=\"status\" role=\"status\"></p></main>"
            "<script>const token=" + json.dumps(token) + ";"
            "async function unlock(){const password=document.querySelector('#password').value;const status=document.querySelector('#status');"
            "const response=await fetch('/api/share-unlock',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token,password})});"
            "const result=await response.json();status.textContent=result.error||'';if(response.ok){location.href=result.url;}}"
            "document.querySelector('#unlock').addEventListener('click',unlock);"
            "document.querySelector('#password').addEventListener('keydown',event=>{if(event.key==='Enter')unlock();});</script></html>"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def receive_upload(self, requested_name: str) -> None:
        temporary_path = None
        try:
            filename = safe_upload_filename(requested_name)
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length <= 0:
                raise ValueError("The selected file is empty")
            if content_length > MAX_UPLOAD_BYTES:
                self.send_json({"error": "Uploads are limited to 500 MB"}, status=413)
                return

            self.upload_root.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="wb", prefix=".upload-", suffix=".tmp", dir=self.upload_root, delete=False
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                remaining = content_length
                while remaining:
                    chunk = self.rfile.read(min(64 * 1024, remaining))
                    if not chunk:
                        raise ValueError("Upload ended before all bytes arrived")
                    temporary_file.write(chunk)
                    remaining -= len(chunk)

            stem = Path(filename).stem
            suffix = Path(filename).suffix
            for number in range(10000):
                duplicate_suffix = f" ({number})" if number else ""
                destination = self.upload_root / f"{stem}{duplicate_suffix}{suffix}"
                try:
                    os.link(temporary_path, destination)
                    break
                except FileExistsError:
                    continue
            else:
                raise OSError("Could not find an available filename")

            temporary_path.unlink()
            temporary_path = None
            stat = destination.stat()
            root_index = self.roots.index(self.upload_root)
            track = {
                "id": media_id(root_index, Path(destination.name)),
                "name": destination.name,
                "extension": destination.suffix.lower(),
                "size": stat.st_size,
                "modified": int(stat.st_mtime),
                "type": "video" if destination.suffix.lower() in {".mkv", ".mov", ".mp4", ".webm"} else "audio",
                **cached_track_metadata(str(destination), stat.st_mtime_ns, stat.st_size),
            }
            self.send_json({"track": track}, status=201)
        except (OSError, ValueError) as error:
            self.send_json({"error": str(error) or "Upload failed"}, status=400)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def send_lyrics(self, identifier: str) -> None:
        try:
            root_number = int(identifier.partition("|")[0])
            root = self.roots[root_number]
            media_path = resolve_media_id(self.roots, identifier, SUPPORTED_MEDIA)
            sidecar = media_path.with_suffix(".lrc")
            if not sidecar.is_file():
                sidecar = next(
                    candidate
                    for candidate in media_path.parent.iterdir()
                    if candidate.stem.casefold() == media_path.stem.casefold()
                    and candidate.suffix.lower() == ".lrc"
                )
            sidecar = sidecar.resolve(strict=True)
            sidecar.relative_to(root)
            if not sidecar.is_file():
                raise FileNotFoundError
            if sidecar.stat().st_size > MAX_LYRICS_BYTES:
                self.send_json({"error": "Lyrics file exceeds the 512 KB limit"}, status=413)
                return
            lyrics = sidecar.read_text(encoding="utf-8-sig", errors="replace")
        except (OSError, StopIteration, ValueError, IndexError):
            self.send_json({"error": "No matching local .lrc lyrics file was found"}, status=404)
            return
        self.send_json({"name": sidecar.name, "lyrics": lyrics})

    def send_artwork(self, identifier: str) -> None:
        try:
            path = resolve_media_id(self.roots, identifier, SUPPORTED_MEDIA)
        except (OSError, ValueError):
            self.send_json({"error": "Media file not found"}, status=404)
            return
        artwork = read_embedded_artwork(path)
        if artwork is None:
            self.send_json({"error": "No embedded album art found"}, status=404)
            return

        content, content_type = artwork
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "private, max-age=3600")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def send_file_v2_index(self) -> None:
        rows = []
        for track in self.list_tracks()["tracks"]:
            root_number, separator, relative_name = track["id"].partition("|")
            if not separator:
                continue
            relative_name = quote(relative_name, safe="/")
            name = escape(track["name"])
            relative = escape(track["id"].partition("|")[2])
            size = escape(format(track["size"] / 1024 / 1024, ".1f") + " MB" if track["size"] >= 1024 * 1024 else f"{track['size']} bytes")
            rows.append(
                f'<li><a href="/load/file/{quote(track["name"], safe="")}" '
                f'title="{relative}">{name}</a><span>{escape(track["extension"].upper())} · {size}</span></li>'
            )
        content = (
            "<!doctype html><html lang=\"en\"><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>Music.Player Files</title><style>"
            "body{margin:0;background:#151a16;color:#ebece1;font-family:system-ui,sans-serif;padding:32px}"
            "main{max-width:960px;margin:auto}h1{font-size:28px;margin:0 0 8px}p{color:#9da69b}"
            "ol{margin:24px 0 0;padding:0;list-style:none;border-top:1px solid #39423a}"
            "li{display:flex;justify-content:space-between;gap:16px;padding:14px 8px;border-bottom:1px solid #39423a}"
            "li a{color:#ebece1;text-decoration:none}li a:hover{color:#d7ff69}li span{color:#9da69b;font-size:12px;white-space:nowrap}"
            "@media(max-width:600px){body{padding:18px}li{align-items:flex-start;flex-direction:column;gap:6px}}"
            "</style><main><h1>Music.Player files</h1><p>All discovered supported media</p><ol>"
            + "".join(rows)
            + "</ol></main></html>"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def send_file_v2(self, request_path: str) -> None:
        relative_route = unquote(request_path[len("/files/player/v2/"):])
        root_number, separator, relative_name = relative_route.partition("/")
        if not separator or not relative_name:
            self.send_error(404, "File not found")
            return
        if not root_number.isdigit():
            self.send_error(404, "File not found")
            return
        self.send_media(f"{root_number}|{relative_name}", download=False)

    def loading_duration_for_size(self, size: int) -> int:
        megabytes = size / (1024 * 1024)
        if megabytes < 1:
            return 2
        if megabytes < 2:
            return 4
        if megabytes < 5:
            return 4
        if megabytes < 20:
            return 10
        return 25

    def send_load_file(self, request_path: str) -> None:
        requested_name = unquote(request_path[len("/load/file/"):]).strip()
        matched_track = None
        for track in self.list_tracks()["tracks"]:
            if track["name"] == requested_name:
                matched_track = track
                break
            if Path(track["name"]).stem.casefold() == requested_name.casefold():
                matched_track = track

        if matched_track is None:
            content = (
                "<!doctype html><html lang=\"en\"><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                "<title>File not found · Music.Player</title><style>body{margin:0;background:#07111f;color:#eef7ff;font-family:system-ui,sans-serif;"
                "display:grid;place-items:center;min-height:100vh}main{text-align:center}a{color:#78b7ff}</style>"
                f'<main><h1>File not found</h1><p>{escape(requested_name)}</p><a href="/files/player/v2">Back to files</a></main></html>'
            ).encode("utf-8")
            self.send_response(404)
        else:
            root_number, separator, relative_name = matched_track["id"].partition("|")
            if not separator:
                self.send_error(404, "File not found")
                return
            target = f"/files/player/v2/{root_number}/{quote(relative_name, safe='/')}"
            title = escape(matched_track["name"])
            loading_seconds = self.loading_duration_for_size(matched_track["size"])
            content = (
                "<!doctype html><html lang=\"en\"><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                f'<meta http-equiv="refresh" content="{loading_seconds};url={escape(target, quote=True)}"><title>Loading {title}</title>'
                "<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}body{background:radial-gradient(circle at 50% 40%,#1b65a7 0,#0b2a4c 24%,#07111f 62%,#03070d 100%);"
                "color:#f3f8ff;font-family:system-ui,sans-serif;display:grid;place-items:center}.loader{display:grid;justify-items:center;gap:22px;text-align:center}"
                ".orb{position:relative;width:min(44vw,190px);aspect-ratio:1;border:2px solid #78b7ff;border-radius:50%;box-shadow:0 0 45px #2f80ed66,inset 0 0 35px #78b7ff22;animation:pulse 1.4s ease-in-out infinite}"
                ".orb:before,.orb:after{content:'';position:absolute;inset:-14px;border:1px solid #d178ff;border-radius:50%;animation:spin 3s linear infinite}.orb:after{inset:24px;border-color:#65e7c2;animation-direction:reverse}"
                ".orb i{position:absolute;width:12px;height:12px;border-radius:50%;background:white;left:50%;top:-7px;box-shadow:0 0 18px #fff,0 0 38px #78b7ff;transform-origin:6px calc(50% + 102px);animation:dot 1.2s linear infinite}"
                "h1{max-width:80vw;margin:0;font-size:clamp(20px,4vw,42px)}p{margin:0;color:#a9bdd2}.progress{width:min(70vw,420px);height:5px;border-radius:99px;background:#ffffff18;overflow:hidden}.progress i{display:block;height:100%;width:0;background:linear-gradient(90deg,#78b7ff,#65e7c2,#d178ff,#ff719a,#78b7ff);animation:load var(--load-duration) linear forwards}"
                "@keyframes spin{to{transform:rotate(360deg)}}@keyframes pulse{50%{transform:scale(.94)}}@keyframes dot{to{transform:rotate(360deg)}}@keyframes load{from{width:0}to{width:100%}}"
                "@media(prefers-reduced-motion:reduce){*{animation-duration:.01ms!important}}</style>"
                f'<body style="--load-duration:{loading_seconds}s"><main class="loader"><div class="orb"><i></i></div><div><h1>{title}</h1><p>Approximate time: {loading_seconds} seconds</p></div><div class="progress"><i></i></div></main></body></html>'
            ).encode("utf-8")
            self.send_response(200)

        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def youtube_video_id(self, raw_query: str) -> str | None:
        value = unquote(raw_query).strip()
        if value.startswith("="):
            value = value[1:].strip()
        elif value.lower().startswith("url="):
            value = parse_qs(value, keep_blank_values=True).get("url", [""])[0]
        elif value.lower().startswith("vid="):
            value = parse_qs(value, keep_blank_values=True).get("vid", [""])[0]
        elif value.lower().startswith("v="):
            value = parse_qs(value, keep_blank_values=True).get("v", [""])[0]

        if not value:
            return None
        try:
            url = urlsplit(value)
        except ValueError:
            return None

        video_id = None
        if url.scheme in {"http", "https"}:
            host = url.hostname.lower() if url.hostname else ""
            if host == "youtu.be":
                video_id = url.path.strip("/").split("/")[0]
            elif host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtube-nocookie.com", "www.youtube-nocookie.com"}:
                if url.path == "/watch":
                    video_id = parse_qs(url.query).get("v", [""])[0]
                elif re.match(r"^/(embed|shorts|live)/", url.path):
                    video_id = url.path.split("/")[2]
        elif re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
            video_id = value

        return video_id if video_id and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) else None

    def send_youtube_v2(self, raw_query: str) -> None:
        video_id = self.youtube_video_id(raw_query)
        if video_id is None:
            content = (
                "<!doctype html><html lang=\"en\"><meta charset=\"utf-8\">"
                "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                "<title>YouTube Player</title><style>body{margin:0;background:#151a16;color:#ebece1;"
                "font-family:system-ui,sans-serif;display:grid;place-items:center;min-height:100vh}</style>"
                "<main><h1>Invalid YouTube URL</h1><p>Use /ytplayer/v2/url?={vidurl}</p></main></html>"
            ).encode("utf-8")
            self.send_response(400)
        else:
            embed_url = escape(f"https://www.youtube.com/embed/{video_id}?rel=0&enablejsapi=1&playsinline=1", quote=True)
            content = (
                "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
                "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                "<meta name=\"referrer\" content=\"strict-origin-when-cross-origin\">"
                "<title>YouTube Player</title><style>"
                "html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#080a08}"
                "iframe{width:100%;height:100%;border:0}</style></head><body>"
                f'<iframe src="{embed_url}" allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share" '
                'referrerpolicy="strict-origin-when-cross-origin" allowfullscreen></iframe></body></html>'
            ).encode("utf-8")
            self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def send_duplicates(self) -> None:
        grouped_files = {}
        for track in self.list_tracks()["tracks"]:
            try:
                path = resolve_media_id(self.roots, track["id"], SUPPORTED_MEDIA)
                stat = path.stat()
                digest = hashlib.sha256()
                with path.open("rb") as media_file:
                    while chunk := media_file.read(1024 * 1024):
                        digest.update(chunk)
            except OSError:
                continue
            key = (stat.st_size, digest.hexdigest())
            grouped_files.setdefault(key, []).append(track)

        groups = [
            {"size": size, "tracks": sorted(files, key=lambda track: track["name"].casefold())}
            for (size, _digest), files in grouped_files.items()
            if len(files) > 1
        ]
        groups.sort(key=lambda group: group["tracks"][0]["name"].casefold())
        self.send_json({"groups": groups})

    def receive_desktop_event(self) -> None:
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            if not 0 < content_length <= 4096:
                self.send_json({"error": "Invalid event size"}, status=400)
                return
            payload = json.loads(self.rfile.read(content_length))
            event = payload.get("event")
            track = payload.get("track")
            if event not in {"track-started", "station-started"} or not isinstance(track, str):
                self.send_json({"error": "Invalid desktop event"}, status=400)
                return
            if self.desktop_events is not None:
                try:
                    self.desktop_events.put_nowait({"event": event, "track": track[:200]})
                except queue.Full:
                    pass
            self.send_json({"accepted": True})
        except (json.JSONDecodeError, OSError, TypeError, ValueError):
            self.send_json({"error": "Invalid desktop event"}, status=400)

    def send_stations(self, query: dict[str, list[str]]) -> None:
        name = query.get("name", [""])[0].strip()[:80]
        tag = query.get("tag", [""])[0].strip()[:80]
        country_code = query.get("countrycode", [""])[0].strip().upper()
        if country_code and not re.fullmatch(r"[A-Z]{2}", country_code):
            self.send_json({"error": "Country code must contain two letters"}, status=400)
            return

        parameters = {
            "name": name,
            "tag": tag,
            "countrycode": country_code,
            "limit": "24",
            "hidebroken": "true",
            "order": "votes",
            "reverse": "true",
        }
        context = tls_context()
        for host in RADIO_DIRECTORY_HOSTS:
            request = Request(
                f"https://{host}/json/stations/search?{urlencode(parameters)}",
                headers={"User-Agent": "MusicPlayer/1.0", "Accept": "application/json"},
            )
            try:
                with urlopen(request, timeout=8, context=context) as response:
                    content = response.read(MAX_RADIO_RESPONSE_BYTES + 1)
                if len(content) > MAX_RADIO_RESPONSE_BYTES:
                    self.send_json({"error": "Radio directory response was too large"}, status=502)
                    return
                stations = json.loads(content)
                if not isinstance(stations, list):
                    raise ValueError("Invalid radio directory response")
                self.send_json({"stations": stations})
                return
            except (OSError, URLError, TimeoutError, ValueError, ssl.SSLError) as error:
                self.log_error("Radio directory %s failed: %s", host, error)

        self.send_json(
            {
                "error": "Radio directory unavailable. TLS certificate checks remain enabled; check your system date, trusted root certificates, and internet connection."
            },
            status=502,
        )

    def send_media(self, identifier: str, download: bool = False) -> None:
        try:
            path = resolve_media_id(self.roots, identifier, SUPPORTED_MEDIA)
            file_size = path.stat().st_size
        except (OSError, ValueError):
            self.send_error(404, "Media file not found")
            return

        start, end = 0, file_size - 1
        range_header = self.headers.get("Range")
        status = 200
        if range_header:
            try:
                unit, requested_range = range_header.split("=", 1)
                first, last = requested_range.split("-", 1)
                if unit != "bytes" or "," in requested_range:
                    raise ValueError
                if first:
                    start = int(first)
                    end = min(int(last), file_size - 1) if last else file_size - 1
                else:
                    suffix_length = int(last)
                    start = max(file_size - suffix_length, 0)
                if start > end or start >= file_size:
                    raise ValueError
                status = 206
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return

        content_length = end - start + 1
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(content_length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("X-Content-Type-Options", "nosniff")
        if download:
            fallback_name = re.sub(r'[^A-Za-z0-9._ -]', "_", path.name) or "download"
            self.send_header(
                "Content-Disposition",
                f"attachment; filename=\"{fallback_name}\"; filename*=UTF-8''{quote(path.name, safe='')}",
            )
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.end_headers()
        if self.command != "HEAD":
            with path.open("rb") as media_file:
                media_file.seek(start)
                remaining = content_length
                while remaining:
                    chunk = media_file.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

    def send_static_file(self, request_path: str) -> None:
        relative_path = unquote(request_path.lstrip("/")) or "index.html"
        path = (self.web_root / relative_path).resolve()
        try:
            path.relative_to(self.web_root)
            if not path.is_file():
                raise FileNotFoundError
            content = path.read_bytes()
        except (OSError, ValueError):
            self.send_error(404, "Page not found")
            return

        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in {"application/javascript", "application/json"}:
            content_type += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def send_json(self, payload: dict, status: int = 200) -> None:
        content = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def log_message(self, format_string: str, *args) -> None:
        print(f"[{self.log_date_time_string()}] {format_string % args}")


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the Music.Player local web app.")
    parser.add_argument("--host", default="127.0.0.1", help="Interface to bind (default: localhost only)")
    parser.add_argument("--port", type=int, default=0, help="Port to bind; 0 selects a free port")
    parser.add_argument("--media-dir", type=Path, action="append", help="Additional folder to scan for media; may be repeated")
    parser.add_argument("--no-browser", action="store_true", help="Run only the local server, without a desktop window")
    parser.add_argument("--browser", action="store_true", help="Open the player in an external browser instead of the desktop window")
    return parser.parse_args()


def main() -> None:
    arguments = parse_arguments()
    if not 0 <= arguments.port <= 65535:
        raise SystemExit("Port must be between 0 and 65535")

    root = application_root()
    upload_root = user_music_root().resolve()
    try:
        upload_root.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise SystemExit(f"Could not create music folder {upload_root}: {error}") from error
    roots = [upload_root, *media_roots(root)]
    for media_dir in arguments.media_dir or []:
        extra_root = media_dir.expanduser().resolve()
        if not extra_root.is_dir():
            raise SystemExit(f"Media folder does not exist: {extra_root}")
        if extra_root not in roots:
            roots.append(extra_root)

    web_root = bundled_root() / "web"
    if not (web_root / "index.html").is_file():
        raise SystemExit(f"Web app files not found: {web_root}")

    desktop_events = queue.Queue(maxsize=100)
    handler = partial(
        MusicRequestHandler,
        web_root=web_root,
        roots=roots,
        desktop_events=desktop_events,
    )
    try:
        server = ThreadingHTTPServer((arguments.host, arguments.port), handler)
    except OSError as error:
        raise SystemExit(f"Could not start server: {error}") from error

    address, port = server.server_address[:2]
    display_address = f"[{address}]" if ":" in address else address
    url = f"http://{display_address}:{port}/"
    print(f"Music.Player is running at {url}", flush=True)
    try:
        if arguments.no_browser:
            print("Press Ctrl+C to stop the server.", flush=True)
            server.serve_forever()
            return

        if arguments.browser:
            webbrowser.open(url)
            server.serve_forever()
            return

        if os.name != "nt" and sys.platform != "darwin" and not (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        ):
            raise SystemExit(
                "Cannot open the pywebview desktop window: this Linux session has no graphical display. "
                "Run the Windows executable on your desktop, or use --browser explicitly."
            )

        try:
            from pywebview_gui import run_desktop_app
        except ImportError as error:
            raise SystemExit(
                f"The desktop UI is unavailable ({error}). Install requirements.txt or run with --browser."
            ) from error
        try:
            run_desktop_app(server, url, desktop_events)
        except Exception as error:
            raise SystemExit(
                f"Could not start the pywebview desktop window ({error}). "
                "On Linux, install requirements.txt and use a graphical session."
            ) from error
    except KeyboardInterrupt:
        print("\nStopping Music.Player.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()