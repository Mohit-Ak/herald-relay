"""Files the agent made, fetched by the Herald app (herald#399, herald#495).

The phone reaches the tunnel client over the ordinary keyed proxy path, on an
address local Hermes never sees:

    GET [/p/<profile>]/_herald/file?path=<abs>&info=1
        -> {name, size, mime, kind, mtime, max_bytes, chunk_bytes}
    GET [/p/<profile>]/_herald/file?path=<abs>&offset=<n>&length=<n>[&mtime=<m>]
        -> {name, size, mime, mtime, offset, b64, eof}     (one piece of the file)
    GET [/p/<profile>]/_herald/file?path=<abs>&poster=<px>
        -> {mime, b64}                                    (PDF cover or video frame)
    GET [/p/<profile>]/_herald/file?path=<abs>&w=<px>
        -> {mime, b64, width, height}                      (a picture, shrunk for the screen)

The relay transports carry JSON frames, so bytes travel as base64, a piece at
a time (``CHUNK_MAX`` each): every frame stays small on both the edge socket
and the SSE fallback, and a big file never sits whole in anyone's memory.

Who may ask: whoever holds THAT profile's API key, checked by presenting the
caller's own Authorization header to that profile's local Hermes (the same
check as the screen routes). The machine's key is never substituted.

What may be read (owner decision on herald#495: the home folder minus hidden
folders and credentials):

* the path is resolved first (symlinks followed), so a link is judged by its
  target; it must be a regular file;
* it must be under the user's home folder with no hidden (dot) folder or
  file on the way, or in one of Hermes' own media folders (generated images,
  screenshots, documents), or a file this user owns in the temp folder;
  operators can replace the home folder with ``HERALD_FILE_ROOTS``
  (os.pathsep-separated);
* never inside a Hermes home outside those media folders (sessions, keys,
  config), never a credential by name, and never a file that starts like a
  private key, wherever it is.

Refusals never echo the path, and nothing here logs one.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import os
import re
import stat
import tempfile
from pathlib import Path
from urllib.parse import parse_qs

from herald_relay import image_preview, local_screen

logger = logging.getLogger("herald.files")

_ROUTE = re.compile(r"^(?:/p/(?P<profile>[A-Za-z0-9][A-Za-z0-9_.-]{0,63}))?/_herald/file/?$")

# Largest file the phone may download. Above it the app says how big the file
# is and where it is, instead of trying.
MAX_FILE_BYTES = int(float(os.getenv("HERALD_FILE_MAX_MB", "200")) * 1024 * 1024)
CHUNK_DEFAULT = 1024 * 1024
# 2 MiB -> ~2.7 MB of base64: well inside the relay's 10 MB request cap and
# the edge's message size, with room to spare.
CHUNK_MAX = 2 * 1024 * 1024
HELPER_TIMEOUT_S = 40.0
_HELPER = Path(image_preview.__file__)
_IMAGE_MIMES = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif",
                "WEBP": "image/webp", "AVIF": "image/avif"}

# Hermes' own media folders (gateway/platforms/base.py MEDIA_DELIVERY_SAFE_ROOTS):
# where its image, screenshot and document tools save what they make.
_HERMES_MEDIA = ("image_cache", "audio_cache", "video_cache", "document_cache",
                 "browser_screenshots", "cache/images", "cache/audio", "cache/videos",
                 "cache/documents", "cache/screenshots", "cache/generated")

# Credentials by name, refused anywhere (lower-case).
_DENY_NAMES = {
    "credentials", "credentials.json", "auth.json", "token.json", "tokens.json",
    "google_token.json", "login data", "cookies", "key4.db", "logins.json",
    "known_hosts", "authorized_keys",
}
_DENY_PREFIXES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "client_secret",
                  "service_account", "service-account")
_DENY_SUFFIXES = (".pem", ".p12", ".pfx", ".kdbx", ".keystore", ".jks", ".gpg",
                  ".asc", ".ppk", ".ovpn")
_PRIVATE_KEY = re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")

# One file read at a time per piece, a few at once overall: a key holder
# could otherwise keep this computer's disk busy.
_reads = asyncio.Semaphore(4)


def matches(path: str) -> bool:
    """True when *path* (query string ignored) is one of this module's routes."""
    return _ROUTE.match((path or "").split("?", 1)[0]) is not None


def _err(status: int, code: str, message: str, **extra) -> tuple[int, dict]:
    return status, {"error": code, "message": message, **extra}


class Refused(Exception):
    """A file request we will not serve; ``answer`` is the ``(status, body)`` to return."""
    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(code)
        self.answer = _err(status, code, message, **extra)


def _real(p: Path | str) -> Path | None:
    try:
        return Path(os.path.realpath(os.path.expanduser(str(p))))
    except (OSError, ValueError):
        return None


def _within(path: Path, root: Path) -> Path | None:
    try:
        return path.relative_to(root)
    except ValueError:
        return None


def _hermes_homes(hermes_home: Path) -> list[Path]:
    homes = [hermes_home]
    try:
        homes += [p for p in (hermes_home / "profiles").iterdir() if p.is_dir()]
    except OSError:
        pass
    return [r for r in (_real(h) for h in homes) if r is not None]


def _home_roots() -> list[Path]:
    raw = os.getenv("HERALD_FILE_ROOTS", "").strip()
    roots = [x for x in raw.split(os.pathsep) if x.strip()] if raw else [str(Path.home())]
    out = []
    for r in roots:
        rp = _real(r.strip())
        if rp is not None and rp.is_absolute() and rp != Path("/"):
            out.append(rp)
    return out


def _temp_roots() -> list[Path]:
    out = []
    for t in {"/tmp", tempfile.gettempdir()}:
        rp = _real(t)
        if rp is not None and rp not in out:
            out.append(rp)
    return out


def _denied_name(name: str) -> bool:
    n = name.lower()
    return (n in _DENY_NAMES or n.startswith(".env") or n.startswith(_DENY_PREFIXES)
            or n.endswith(_DENY_SUFFIXES))


def check_path(raw, hermes_home: Path) -> tuple[Path, os.stat_result]:
    """The real path and its stat if the app may read it; raises Refused."""
    if not isinstance(raw, str) or not raw.startswith("/") or "\x00" in raw or len(raw) > 4096:
        raise Refused(400, "bad_path", "That isn't a file path on the computer.")
    real = _real(raw)
    if real is None:
        raise Refused(400, "bad_path", "That isn't a file path on the computer.")
    try:
        st = os.stat(real)
    except OSError:
        raise Refused(404, "not_found", "That file isn't on the computer any more.") from None
    if not stat.S_ISREG(st.st_mode):
        raise Refused(404, "not_found", "That file isn't on the computer any more.")
    if _denied_name(real.name):
        raise Refused(403, "path_not_allowed", "Herald can't open that file.")

    homes = _hermes_homes(hermes_home)
    for h in homes:
        for sub in _HERMES_MEDIA:
            media = _real(h / sub)
            if media == h / sub and _within(real, media) is not None:
                return real, st
    # Anything else inside a Hermes home (keys, sessions, config) is never read,
    # even when that home isn't a hidden folder (a container's /opt/data).
    if any(_within(real, h) is not None for h in homes):
        raise Refused(403, "path_not_allowed", "Herald can't open that file.")

    def visible(rel: Path) -> bool:
        return not any(part.startswith(".") for part in rel.parts)

    for root in _home_roots():
        rel = _within(real, root)
        if rel is not None and visible(rel):
            return real, st
    for root in _temp_roots():
        rel = _within(real, root)
        if rel is not None and visible(rel) and st.st_uid == os.getuid():
            return real, st
    raise Refused(403, "path_not_allowed", "Herald can't open that file.")


def _open_checked(real: Path, expected: os.stat_result):
    """Pin the authorized file without following a replaced path component."""
    try:
        directory = os.open(real.anchor, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in real.parts[1:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=directory)
                os.close(directory)
                directory = child
            fd = os.open(real.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory)
        finally:
            os.close(directory)
    except OSError:
        raise Refused(404, "not_found", "That file isn't on the computer any more.") from None
    try:
        actual = os.fstat(fd)
        if not stat.S_ISREG(actual.st_mode) or not os.path.samestat(expected, actual):
            raise Refused(409, "changed", "That file changed on the computer. Try again.")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _check_unchanged(file, expected: os.stat_result) -> None:
    actual = os.fstat(file.fileno())
    if (actual.st_mtime_ns, actual.st_ctime_ns) != (expected.st_mtime_ns, expected.st_ctime_ns):
        raise Refused(409, "changed", "That file changed on the computer. Try again.")


def _mime_of(real: Path, head: bytes) -> tuple[str, str]:
    """(mime, kind): kind is "image" only when the bytes say so."""
    kind = image_preview.sniff(head)
    if kind:
        return _IMAGE_MIMES[kind], "image"
    mime = mimetypes.guess_type(real.name)[0] or "application/octet-stream"
    return mime, "file"


def _mtime(st: os.stat_result) -> str:
    return str(st.st_mtime_ns)


def _int(q: dict, key: str, default=None):
    v = (q.get(key) or [None])[0]
    if v is None or v == "":
        return default
    try:
        return int(v)
    except ValueError:
        raise Refused(400, "bad_request", "That request isn't right.") from None


async def _preview(data: bytes, width: int, hermes_python) -> tuple[int, dict]:
    if len(data) > image_preview.MAX_SOURCE_BYTES:
        return _err(413, "too_large", "That picture is too big to show.")
    kind = image_preview.sniff(data[:64])
    if kind is None:
        return _err(415, "not_an_image", "That file isn't a picture.")
    try:
        return 200, await asyncio.to_thread(image_preview.answer, data, width)
    except image_preview.PreviewError as e:
        return _err(e.status, e.code, "Herald can't show that picture.")
    except ImportError:
        pass  # this tunnel's Python has no Pillow: ask Hermes' interpreter
    ans = await _preview_with_hermes(data, width, hermes_python)
    if ans is not None:
        if "error" in ans:
            if ans.get("error") != "no_pillow":
                return _err(int(ans.get("status") or 415), str(ans["error"]),
                            "Herald can't show that picture.")
        else:
            return 200, ans
    return _err(503, "preview_unavailable", "Herald can't resize that picture on this computer.")


async def _preview_with_hermes(data: bytes, width: int, hermes_python) -> dict | None:
    argv = local_screen.argv_of(hermes_python) if hermes_python else []
    if not argv:
        return None
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, str(_HELPER), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=env, start_new_session=True)
    except OSError:
        return None
    try:
        out, _ = await asyncio.wait_for(
            proc.communicate(str(width).encode("ascii") + b"\n" + data), HELPER_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    for line in reversed(out.decode("utf-8", "replace").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                ans = json.loads(line)
            except ValueError:
                continue
            return ans if isinstance(ans, dict) else None
    return None


async def _document_poster(file, st: os.stat_result, head: bytes, width: int):
    # Read only from the descriptor already checked by the file route.
    width = max(64, min(width, 640))
    if head.startswith(b"%PDF-"):
        cmd = ["pdftoppm", "-q", "-f", "1", "-l", "1", "-scale-to", str(width),
               "-singlefile", "-jpeg", "-jpegopt", "quality=75"]
    else:
        if len(head) >= 12 and head[4:8] == b"ftyp":
            demuxer = ["-f", "mov", "-enable_drefs", "0"]
        elif head.startswith(b"\x1a\x45\xdf\xa3"):
            demuxer = ["-f", "matroska"]
        elif head.startswith(b"RIFF") and head[8:12] == b"AVI ":
            demuxer = ["-f", "avi"]
        else:
            return _err(415, "preview_unavailable", "No preview for this file.")
        cmd = ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
               *demuxer, "-i", "{input}", "-map", "0:v:0", "-frames:v", "1",
               "-vf", f"scale={width}:{width}:force_original_aspect_ratio=decrease",
               "-c:v", "mjpeg", "-q:v", "5", "-f", "image2pipe", "pipe:1"]
    if st.st_size > MAX_FILE_BYTES:
        return _err(413, "too_large", "That file is too big to preview.")
    with tempfile.TemporaryDirectory(prefix="herald-poster-") as directory:
        source = Path(directory) / "source"
        output = Path(directory) / "poster.jpg"

        def copy_source():
            file.seek(0)
            remaining = st.st_size
            with source.open("wb") as target:
                while remaining:
                    chunk = file.read(min(remaining, CHUNK_DEFAULT))
                    if not chunk:
                        break
                    target.write(chunk)
                    remaining -= len(chunk)
            _check_unchanged(file, st)

        await asyncio.to_thread(copy_source)
        argv = [str(source) if part == "{input}" else part for part in cmd]
        if cmd[0] == "pdftoppm":
            argv.append(str(source))
        try:
            with output.open("wb") as target:
                proc = await asyncio.create_subprocess_exec(
                    *argv, stdin=asyncio.subprocess.DEVNULL, stdout=target,
                    stderr=asyncio.subprocess.DEVNULL)
                try:
                    await asyncio.wait_for(proc.wait(), 15)
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
            if proc.returncode or not 0 < output.stat().st_size <= 256 * 1024:
                return _err(415, "preview_unavailable", "No preview for this file.")
            data = await asyncio.to_thread(output.read_bytes)
        except (OSError, asyncio.TimeoutError):
            return _err(503, "preview_unavailable", "No preview on this computer.")
    return 200, {"mime": "image/jpeg", "b64": base64.b64encode(data).decode("ascii")}


async def handle(method: str, path: str, headers: dict, body, *, hermes_url: str,
                 hermes_home: Path, hermes_python=None) -> tuple[int, dict]:
    """Serve file info, one piece of a file, a poster or a shrunk picture.

    Returns ``(status, json_body)``. Requires the profile's API key, and the
    path must pass the read rules in the module docstring.
    """
    bare, _, query = (path or "").partition("?")
    m = _ROUTE.match(bare)
    if m is None:
        return _err(404, "not_found", "Not found.")
    if (method or "GET").upper() != "GET":
        return _err(405, "method_not_allowed", "Method not allowed.")
    profile = m.group("profile")
    prefix = f"/p/{profile}" if profile else ""
    if not await local_screen._caller_owns(hermes_url.rstrip("/"), prefix, headers):
        return _err(401, "agent_key_required", "Send this agent's API key with the request.")
    if local_screen._home(Path(hermes_home), profile) is None:
        return _err(404, "not_found", "We couldn't find that agent.")
    q = parse_qs(query, keep_blank_values=True)
    try:
        async with _reads:
            real, st = await asyncio.to_thread(check_path, (q.get("path") or [None])[0], Path(hermes_home))
            with _open_checked(real, st) as file:
                head = await asyncio.to_thread(file.read, 8192)
                if _PRIVATE_KEY.search(head):
                    raise Refused(403, "path_not_allowed", "Herald can't open that file.")
                poster = _int(q, "poster")
                if poster is not None:
                    return await _document_poster(file, st, head, poster)
                width = _int(q, "w")
                if width is not None:
                    if st.st_size > image_preview.MAX_SOURCE_BYTES:
                        return _err(413, "too_large", "That picture is too big to show.")
                    file.seek(0)
                    data = await asyncio.to_thread(file.read, image_preview.MAX_SOURCE_BYTES + 1)
                    _check_unchanged(file, st)
                else:
                    return await _file_response(file, real, st, head, q)
        status, answer = await _preview(data, width, hermes_python)
        logger.info("file preview -> %s (%s bytes)", status, len(answer.get("b64") or ""))
        return status, answer
    except Refused as r:
        logger.info("file -> %s %s", r.answer[0], r.answer[1].get("error"))
        return r.answer


async def _file_response(file, real: Path, st: os.stat_result, head: bytes, q: dict) -> tuple[int, dict]:
    mime, kind = _mime_of(real, head)
    base = {"name": real.name, "size": st.st_size, "mime": mime, "mtime": _mtime(st)}
    if (q.get("info") or [""])[0] not in ("", "0"):
        _check_unchanged(file, st)
        logger.info("file info -> 200")
        return 200, {**base, "kind": kind, "max_bytes": MAX_FILE_BYTES,
                     "chunk_bytes": CHUNK_DEFAULT}
    if st.st_size > MAX_FILE_BYTES:
        return _err(413, "too_large", "That file is too big to send to the phone.",
                    size=st.st_size, max_bytes=MAX_FILE_BYTES)
    offset = _int(q, "offset", 0)
    length = _int(q, "length", CHUNK_DEFAULT)
    if offset < 0 or offset > st.st_size or length <= 0:
        return _err(400, "bad_request", "That request isn't right.")
    want = (q.get("mtime") or [""])[0]
    if want and want != base["mtime"]:
        return _err(409, "changed", "That file changed on the computer. Try again.")
    file.seek(offset)
    data = await asyncio.to_thread(file.read, min(length, CHUNK_MAX))
    _check_unchanged(file, st)
    logger.info("file piece -> 200 (%s bytes)", len(data))
    return 200, {**base, "offset": offset, "b64": base64.b64encode(data).decode("ascii"),
                 "eof": offset + len(data) >= st.st_size}
