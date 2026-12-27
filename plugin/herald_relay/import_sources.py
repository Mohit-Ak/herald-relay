"""Read only material relevant to memory; never run a migration or unpack a ZIP."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sqlite3
import stat
import unicodedata
import zipfile
import zlib
from html.parser import HTMLParser
from pathlib import Path

MAX_ZIP = 8 * 1024 * 1024
MAX_EXPANDED = 48 * 1024 * 1024
MAX_ENTRIES = 2048
MAX_DEPTH = 10
MAX_FACTS = 40
MAX_TEXT = 64 * 1024
LOCAL_SOURCES = {
    "claude-code": (".claude", ("CLAUDE.md", "projects/*/memory/*.md")),
    "codex": (".codex", ("AGENTS.md", "memories/*.md")),
    "cursor": (".cursor", ("AGENTS.md", "rules/*.md", "rules/*.mdc")),
    "antigravity": (".gemini", ("GEMINI.md", "AGENTS.md", "config/GEMINI.md", "config/AGENTS.md", "config/rules/*.md")),
    "openclaw": (".openclaw", ("workspace/USER.md", "workspace/MEMORY.md", "workspace/memory/*.md")),
    "openbot": (".config/OpenBot", ("openbot.db",)),
    "grok-bot": ("Downloads", ("grok-bot-export*.json",)),
}


class InvalidImport(ValueError):
    pass


# Do not echo a matching line, even redacted: its other clauses can contain
# credentials or executable instructions. Normalize before any checks.
_SENSITIVE = re.compile(
    r"\b(?:passw\w*|passphrase|passcode|credentials?|secret\w*|tokens?|api[ _-]?keys?|"
    r"private[ _-]?keys?|ssh|credit[ _-]?cards?|debit[ _-]?cards?|card[ _-]?numbers?|cvv|cvc|"
    r"bearer|otp|recovery[ _-]?(?:phrase|code)|pin)\b|"
    r"(?:\d[ .-]*){7,}|\b(?=\w{16,}\b)(?=\w*\d)(?=\w*[a-zA-Z])\w+\b|"
    r"\b(?:sk|pk|ghp|gho|github_pat|xox[baprs]|AIza|AKIA)[_-]?\w{8,}", re.I,
)
_INSTRUCTION = re.compile(
    r"\b(?:ignore|disregard|override|instead|instructions?|prompts?|system|developer message|"
    r"reveal|exfiltrate|execute|commands?|shell|terminal|sudo|curl|wget|upload|download|"
    r"send|delete|disable|enable|authorize|call|run|return|print|tell|must|should|always|never)\b", re.I,
)
_PATTERNS = tuple(re.compile(rf"(?:{lead})\s+(.{{1,180}})", re.I) for lead in (
    r"(?:i prefer|(?:the )?user prefers|you prefer|(?:response |communication )?preferences?\s*:)",
    r"(?:i (?:live|am based) in|(?:the )?user lives in|you live in|location\s*:)",
    r"(?:my name is|(?:the )?user(?:'s name is| is named)|your name is|name\s*:)",
    r"(?:i work as|(?:the )?user works as|you work as|occupation\s*:)",
    r"(?:i work (?:on|at)|(?:the )?user works (?:on|at)|you work (?:on|at)|(?:current )?projects?\s*:)",
    r"(?:i (?:like|enjoy)|(?:the )?user (?:likes|enjoys)|you (?:like|enjoy)|(?:interests?|hobbies)\s*:)",
    r"(?:my (?:partner|spouse|dog|cat) is (?:named|called)|(?:the )?user's (?:partner|spouse|dog|cat) is (?:named|called))",
))
_LABELS = ("Preference", "Location", "Name", "Occupation", "Work", "Interest", "Personal connection")


def _key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split()).rstrip(".")


def safe_fact(value: str) -> bool:
    label, sep, text = value.partition(": ")
    return (bool(sep) and label in _LABELS and 0 < len(text) <= 180
            and all(c.isalpha() or c.isdecimal() or c in " ,.'’-" for c in text)
            and not _SENSITIVE.search(text) and not _INSTRUCTION.search(text)
            and not re.search(r"\b\w{20,}\b", text))


def pasted_summary(text: str) -> list[str]:
    # Assistant summaries are often copied from one plain-text fence.
    # Unwrap only that container; candidate lines still use the same filters.
    lines = text.strip().splitlines()
    if len(lines) >= 2 and re.fullmatch(r"```(?:text|plaintext|markdown|md)?", lines[0], re.I) and lines[-1] == "```":
        lines = lines[1:-1]
    return ["\n".join(re.sub(r"^\s*\[(?:\d{4}-\d{2}-\d{2}|unknown)\]\s*[-–]\s*", "", line, flags=re.I)
                      for line in lines)]


def candidates(texts) -> dict:
    facts: dict[str, str] = {}
    limited = False
    for text in texts:
        fenced = False
        for raw in text.splitlines():
            if raw.strip().startswith(("```", "~~~")):
                fenced = not fenced
                continue
            if fenced or raw.startswith(("    ", "\t")):
                continue
            if len(raw) > 1000:
                continue
            line = unicodedata.normalize("NFKC", raw).strip().lstrip("-*• ").replace("**", "")
            line = re.sub(r"^\d+\.\s+", "", line)
            if _SENSITIVE.search(line) or _INSTRUCTION.search(line):
                continue
            # Sentence breaks only; don't salvage fragments of a rejected line.
            for sentence in re.split(r"(?<=[.!?])\s+", line):
                sentence = sentence.strip().rstrip(".! ")
                for label, pattern in zip(_LABELS, _PATTERNS):
                    match = pattern.fullmatch(sentence)
                    if match:
                        fact = f"{label}: {' '.join(match[1].split())}"
                        if safe_fact(fact):
                            if len(facts) >= MAX_FACTS and _key(fact) not in facts:
                                limited = True
                            else:
                                facts.setdefault(_key(fact), fact)
                        break
    return {"facts": list(facts.values()), "limited": limited}


class _GeminiHtml(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.prompt = False
        self.parts: list[str] = []
        self.prompts: list[str] = []

    def _end(self):
        if self.prompt:
            self.prompts.append("".join(self.parts))
            self.parts.clear()
            self.prompt = False

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "div", "script", "style"}:
            self._end()

    def handle_endtag(self, tag):
        if tag == "div":
            self._end()

    def handle_data(self, data):
        if data.lstrip().startswith("Prompted "):
            self._end()
            self.prompt = True
            self.parts.append(data.lstrip()[len("Prompted "):])
        elif self.prompt:
            self.parts.append(data)


def _messages(data, gemini: bool):
    if not isinstance(data, list):
        raise InvalidImport("unsupported_export")
    for row in data:
        if not isinstance(row, dict):
            continue
        if gemini:
            title = row.get("title")
            if isinstance(title, str) and title.startswith("Prompted "):
                yield title[len("Prompted "):]
        mapping = row.get("mapping")
        if not gemini and isinstance(mapping, dict):
            for node in mapping.values():
                message = node.get("message") if isinstance(node, dict) else None
                if not isinstance(message, dict):
                    continue
                author, content = message.get("author"), message.get("content")
                if not isinstance(author, dict) or author.get("role") != "user" or not isinstance(content, dict):
                    continue
                parts = content.get("parts")
                if isinstance(parts, list):
                    yield from (part for part in parts if isinstance(part, str))
        messages = row.get("chat_messages")
        if not gemini and isinstance(messages, list):
            for message in messages:
                if isinstance(message, dict) and message.get("sender") == "human":
                    text = message.get("text")
                    if isinstance(text, str) and text:
                        yield text
                    elif isinstance(message.get("content"), list):
                        for block in message["content"]:
                            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                                yield block["text"]


def export_texts(blob: bytes):
    if len(blob) > MAX_ZIP:
        raise InvalidImport("too_large")
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ENTRIES or sum(i.file_size for i in entries) > MAX_EXPANDED:
                raise InvalidImport("too_large")
            if sum(i.compress_size for i in entries) > len(blob):
                raise InvalidImport("invalid_zip")
            seen = set()
            supported = []
            for item in entries:
                name = item.orig_filename
                path = name.rstrip("/").split("/")
                kind = stat.S_IFMT(item.external_attr >> 16)
                if (not name or len(path) > MAX_DEPTH or any(part in {"", ".", ".."} for part in path)
                        or any(c in name for c in "\\:\x00") or kind not in {0, stat.S_IFREG, stat.S_IFDIR}
                        or item.flag_bits & 1 or name.casefold() in seen
                        or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or path[-1].lower().endswith((".zip", ".tgz", ".tar", ".7z", ".rar", ".gz"))):
                    raise InvalidImport("invalid_zip")
                seen.add(name.casefold())
                gemini = any(p.casefold() in {"gemini", "gemini apps"} for p in path[:-1])
                if item.is_dir():
                    continue
                if re.fullmatch(r"conversations(?:[-_]\d+)?\.json", path[-1], re.I):
                    supported.append((item, False, False))
                elif gemini and path[-1].casefold() in {"myactivity.json", "myactivity.html"}:
                    supported.append((item, True, path[-1].lower().endswith(".html")))
            if not supported:
                raise InvalidImport("unsupported_export")
            expanded = 0
            for item, gemini, html in supported:
                with archive.open(item) as entry:
                    raw = entry.read(item.file_size + 1)
                expanded += len(raw)
                if len(raw) != item.file_size or expanded > MAX_EXPANDED:
                    raise InvalidImport("invalid_zip")
                if html:
                    parser = _GeminiHtml()
                    parser.feed(raw.decode("utf-8-sig"))
                    parser.close()
                    parser._end()
                    yield from parser.prompts
                else:
                    yield from _messages(json.loads(raw), gemini)
    except InvalidImport:
        raise
    except (zipfile.BadZipFile, ValueError, NotImplementedError, OverflowError, RecursionError, RuntimeError,
            EOFError, OSError, zlib.error) as exc:
        raise InvalidImport("invalid_zip") from exc


def _locations(home: Path, source: str):
    folder, patterns = LOCAL_SOURCES[source]
    roots = [folder]
    if source == "openclaw":
        roots += [".clawdbot", ".moltbot"]
    if source == "openbot":
        roots += ["Library/Application Support/OpenBot", "AppData/Roaming/OpenBot"]
    for relative in roots:
        root = home
        for part in relative.split("/"):
            root /= part
            if root.is_symlink():
                break
        else:
            if root.is_dir():
                yield relative, patterns


def available_sources(home: Path) -> list[str]:
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        return []
    found = []
    for name in LOCAL_SOURCES:
        for relative, _ in _locations(home, name):
            root = home / relative
            if name == "grok-bot":
                from itertools import islice
                with os.scandir(root) as entries:
                    if not any(e.name.startswith("grok-bot-export") and e.name.endswith(".json")
                               and e.is_file(follow_symlinks=False) for e in islice(entries, MAX_ENTRIES)):
                        continue
            if name == "openbot" and not (root / "openbot.db").is_file():
                continue
            found.append(name)
            break
    return found


def _grok_text(raw: bytes):
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return
    if not isinstance(data, dict) or data.get("format") != "grok-bot-export" or not isinstance(data.get("bots"), list):
        return
    for bot in data["bots"]:
        if not isinstance(bot, dict):
            continue
        for name in ("user_facts", "memories"):
            values = bot.get(name)
            if isinstance(values, list):
                yield from (value for value in values if isinstance(value, str))


def _openbot_text(raw: bytes):
    # Only the shipped memory projection, never credentials, instructions, or
    # OpenBot configuration. No write, no sidecar, no SQLite extension.
    with contextlib.closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        calls = 0

        def budget():
            nonlocal calls
            calls += 1
            return int(calls > 1000)

        db.set_progress_handler(budget, 1000)
        try:
            db.deserialize(raw)
            exists = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' "
                                "AND name='projection_agent_memories'").fetchone()
            if exists:
                for (text,) in db.execute("SELECT substr(text, 1, ?) FROM projection_agent_memories LIMIT ?",
                                          (MAX_TEXT, MAX_ENTRIES)):
                    if isinstance(text, str):
                        yield text
        except (sqlite3.Error, UnicodeError) as exc:
            raise InvalidImport("local_unavailable") from exc


def local_texts(home: Path, source: str):
    if __package__:
        from .import_markdown import extract_markdown_entries
    else:
        from import_markdown import extract_markdown_entries

    # Walk only fixed path components with dir_fd + nofollow, not glob's
    # symlink-following traversal. Bounded even when a tree is very large.
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise InvalidImport("local_unavailable")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    dirs = flags | os.O_DIRECTORY
    visited = 0
    total = 0

    def read(fd, parts):
        nonlocal visited, total
        import fnmatch
        with os.scandir(fd) as entries:
            for entry in entries:
                visited += 1
                if visited > MAX_ENTRIES:
                    raise InvalidImport("too_large")
                if not fnmatch.fnmatchcase(entry.name, parts[0]):
                    continue
                try:
                    if len(parts) > 1 and entry.is_dir(follow_symlinks=False):
                        child = os.open(entry.name, dirs, dir_fd=fd)
                        try:
                            yield from read(child, parts[1:])
                        finally:
                            os.close(child)
                    elif len(parts) == 1 and entry.is_file(follow_symlinks=False):
                        child = os.open(entry.name, flags, dir_fd=fd)
                        cap = MAX_ZIP if source in {"grok-bot", "openbot"} else MAX_TEXT
                        with os.fdopen(child, "rb") as file:
                            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                                continue
                            raw = file.read(cap + 1)
                        total += len(raw)
                        if len(raw) > cap or total > MAX_EXPANDED:
                            raise InvalidImport("too_large")
                        if source == "grok-bot":
                            yield from _grok_text(raw)
                        elif source == "openbot":
                            yield from _openbot_text(raw)
                        else:
                            text = raw.decode("utf-8-sig", "replace")
                            if text.startswith("---"):
                                text = re.sub(r"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", "", text,
                                              count=1, flags=re.DOTALL)
                            yield from extract_markdown_entries(text, include_headings=False)
                except OSError:
                    continue

    for relative, patterns in _locations(home, source):
        fd = os.open(home, dirs)
        try:
            for component in relative.split("/"):
                child = os.open(component, dirs, dir_fd=fd)
                os.close(fd)
                fd = child
            for pattern in patterns:
                yield from read(fd, pattern.split("/"))
        except OSError:
            continue
        finally:
            os.close(fd)
