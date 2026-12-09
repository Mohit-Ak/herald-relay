"""Owner-only cron archive reads, scoped to the requested Hermes profile.

GET [/p/<profile>]/_herald/jobs/<job_id>/runs
GET [/p/<profile>]/_herald/jobs/<job_id>/runs/<timestamp>.md

Never accepts an arbitrary path. Only regular files directly inside this job's
archive are served, with a strict response cap. No output is logged.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from . import local_screen

_ROUTE = re.compile(
    r"^(?:/p/(?P<profile>[A-Za-z0-9][A-Za-z0-9_.-]{0,63}))?"
    r"/_herald/jobs/(?P<job>[A-Za-z0-9_-]{1,64})/runs"
    r"(?:/(?P<run>\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.md))?/?$"
)
_RUN = re.compile(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.md\Z")
MAX_OUTPUT = 256 * 1024
MAX_RUNS = 50


def matches(path: str) -> bool:
    """True when *path* (query string ignored) is one of this module's routes."""
    return _ROUTE.fullmatch((path or "").split("?", 1)[0]) is not None


def _read(fd: int) -> tuple[str, bool]:
    with os.fdopen(fd, "rb") as stream:
        data = stream.read(MAX_OUTPUT + 1)
    return data[:MAX_OUTPUT].decode("utf-8", "replace"), len(data) > MAX_OUTPUT


def _status(header: str) -> str:
    match = re.search(r"^\*\*Status:\*\*\s*([^\n]+)", header, re.MULTILINE)
    return match.group(1).strip()[:80] if match else "unknown"


async def handle(method: str, path: str, headers: dict, body, *, hermes_url: str,
                 hermes_home: Path) -> tuple[int, dict]:
    """Answer one app request for this door.

    Returns ``(status, json_body)``. The caller must present the API key of
    the profile named in the path; it is checked against local Hermes before
    anything else is read or done.
    """
    match = _ROUTE.fullmatch((path or "").split("?", 1)[0])
    if match is None:
        return 404, {"error": "not_found"}
    if method != "GET":
        return 405, {"error": "method_not_allowed"}
    profile = match.group("profile")
    prefix = f"/p/{profile}" if profile else ""
    if not await local_screen._caller_owns(hermes_url.rstrip("/"), prefix, headers):
        return 401, {"error": "agent_key_required"}
    home = local_screen._home(Path(hermes_home), profile)
    if home is None:
        return 404, {"error": "not_found"}
    # Resolve each archive component with O_NOFOLLOW. Checking is_symlink()
    # and then opening a joined path would leave a race through cron/output.
    fds = []
    try:
        fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fds.append(fd)
        for component in ("cron", "output", match.group("job")):
            fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                         dir_fd=fd)
            fds.append(fd)
        dirfd = fd
    except FileNotFoundError:
        for opened in fds:
            os.close(opened)
        return (404, {"error": "not_found"}) if match.group("run") else (200, {"runs": []})
    except (OSError, ValueError):
        for opened in fds:
            os.close(opened)
        return 404, {"error": "not_found"}
    for parent in fds[:-1]:
        os.close(parent)
    try:
        run = match.group("run")
        if run:
            try:
                fd = os.open(run, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    os.close(fd)
                    return 404, {"error": "not_found"}
                output, truncated = _read(fd)
            except OSError:
                return 404, {"error": "not_found"}
            return 200, {"output": output, "truncated": truncated}
        rows = []
        for name in sorted(os.listdir(dirfd), reverse=True):
            if not _RUN.fullmatch(name):
                continue
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    os.close(fd)
                    continue
                with os.fdopen(fd, "rb") as stream:
                    header = stream.read(2048).decode("utf-8", "replace")
                rows.append({"id": name, "started_at": _timestamp(name), "status": _status(header),
                             "output_path": f"cron/output/{match.group('job')}/{name}"})
            except OSError:
                continue
            if len(rows) >= MAX_RUNS:
                break
        return 200, {"runs": rows}
    finally:
        os.close(dirfd)


def _timestamp(name: str) -> str:
    date, time = name[:-3].split("_")
    return date + "T" + time.replace("-", ":")
