"""Read-only adapters for agents besides Codex.

The transcript format is not a public API. Read only what the dashboard shows
(folder, title, last turn state, final answer), never tool output or reasoning,
never write, and fail per source: one unreadable agent must not hide the others.

New direct readers implement the same contract (agent, label, limitation,
sessions(now), result(id), resume(id), and their own session-ID prefix) and are
registered in READER_FACTORIES; the merge layer needs no changes.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime
from itertools import chain
from pathlib import Path

from .data import CodexReader, Unavailable, display_title, finite_timestamp, match_root, readonly_uri

HEAD_BYTES = 256 * 1024
TAIL_BYTES = 512 * 1024
# A transcript can be arbitrarily large; never read more than this from disk
# for one pass, even when a single record spans the window boundaries.
MAX_TRANSCRIPT_BYTES = 2 * 1024 * 1024
# A Claude Code turn leaves no "in progress" flag. A transcript that has not
# been written for this long is reported as unknown, not as still running.
RUNNING_WINDOW = 1800
DONE_STOPS = {"end_turn", "stop_sequence", "max_tokens"}
INTERRUPTED = "[Request interrupted by user"
SESSION_ID = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{7,63}$")
FRACTION = re.compile(r"\.(\d+)")


class Absent(Unavailable):
    """The agent is not installed on this computer. Not an error to report."""


def enabled_sources():
    """Codex by default; opt in to other direct readers via SCX_SOURCES."""
    raw = (os.environ.get("SCX_SOURCES") or "").strip()
    known = ("codex", *READER_FACTORIES)
    names = [s.strip() for s in raw.split(",")] if raw else ["codex"]
    return tuple(s for s in names if s in known)


def window_seconds():
    try:
        return max(1.0, float(os.environ.get("SCX_DAYS", "30"))) * 86400
    except ValueError:
        return 30 * 86400


def epoch(value):
    """ISO 8601 (Z, offsets, 2–9 fraction digits) → seconds; Python 3.9 compatible."""
    if not isinstance(value, str) or not value:
        return None
    text = FRACTION.sub(lambda m: "." + m.group(1).ljust(6, "0")[:6], value.strip().replace("Z", "+00:00"), count=1)
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


# ---------- Claude Code ----------

def claude_dirs():
    """Claude Code config folders: CLAUDE_CONFIG_DIR and ~/.claude."""
    raw = os.environ.get("SCX_CLAUDE_DIRS")
    if raw is not None:
        candidates = [p for p in raw.split(os.pathsep) if p]
    else:
        candidates = [os.environ.get("CLAUDE_CONFIG_DIR") or "", str(Path.home() / ".claude")]
    seen, out = set(), []
    for value in candidates:
        if not value:
            continue
        path = Path(value).expanduser()
        real = os.path.realpath(path)
        if real in seen or not (path / "projects").is_dir():
            continue
        seen.add(real)
        out.append(path)
    return out


def default_claude_dir():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


# Records the dashboard reads. Transcripts are mostly API request/response
# bookkeeping; skipping those lines before JSON decoding keeps a cold scan of
# thousands of sessions to about a second.
WANTED = re.compile(rb'"type"\s*:\s*"(?:user|assistant|ai-title|custom-title|summary|last-prompt)"')


def records(blob, reverse=False):
    """Wanted records of a byte range, lazily, newest first when reverse."""
    lines = blob.split(b"\n")
    for line in reversed(lines) if reverse else lines:
        if not WANTED.search(line):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue  # partial line at a read boundary, or one being appended
        if isinstance(record, dict):
            yield record


def read_blobs(path, size):
    """The head and the tail of a transcript; large files are never read whole."""
    with open(path, "rb") as fh:
        head = fh.read(HEAD_BYTES)
        tail = head
        if size > HEAD_BYTES:
            fh.seek(max(HEAD_BYTES, size - TAIL_BYTES))
            tail = fh.read(TAIL_BYTES)
    return head, tail


def read_transcript(path, size):
    """The whole transcript when small, otherwise at most the newest 2 MB."""
    with open(path, "rb") as fh:
        if size > MAX_TRANSCRIPT_BYTES:
            fh.seek(size - MAX_TRANSCRIPT_BYTES)
        return fh.read(MAX_TRANSCRIPT_BYTES)


def is_main(record):
    return record.get("type") in ("user", "assistant") and not record.get("isSidechain") and not record.get("isMeta")


def content_of(record):
    message = record.get("message")
    return message.get("content") if isinstance(message, dict) else None


def message_of(record):
    message = record.get("message")
    return message if isinstance(message, dict) else {}


def text_of(record):
    content = content_of(record)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def is_prompt(record):
    """A message the user typed, not a tool result returned to the model."""
    if record.get("type") != "user" or not is_main(record):
        return False
    content = content_of(record)
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return False
    return bool(text_of(record).strip())


TITLES = (("custom-title", "customTitle"), ("ai-title", "aiTitle"), ("summary", "summary"))


def tail_facts(blob):
    """Newest first: the last main message, the last typed prompt, the latest titles."""
    last = prompt = None
    titles, last_prompt = {}, ""
    for record in records(blob, reverse=True):
        kind = record.get("type")
        field = dict(TITLES).get(kind)
        if field:
            value = record.get(field)
            if kind not in titles and isinstance(value, str) and value.strip():
                titles[kind] = value
        elif kind == "last-prompt":
            last_prompt = last_prompt or (record.get("lastPrompt") if isinstance(record.get("lastPrompt"), str) else "")
        elif is_main(record):
            last = last or record
            prompt = prompt or (record if is_prompt(record) else None)
        if last and prompt and titles:
            break
    return last, prompt, titles, last_prompt


def head_facts(blob):
    """Oldest first: the session id, its folder and the first typed prompt."""
    session_id = cwd = first = None
    for record in records(blob):
        if not is_main(record):
            continue
        session_id = session_id or (record.get("sessionId") if isinstance(record.get("sessionId"), str) else None)
        cwd = cwd or (record.get("cwd") if isinstance(record.get("cwd"), str) else None)
        if first is None and is_prompt(record) and not text_of(record).lstrip().startswith("<"):
            first = text_of(record)
        if session_id and cwd and first:
            break
    return session_id, cwd, first


def turn_status(last, mtime, now):
    if last.get("type") == "assistant":
        if last.get("isApiErrorMessage"):
            return "failed"
        if message_of(last).get("stop_reason") in DONE_STOPS:
            return "completed"
    elif INTERRUPTED in text_of(last):
        return "interrupted"
    return "running" if now - mtime < RUNNING_WINDOW else "unknown"


def native_status(last):
    if last.get("type") == "assistant":
        return message_of(last).get("stop_reason") or "streaming"
    return "interrupted" if INTERRUPTED in text_of(last) else "awaiting-model"


def summarize(head, tail, mtime, now):
    last, prompt, titles, last_prompt = tail_facts(tail)
    if last is None:
        return None  # metadata-only stub: the session was opened but never used
    session_id, cwd, first = head_facts(head)
    session_id = session_id or last.get("sessionId") or ""
    cwd = cwd or last.get("cwd") or ""
    if not isinstance(session_id, str) or not SESSION_ID.match(session_id) or not isinstance(cwd, str) or not cwd:
        return None
    title = next((titles[kind] for kind, _ in TITLES if kind in titles), None) or first or last_prompt
    status = turn_status(last, mtime, now)
    return {
        "sessionId": session_id, "cwd": cwd, "title": display_title(title),
        "status": status, "nativeStatus": native_status(last), "turnId": last.get("uuid"),
        "updatedAt": int(mtime), "startedAt": epoch(prompt.get("timestamp")) if prompt else None,
        "completedAt": epoch(last.get("timestamp")) if status == "completed" else None,
    }


def final_answer(blob):
    """The latest assistant text after the last typed prompt; never tool output or thinking."""
    for record in records(blob, reverse=True):
        if not is_main(record):
            continue
        if is_prompt(record):
            return ""
        if record.get("type") == "assistant" and text_of(record).strip():
            return text_of(record).strip()
    return ""


class ClaudeReader:
    agent, label = "claude", "Claude Code"
    limitation = ("Claude Code 会话没有阅读状态，不计入未读；回合是否在运行只能从会话文件最近 30 分钟有无写入判断，"
                  "更久没有动静显示状态未知。点击会话在终端里恢复对话。")
    PREFIX = "claude:"

    def __init__(self, dirs=None):
        self.dirs = dirs
        self.cache = {}
        self.index = {}
        self.lock = threading.Lock()

    def local_id(self, session_id):
        return session_id[len(self.PREFIX):] if session_id.startswith(self.PREFIX) else session_id

    def sessions(self, now):
        dirs = self.dirs if self.dirs is not None else claude_dirs()
        if not dirs:
            raise Absent("没有发现 Claude Code 会话目录")
        found = {}
        cutoff = now - window_seconds()
        with self.lock:
            for config in dirs:
                try:
                    paths = Path(config).glob("projects/*/*.jsonl")
                    for path in paths:
                        row = self.read(path, cutoff, now)
                        if row and (row["sessionId"] not in found or row["updatedAt"] > found[row["sessionId"]][0]["updatedAt"]):
                            found[row["sessionId"]] = (row, path, Path(config))
                except OSError as exc:
                    raise Unavailable("Claude Code 会话目录暂不可读取：" + str(exc)) from exc
            self.index = {sid: (path, config, row["cwd"]) for sid, (row, path, config) in found.items()}
        return [dict(row, id=self.PREFIX + sid) for sid, (row, _, _) in found.items()]

    def read(self, path, cutoff, now):
        try:
            stat = path.stat()
        except OSError:
            return None
        if stat.st_mtime < cutoff:
            return None
        key = (stat.st_size, stat.st_mtime_ns)
        cached = self.cache.get(path)
        # Unchanged files are not re-read; a running turn is re-checked because
        # it turns into unknown once the file stays quiet long enough.
        if cached and cached[0] == key and (cached[1] is None or cached[1]["status"] != "running"):
            return cached[1]
        try:
            head, tail = read_blobs(path, stat.st_size)
            row = summarize(head, tail, stat.st_mtime, now)
            if row is None and tail is not head:
                # The last record is longer than the tail window: re-read the
                # transcript up to a hard byte cap.
                whole = read_transcript(path, stat.st_size)
                row = summarize(whole, whole, stat.st_mtime, now)
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            return None  # one malformed or unreadable transcript must not hide the rest
        self.cache[path] = (key, row)
        return row

    def result(self, session_id):
        found = self.index.get(self.local_id(session_id))
        if not found:
            raise ValueError("会话不存在或不属于已识别的项目")
        path = found[0]
        try:
            size = path.stat().st_size
            head, tail = read_blobs(path, size)
            text = final_answer(tail)
            if not text and tail is not head:
                text = final_answer(read_transcript(path, size))  # the answer is longer than the tail window
        except OSError as exc:
            raise Unavailable("Claude Code 会话文件暂不可读取：" + str(exc)) from exc
        if not text:
            return {"text": "本轮尚无最终答复，可以打开原对话查看进展。", "truncated": False}
        return {"text": text[:16000], "truncated": len(text) > 16000}

    def resume(self, session_id):
        sid = self.local_id(session_id)
        found = self.index.get(sid)
        if not found or not SESSION_ID.match(sid):
            return None
        _, config, cwd = found
        env = ""
        if os.path.realpath(config) != os.path.realpath(default_claude_dir()):
            env = "CLAUDE_CONFIG_DIR=" + shlex.quote(str(config)) + " "
        return {"command": f"cd {shlex.quote(cwd)} && {env}claude --resume {sid}", "runnable": True}


# ---------- Qoder ----------

QODER_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE | re.ASCII)
QODER_RECORD_TYPES = ("user", "assistant", "system", "progress", "attachment")
QODER_STATES = ("completed", "failed", "interrupted")
QODER_SOURCE_ERRORS = (OSError, sqlite3.Error, TypeError, ValueError, RuntimeError)
QODER_NO_ANSWER = "本轮暂无可读取的助手答复。"
QODER_TITLE_FIELDS = dict(TITLES)

# Older desktop rows keep the role in the JSON payload. Voice messages are
# stored alongside the main conversation.
QODER_ROLE = """COALESCE(m.role, json_extract(
    CASE WHEN json_valid(m.payload_json) THEN m.payload_json ELSE '{}' END, '$.role'))"""
QODER_LATEST = f"""
    SELECT s.session_id, s.title, s.cwd, s.created_at, s.updated_at,
           s.archived, s.archived_at, s.deleted_at,
           m.turn_id, m.sequence, m.status, {QODER_ROLE} AS role,
           m.turn_started_at, m.updated_at AS message_updated_at
    FROM chat_sessions AS s
    LEFT JOIN chat_session_messages AS m ON m.rowid = (
        SELECT m.rowid FROM chat_session_messages AS m
        WHERE m.session_id = s.session_id AND s.archived = 0
          AND s.archived_at IS NULL AND s.deleted_at IS NULL
          AND COALESCE(m.message_stream, '') <> 'voice'
          AND {QODER_ROLE} IN ('user', 'assistant')
          AND ({QODER_ROLE} = 'assistant' OR COALESCE(m.has_visible_content, 1) <> 0)
        ORDER BY m.sequence DESC, m.rowid DESC LIMIT 1
    )
"""


def qoder_timestamp(value):
    stamp = finite_timestamp(value)
    if stamp is not None:
        # Desktop message timestamps are millisecond epochs. Session timestamps
        # can also be ISO strings or SQLite's UTC timestamp strings.
        return stamp / 1000 if abs(stamp) >= 100_000_000_000 else stamp
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?", value):
        value += "Z"
    try:
        return epoch(value)
    except (OverflowError, OSError):
        return None


def qoder_cwd(value):
    return isinstance(value, str) and "\0" not in value and os.path.isabs(value)


def qoder_session(sid, cwd, title, status, native, turn, updated, started, completed):
    return {
        "id": "qoder:" + sid, "cwd": cwd, "title": display_title(title),
        "status": status, "nativeStatus": native, "turnId": turn,
        "updatedAt": updated, "startedAt": started,
        "completedAt": completed if status == "completed" else None,
    }


def qoder_json(blob):
    try:
        item = json.loads(blob)
    except (ValueError, RecursionError):
        return {}
    return item if isinstance(item, dict) else {}


def qoder_text(content):
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "\n".join(
            block["text"] for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ).strip()
    return ""


def qoder_main(record):
    return (is_main(record) and isinstance(record.get("message"), dict)
            and not record.get("teamName") and not record.get("isCompactSummary"))


def qoder_prompt(record):
    if record.get("type") != "user" or not qoder_main(record):
        return ""
    content = content_of(record)
    if isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "tool_result" for block in content
    ):
        return ""
    text = qoder_text(content)
    return "" if text.startswith((INTERRUPTED, "[live-thinking-handoff:", "<local-command-", "<system-reminder>")) else text


def qoder_transcript(path, size):
    """Read the head and newest records, expanding the tail within a 2 MiB budget."""
    with path.open("rb") as source:
        head = source.read(HEAD_BYTES)
        if size <= HEAD_BYTES:
            return qoder_records(head, path.stem)
        start = max(len(head), size - TAIL_BYTES)
        source.seek(start)
        tail = source.read(size - start)
        if start == len(head):
            return qoder_records(head + tail, path.stem)
        parsed = qoder_records(head, path.stem, tail)
        _, branch, _, complete = parsed
        if branch and (complete or size > MAX_TRANSCRIPT_BYTES) and any(qoder_prompt(item) for item in branch):
            return parsed
        # A long line or an older active leaf can fall outside the normal tail.
        end_of_gap = start
        start = max(len(head), end_of_gap - (MAX_TRANSCRIPT_BYTES - len(head) - len(tail)))
        source.seek(start)
        tail = source.read(end_of_gap - start) + tail
        return qoder_records(head + tail, path.stem) if start == len(head) else qoder_records(head, path.stem, tail)


def qoder_records(head, sid, tail=None):
    def entries(blob):
        for line in blob.split(b"\n"):
            item = qoder_json(line)
            if item.get("sessionId", item.get("session_id")) == sid:
                yield item

    first = list(entries(head))
    recent = first if tail is None else list(entries(tail))
    by_id, titles = {}, {}
    active = False
    leaf = None
    for item in first if tail is None else chain(first, recent):
        kind = item.get("type")
        if not isinstance(kind, str):
            continue
        if kind in QODER_TITLE_FIELDS:
            title = item.get(QODER_TITLE_FIELDS[kind])
            if isinstance(title, str) and title.strip():
                titles[kind] = title
        ident = item.get("uuid")
        if kind in QODER_RECORD_TYPES and isinstance(ident, str) and ident:
            by_id[ident] = item
    for item in recent:
        if item.get("type") == "active-leaf" and ("leafUuid" in item or "leaf_uuid" in item):
            candidate = item.get("leafUuid", item.get("leaf_uuid"))
            if candidate is None or isinstance(candidate, str):
                active, leaf = True, candidate
    if not active:
        leaf = next((item.get("uuid") for item in reversed(recent)
                     if qoder_main(item) and isinstance(item.get("uuid"), str)), None)
    branch, seen = [], set()
    while isinstance(leaf, str) and leaf in by_id and leaf not in seen:
        seen.add(leaf)
        item = by_id[leaf]
        if qoder_main(item):
            branch.append(item)
        leaf = item.get("logicalParentUuid") if item.get("subtype") == "compact_boundary" else None
        leaf = leaf or item.get("parentUuid")
    # An explicit leaf outside the bytes we read must not select a sibling.
    title = next((titles[kind] for kind, _ in TITLES if kind in titles), None)
    return first, branch, title, leaf is None


def qoder_cli_status(last):
    if last is None:
        return "unknown", None
    if last.get("type") == "assistant":
        stop = message_of(last).get("stop_reason")
        if last.get("isApiErrorMessage") is True:
            return "failed", "api-error"
        if isinstance(stop, str):
            if stop in DONE_STOPS:
                return "completed", stop
            if stop in ("interrupted", "cancelled"):
                return "interrupted", stop
            if stop in ("failed", "error"):
                return "failed", stop
            return "unknown", stop
    elif qoder_text(content_of(last)).startswith(INTERRUPTED):
        return "interrupted", "interrupted"
    return "unknown", None


class QoderReader:
    agent, label = "qoder", "Qoder"
    limitation = "Qoder 会话不接入 Codex 阅读状态。只有能找到 CLI 会话记录时，才可在终端恢复对话。"
    PREFIX = "qoder:"

    def __init__(self):
        database = os.environ.get("SCX_QODER_DB", "~/Library/Application Support/com.qoder.app.stable/main.sqlite")
        projects = os.environ.get("SCX_QODER_DIRS", "~/.qoder/projects")
        self.database = Path(database) if database else None
        self.projects = [Path(path) for path in dict.fromkeys(projects.split(os.pathsep)) if path]
        self.index = {}
        self.cli_cache = {}
        self.lock = threading.Lock()

    def connect(self):
        conn = sqlite3.connect(readonly_uri(self.database.expanduser()), uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        return conn

    def desktop_sessions(self):
        rows, hidden = {}, set()
        with closing(self.connect()) as conn:
            for row in conn.execute(QODER_LATEST):
                sid = row["session_id"]
                if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
                    continue
                if row["archived"] or row["archived_at"] is not None or row["deleted_at"] is not None:
                    hidden.add(sid)
                    continue
                if not qoder_cwd(row["cwd"]) or not isinstance(row["title"], str):
                    continue
                native = row["status"] if isinstance(row["status"], str) else None
                status = "unknown"
                if native in QODER_STATES and (row["role"] == "assistant" or native != "completed"):
                    status = native
                created = qoder_timestamp(row["created_at"])
                rows[sid] = qoder_session(
                    sid, row["cwd"], row["title"], status, native, row["turn_id"],
                    qoder_timestamp(row["updated_at"]) or created or 0.0,
                    qoder_timestamp(row["turn_started_at"]) or created,
                    qoder_timestamp(row["message_updated_at"]),
                )
        return rows, hidden

    def cli_sessions(self, root, cache):
        for path in root.glob("*/*.jsonl"):
            sid = path.stem
            if not QODER_ID.fullmatch(sid):
                continue
            try:
                file_stat = path.stat()
                if not stat.S_ISREG(file_stat.st_mode):
                    continue
                key = file_stat.st_size, file_stat.st_mtime_ns
                cached = cache.get(path) or self.cli_cache.get(path)
                row = cached[1] if cached and cached[0] == key else self.cli_row(path, sid, file_stat)
            except FileNotFoundError:
                continue  # Qoder can remove or rename a transcript while we scan.
            cache[path] = key, row
            if row is not None:
                yield sid, path, row

    @staticmethod
    def cli_row(path, sid, file_stat):
        head, branch, title, complete = qoder_transcript(path, file_stat.st_size)
        last = branch[0] if branch else None
        metadata = [item for item in head if qoder_main(item)]
        cwd = next((item["cwd"] for item in chain(branch, metadata) if qoder_cwd(item.get("cwd"))), None)
        if not cwd:
            return None
        prompt = next((item for item in branch if qoder_prompt(item)), None)
        prompts = reversed(branch) if complete and branch else chain(metadata, reversed(branch))
        first = next((text for item in prompts if (text := qoder_prompt(item))), None)
        status, native = qoder_cli_status(last)
        updated = qoder_timestamp(last.get("timestamp")) if last else None
        return qoder_session(
            sid, cwd, title or first, status, native, last.get("uuid") if last else None,
            updated or file_stat.st_mtime, qoder_timestamp(prompt.get("timestamp")) if prompt else None, updated,
        )

    def sessions(self, now):
        with self.lock:
            desktop, hidden, cli, cli_cache = {}, set(), {}, {}
            errors, available = [], False
            if self.database is not None:
                try:
                    self.database.expanduser().stat()
                    desktop, hidden = self.desktop_sessions()
                    available = True
                except FileNotFoundError:
                    pass
                except QODER_SOURCE_ERRORS as exc:
                    errors.append(("Qoder 桌面数据库暂不可读取", exc))
            for directory in self.projects:
                try:
                    root = directory.expanduser()
                    if not stat.S_ISDIR(root.stat().st_mode):
                        raise NotADirectoryError
                    rows = list(self.cli_sessions(root, cli_cache))
                    available = True
                    for sid, path, row in rows:
                        if sid not in hidden and (sid not in cli or row["updatedAt"] > cli[sid][1]["updatedAt"]):
                            cli[sid] = path, row, root
                except FileNotFoundError:
                    continue
                except QODER_SOURCE_ERRORS as exc:
                    errors.append(("Qoder CLI 会话目录暂不可读取", exc))
            self.cli_cache = cli_cache
            if not available:
                self.index = {}
                if errors:
                    message, cause = errors[0]
                    raise Unavailable(message) from cause
                raise Absent("没有发现 Qoder 数据库或 CLI 会话目录")
            self.index = {sid: (sid in desktop, cli.get(sid)) for sid in desktop.keys() | cli.keys()}
            return list(({sid: entry[1] for sid, entry in cli.items()} | desktop).values())

    def desktop_result(self, sid):
        with closing(self.connect()) as conn:
            latest = conn.execute(QODER_LATEST + " WHERE s.session_id = ?", (sid,)).fetchone()
            if not latest or latest["archived"] or latest["archived_at"] is not None or latest["deleted_at"] is not None:
                raise ValueError("会话不存在或已归档")
            if latest["sequence"] is None or (latest["turn_id"] is None and latest["role"] != "assistant"):
                return "", False
            rows = conn.execute(f"""
                SELECT substr(CAST(m.payload_json AS BLOB), 1, ?) AS payload
                FROM chat_session_messages AS m
                WHERE m.session_id = ? AND m.turn_id IS ?
                  AND m.sequence <= ? AND (? IS NOT NULL OR m.sequence = ?)
                  AND {QODER_ROLE} = 'assistant' AND COALESCE(m.has_visible_content, 1) <> 0
                  AND COALESCE(m.message_stream, '') <> 'voice'
                ORDER BY m.sequence DESC, m.rowid DESC
            """, (MAX_TRANSCRIPT_BYTES + 1, sid, latest["turn_id"], latest["sequence"],
                  latest["turn_id"], latest["sequence"]))
            for row in rows:
                payload = row["payload"]
                if payload and len(payload) > MAX_TRANSCRIPT_BYTES:
                    return "", True
                record = qoder_json(payload or b"")
                answer = qoder_text(record.get("parts", record.get("text")))
                if answer:
                    return answer, False
        return "", False

    def result(self, session_id):
        sid = session_id.removeprefix(self.PREFIX)
        found = self.index.get(sid)
        if found is None:
            raise ValueError("会话不存在或不属于已识别的项目")
        desktop, cli = found
        truncated = False
        if desktop:
            try:
                text, truncated = self.desktop_result(sid)
            except (OSError, sqlite3.Error, TypeError) as exc:
                raise Unavailable("Qoder 桌面答复暂不可读取") from exc
        else:
            path = cli[0]
            try:
                _, branch, _, _ = qoder_transcript(path, path.stat().st_size)
            except QODER_SOURCE_ERRORS as exc:
                raise Unavailable("Qoder CLI 答复暂不可读取") from exc
            text = ""
            for item in branch:
                if qoder_prompt(item):
                    break
                if item.get("type") == "assistant" and item.get("isApiErrorMessage") is not True:
                    text = qoder_text(content_of(item))
                    if text:
                        break
        return {"text": text[:16000] or QODER_NO_ANSWER, "truncated": truncated or len(text) > 16000}

    def resume(self, session_id):
        sid = session_id.removeprefix(self.PREFIX)
        found = self.index.get(sid)
        if not QODER_ID.fullmatch(sid) or not found or not found[1]:
            return None
        path, row, root = found[1]
        config = ""
        try:
            if not path.is_file():
                return None
            if root.name == "projects":
                config_root = root.resolve().parent
                if config_root != (Path.home() / ".qoder").resolve():
                    config = f" --config-dir {shlex.quote(str(config_root))}"
        except (OSError, RuntimeError):
            return None
        command = f"qodercli{config} --cwd {shlex.quote(row['cwd'])} --resume {sid}"
        return {"command": command, "terminal": True, "runnable": True}


# ---------- Kimi Code and Devin CLI ----------

TERMINAL_STATES = {
    "completed": "completed", "failed": "failed", "error": "failed",
    "interrupted": "interrupted", "cancelled": "interrupted", "canceled": "interrupted",
}
RESULT_CHARS = 16_000


def local_id(session_id, prefix):
    sid = session_id[len(prefix):] if session_id.startswith(prefix) else ""
    return sid if SESSION_ID.fullmatch(sid) else None


def direct_session(agent, sid, cwd, title, status, native, turn, updated, started, ended):
    return {
        "id": f"{agent}:{sid}", "cwd": cwd, "title": title,
        "status": status, "nativeStatus": native, "turnId": turn,
        "updatedAt": updated, "startedAt": started,
        "completedAt": ended if status == "completed" else None,
    }


def resume_command(cli, fallback, flag, sid, cwd):
    executable = shutil.which(cli)
    if executable is None:
        path = Path(fallback).expanduser()
        executable = str(path) if path.is_file() and os.access(path, os.X_OK) else cli
    command = f"cd {shlex.quote(cwd)} && {shlex.quote(executable)} {flag} {shlex.quote(sid)}"
    return {"command": command, "terminal": True, "runnable": executable != cli}


def as_object(value):
    return value if isinstance(value, dict) else {}


def kimi_wire(path, size):
    with path.open("rb") as source:
        if size <= MAX_TRANSCRIPT_BYTES:
            return b"", source.read(size)
        head = source.read(HEAD_BYTES)
        # Include the preceding byte in the budget so a record at the exact
        # tail boundary is kept while a partial record is discarded.
        tail_size = MAX_TRANSCRIPT_BYTES - len(head)
        source.seek(size - tail_size)
        tail = source.read(tail_size)
    return head.rpartition(b"\n")[0], tail.partition(b"\n")[2]


def kimi_events(blob):
    for line in blob.split(b"\n"):
        event = qoder_json(line)
        if event and event.get("agentId") in (None, "main"):
            yield event


def kimi_prompt(event):
    if event.get("type") == "turn.prompt" and as_object(event.get("origin")).get("kind") == "user":
        return qoder_text(event.get("input"))
    if event.get("type") == "agent.message.appended":
        envelope = as_object(event.get("message"))
        message = as_object(envelope.get("message"))
        origin = as_object(as_object(envelope.get("meta")).get("origin"))
        if message.get("role") == "user" and origin.get("kind") == "user":
            return qoder_text(message.get("content"))
    return ""


class KimiReader:
    agent, label = "kimi", "Kimi"
    limitation = "Kimi 会话不接入 Codex 阅读状态。超长记录仅读取文件头尾，缺少明确结束事件时显示状态未知。"
    PREFIX = "kimi:"

    def __init__(self):
        roots = os.environ.get("SCX_KIMI_DIRS", "~/.kimi-code/sessions")
        self.roots = [Path(path) for path in dict.fromkeys(roots.split(os.pathsep)) if path]
        self.index = {}
        self.cache = {}
        self.lock = threading.Lock()

    def read(self, directory, cache=None):
        state_path = directory / "state.json"
        wire_path = directory / "agents" / "main" / "wire.jsonl"
        try:
            state_stat = state_path.stat()
            wire_stat = wire_path.stat()
            if (not stat.S_ISREG(state_stat.st_mode) or not stat.S_ISREG(wire_stat.st_mode)
                    or state_stat.st_size > MAX_TRANSCRIPT_BYTES):
                return None
            if cache is None:
                state = self.parse_state(state_path, state_stat)
            else:
                state = self.cached_file(state_path, state_stat, self.parse_state, cache)
            sid, cwd = state.get("id"), state.get("cwd")
            if (not isinstance(sid, str) or not SESSION_ID.fullmatch(sid) or state.get("archived")
                    or not qoder_cwd(cwd)):
                return None
            if cache is None:
                wire = self.parse_wire(wire_path, wire_stat, include_answer=True)
            else:
                wire = self.cached_file(wire_path, wire_stat, self.parse_wire, cache)
        except (FileNotFoundError, NotADirectoryError):
            return None

        prompt, turn, started, ended, native, answer = wire
        native_title = state.get("title")
        title = display_title(native_title) if isinstance(native_title, str) and native_title.strip() else prompt
        status = "completed" if native == "done" else TERMINAL_STATES.get(native, "unknown")
        created = qoder_timestamp(state.get("createdAt"))
        updated = qoder_timestamp(state.get("updatedAt")) or wire_stat.st_mtime
        row = direct_session(self.agent, sid, cwd, title, status, native, turn, max(updated, ended or updated),
                             started if turn is not None else created, ended)
        return row, answer, wire_stat.st_size > MAX_TRANSCRIPT_BYTES

    def cached_file(self, path, file_stat, parse, cache):
        key = file_stat.st_size, file_stat.st_mtime_ns
        entry = cache.get(path) or self.cache.get(path)
        if entry is None or entry[0] != key:
            entry = key, parse(path, file_stat)
        cache[path] = entry
        return entry[1]

    @staticmethod
    def parse_state(path, file_stat):
        with path.open("rb") as source:
            state = qoder_json(source.read(file_stat.st_size))
        return {field: state.get(field) for field in ("id", "cwd", "archived", "title", "createdAt", "updatedAt")}

    @staticmethod
    def parse_wire(path, file_stat, include_answer=False):
        head, tail = kimi_wire(path, file_stat.st_size)
        prompt = next((text for event in kimi_events(head) if (text := kimi_prompt(event))), None)
        turn = started = ended = native = None
        answer = ""
        for event in kimi_events(tail):
            kind = event.get("type")
            turn_id = event.get("turnId")
            stamp = qoder_timestamp(event.get("time"))
            prompt = prompt or kimi_prompt(event)
            if kind in ("turn.prompt", "agent.turn.started"):
                if turn_id != turn or started is None:
                    started = stamp
                turn, ended, native, answer = turn_id, None, None, ""
            elif kind in ("turn.ended", "agent.turn.ended") and (turn is None or turn_id == turn):
                reason = event.get("reason") if kind == "turn.ended" else event.get("outcome")
                if isinstance(reason, str):
                    turn, ended, native = turn_id, stamp, reason
            elif include_answer and kind == "agent.message.appended":
                envelope = as_object(event.get("message"))
                message = as_object(envelope.get("message"))
                if message.get("role") == "assistant":
                    answer = qoder_text(message.get("content")) or answer
        return display_title(prompt), turn, started, ended, native, answer

    def sessions(self, now):
        with self.lock:
            entries, cache, available, error = {}, {}, False, None
            for directory in self.roots:
                try:
                    root = directory.expanduser()
                    if not stat.S_ISDIR(root.stat().st_mode):
                        raise NotADirectoryError
                    rows = []
                    for path in root.glob("wd_*/session_*"):
                        if (record := self.read(path, cache)) is not None:
                            rows.append((path, record[0]))
                    available = True
                    for path, row in rows:
                        previous = entries.get(row["id"])
                        if previous is None or row["updatedAt"] > previous[1]["updatedAt"]:
                            entries[row["id"]] = path, row
                except FileNotFoundError:
                    continue
                except QODER_SOURCE_ERRORS as exc:
                    error = exc
            self.cache = cache
            self.index = entries
            if not available:
                if error is not None:
                    raise Unavailable("Kimi 会话目录暂不可读取") from error
                raise Absent("没有发现 Kimi 会话目录")
            return [row for _, row in entries.values()]

    def result(self, session_id):
        found = self.index.get(session_id)
        if not found:
            raise ValueError("会话不存在或不属于已识别的项目")
        try:
            record = self.read(found[0])
        except QODER_SOURCE_ERRORS as exc:
            raise Unavailable("Kimi 答复暂不可读取") from exc
        if record is None or record[0]["id"] != session_id:
            raise ValueError("会话不存在或已归档")
        _, answer, bounded = record
        return {"text": answer[:RESULT_CHARS] or QODER_NO_ANSWER,
                "truncated": len(answer) > RESULT_CHARS or (not answer and bounded)}

    def resume(self, session_id):
        sid = local_id(session_id, self.PREFIX)
        found = self.index.get(session_id)
        if sid and found:
            return resume_command("kimi", "~/.kimi-code/bin/kimi", "--session", sid, found[1]["cwd"])
        return None


DEVIN_SESSIONS = """
    SELECT id, working_directory, title, created_at, last_activity_at, main_chain_id
    FROM sessions WHERE hidden = 0
"""
DEVIN_NODE = """
    SELECT parent_node_id, created_at,
           json_extract(message, '$.role') AS role,
           json_type(message, '$.metadata.is_user_input') AS user_input,
           json_extract(message, '$.metadata.finish_reason') AS reason,
           json_extract(message, '$.metadata.created_at') AS message_time,
           COALESCE(json_array_length(message, '$.tool_calls'), 0) AS tool_calls,
           CASE WHEN json_extract(message, '$.role') IN ('user', 'assistant')
                     AND json_type(message, '$.content') = 'text'
                THEN substr(trim(json_extract(message, '$.content'), char(9, 10, 11, 12, 13, 32)), 1, ?) END AS text
    FROM (
        SELECT parent_node_id, created_at,
               CASE WHEN json_valid(chat_message) THEN chat_message END AS message
        FROM message_nodes WHERE session_id = ? AND node_id = ?
    )
"""


class DevinReader:
    agent, label = "devin", "Devin"
    limitation = "Devin 会话不接入 Codex 阅读状态。状态与答复来自当前会话分支，缺少明确结束证据时显示状态未知。"
    PREFIX = "devin:"

    def __init__(self):
        database = os.environ.get("SCX_DEVIN_DB", "~/.local/share/devin/cli/sessions.db")
        self.database = Path(database) if database else None
        self.cache = {}
        self.database_stamp = None
        self.rows = []
        self.lock = threading.Lock()

    def database_signature(self):
        if self.database is None:
            raise Absent("没有发现 Devin 会话数据库")
        path = self.database.expanduser().resolve()
        try:
            main = path.stat()
        except FileNotFoundError as exc:
            raise Absent("没有发现 Devin 会话数据库") from exc
        if not stat.S_ISREG(main.st_mode):
            raise OSError("Expected a regular database file")
        # WAL commits can change the database without touching the main file.
        wal, shm = (path.with_name(path.name + suffix) for suffix in ("-wal", "-shm"))
        try:
            log = wal.stat()
            log_stamp = log.st_ino, log.st_size, log.st_mtime_ns
        except FileNotFoundError:
            log_stamp = None
        identity = path, main.st_dev, main.st_ino
        return identity, main.st_size, main.st_mtime_ns, log_stamp, shm.is_file()

    def connect(self):
        if self.database is None:
            raise Absent("没有发现 Devin 会话数据库")
        path = self.database.expanduser().resolve()
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                raise OSError("Expected a regular database file")
        except FileNotFoundError as exc:
            raise Absent("没有发现 Devin 会话数据库") from exc
        conn = sqlite3.connect(readonly_uri(path), uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def valid(row):
        return isinstance(row["id"], str) and SESSION_ID.fullmatch(row["id"]) and qoder_cwd(row["working_directory"])

    @staticmethod
    def conversation(conn, row):
        head = row["main_chain_id"]
        prompt = answer = ""
        latest = started = None
        collecting_answer = True
        seen = set()
        while head is not None:
            if not isinstance(head, int) or head in seen:
                return "", "", None, None
            seen.add(head)
            nodes = conn.execute(DEVIN_NODE + " LIMIT 2", (RESULT_CHARS + 1, row["id"], head)).fetchall()
            if len(nodes) != 1:
                return "", "", None, None
            node = nodes[0]
            head = node["parent_node_id"]
            role, text = node["role"], node["text"] or ""
            if role == "user" and node["user_input"] != "false":
                collecting_answer = False
                if text and node["user_input"] == "true":
                    prompt = text
                if started is None:
                    started = qoder_timestamp(node["message_time"]) or qoder_timestamp(node["created_at"])
                if latest is None:
                    latest = node
            elif role == "assistant":
                if collecting_answer:
                    answer = answer or text
                if latest is None:
                    latest = node
            elif role not in ("user", "system", "tool"):
                # An unrecognized message may hide a newer turn boundary.
                collecting_answer = False
                if latest is None:
                    latest = node
        return prompt, answer, latest, started

    def sessions(self, now):
        with self.lock:
            try:
                return self.read_sessions()
            except QODER_SOURCE_ERRORS as exc:
                self.database_stamp, self.cache, self.rows = None, {}, []
                if isinstance(exc, Absent):
                    raise
                raise Unavailable("Devin 会话数据库暂不可读取") from exc

    def read_sessions(self):
        signature = self.database_signature()
        if signature == self.database_stamp:
            return self.rows
        old_cache = self.cache if self.database_stamp and signature[0] == self.database_stamp[0] else {}
        cache = {}
        with closing(self.connect()) as conn:
            conn.execute("BEGIN")
            conn.execute(DEVIN_NODE + " LIMIT 0", (0, None, None))
            rows = []
            for row in conn.execute(DEVIN_SESSIONS):
                if not self.valid(row):
                    continue
                key = row["id"], row["last_activity_at"], row["main_chain_id"]
                activity = old_cache.get(key)
                if activity is None:
                    activity = self.session_activity(conn, row)
                cache[key] = activity
                prompt, status, native, started, ended = activity
                title = row["title"]
                created = qoder_timestamp(row["created_at"])
                updated = qoder_timestamp(row["last_activity_at"]) or created or 0.0
                rows.append(direct_session(
                    self.agent, row["id"], row["working_directory"],
                    display_title(title) if isinstance(title, str) and title.strip() else prompt, status, native,
                    row["main_chain_id"] if isinstance(row["main_chain_id"], int) else None,
                    updated, started or created, ended,
                ))
        self.database_stamp = signature
        self.cache, self.rows = cache, rows
        return rows

    def session_activity(self, conn, row):
        prompt, _, latest, started = self.conversation(conn, row)
        native, ended, status = None, None, "unknown"
        if latest and latest["role"] == "assistant":
            reason = latest["reason"]
            if isinstance(reason, str):
                native = reason
                if reason in ("stop", "end_turn", "stop_sequence", "completed") and not latest["tool_calls"]:
                    status = "completed"
                elif reason in TERMINAL_STATES and reason != "completed":
                    status = TERMINAL_STATES.get(reason, "unknown")
            ended = qoder_timestamp(latest["message_time"]) or qoder_timestamp(latest["created_at"])
        return display_title(prompt), status, native, started, ended

    def lookup(self, conn, sid):
        row = conn.execute(DEVIN_SESSIONS + " AND id = ?", (sid,)).fetchone()
        return row if row is not None and self.valid(row) else None

    def result(self, session_id):
        sid = local_id(session_id, self.PREFIX)
        try:
            if sid:
                with closing(self.connect()) as conn:
                    conn.execute("BEGIN")
                    row = self.lookup(conn, sid)
                    if row is not None:
                        _, answer, _, _ = self.conversation(conn, row)
                        return {"text": answer[:RESULT_CHARS] or QODER_NO_ANSWER,
                                "truncated": len(answer) > RESULT_CHARS}
        except Absent:
            raise
        except QODER_SOURCE_ERRORS as exc:
            raise Unavailable("Devin 答复暂不可读取") from exc
        raise ValueError("会话不存在或已隐藏")

    def resume(self, session_id):
        sid = local_id(session_id, self.PREFIX)
        if not sid:
            return None
        try:
            with closing(self.connect()) as conn:
                row = self.lookup(conn, sid)
        except Absent:
            return None
        except QODER_SOURCE_ERRORS as exc:
            raise Unavailable("Devin 会话数据库暂不可读取") from exc
        if row is None:
            return None
        return resume_command(
            "devin", "/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin/devin",
            "--resume", sid, row["working_directory"],
        )


# ---------- all sources ----------

# Register a reader factory here to add an agent. Every reader exposes the same
# contract: agent, label, limitation, sessions(now), result(id), resume(id), and
# owns the session-ID prefix it emits.
READER_FACTORIES = {"claude": ClaudeReader, "qoder": QoderReader, "kimi": KimiReader, "devin": DevinReader}


def temp_roots():
    """System temporary folders: scratch runs there are not projects (SCX_SKIP_TEMP=0 keeps them)."""
    if os.environ.get("SCX_SKIP_TEMP") == "0":
        return []
    roots = {tempfile.gettempdir(), "/tmp", "/var/tmp", "/var/folders"}
    return sorted({os.path.realpath(r) for r in roots} | roots)


def in_temp(cwd, roots):
    path = os.path.normpath(cwd)
    real = os.path.realpath(path)
    return any(p == r or p.startswith(r.rstrip(os.sep) + os.sep) for r in roots for p in (path, real))


def folder_root(cwd, cache):
    """The repository a folder belongs to (nearest parent with .git), else the folder itself."""
    if cwd in cache:
        return cache[cwd]
    path = Path(os.path.normpath(cwd))
    root = path
    home = Path.home()
    for candidate in [path, *path.parents]:
        if candidate == home or candidate == candidate.parent:
            break
        if (candidate / ".git").exists():
            root = candidate
            break
    cache[cwd] = str(root)
    return cache[cwd]


def external_session(row, project_id, agent, label):
    return {
        "id": row["id"], "projectId": project_id, "title": row["title"], "status": row["status"],
        "nativeStatus": row["nativeStatus"], "turnId": row["turnId"],
        "updatedAt": finite_timestamp(row["updatedAt"]) or 0.0,
        "completedAt": row["completedAt"], "startedAt": row["startedAt"],
        "unread": False, "unreadKnown": False, "readStateSource": "unavailable", "readRevision": None,
        "url": None, "agent": row.get("agent", agent), "agentLabel": row.get("agentLabel", label),
    }


def at_system_root(cwd):
    """A session started in the home folder or at the filesystem root is not a project."""
    path = Path(os.path.normpath(cwd))
    home = Path.home()
    return any(candidate == home or candidate == Path(candidate.anchor)
               for candidate in (path, Path(os.path.realpath(path))))


def is_auto_project(project):
    return str(project.get("id", "")).startswith("dir:")


class MultiReader:
    """Codex plus any enabled direct readers, merged into one project list."""

    def __init__(self, codex=None, others=None):
        names = enabled_sources()
        self.codex = codex if codex is not None else (CodexReader() if "codex" in names else None)
        if others is None:
            others = [READER_FACTORIES[n]() for n in names if n in READER_FACTORIES]
        self.others = others
        self.roots = {}

    def snapshot(self, allow_unavailable=False):
        now = time.time()
        states = []
        base = self.codex_snapshot(states)
        projects, sessions = base["projects"], base["sessions"]
        explicit = [p for p in projects if not is_auto_project(p)]
        for reader in self.others:
            try:
                rows = reader.sessions(now)
            except Absent:
                continue
            except Unavailable as exc:
                states.append({"id": reader.agent, "label": reader.label, "ok": False, "error": str(exc)})
                continue
            except (TypeError, ValueError, KeyError, AttributeError, OSError) as exc:
                states.append({"id": reader.agent, "label": reader.label, "ok": False,
                               "error": str(exc) or type(exc).__name__})
                continue
            skip = temp_roots()
            rows = [row for row in rows if match_root(row["cwd"], explicit)
                    or (not in_temp(row["cwd"], skip) and not at_system_root(row["cwd"]))]
            states.append({"id": reader.agent, "label": reader.label, "ok": True, "count": len(rows)})
            for row in rows:
                project_id = self.project_of(row["cwd"], projects)
                sessions.append(external_session(row, project_id, reader.agent, reader.label))
        source = self.source(base["source"], states, now)
        if not any(s["ok"] for s in states):
            errors = [s["error"] for s in states if not s["ok"]]
            error = "；".join(errors) or "本机没有发现已启用来源的会话"
            if not allow_unavailable:
                raise Unavailable(error)
            source["error"] = error
        sessions.sort(key=lambda s: s["updatedAt"] or 0, reverse=True)
        return {"projects": projects, "sessions": sessions, "source": source}

    def codex_snapshot(self, states):
        empty = {"projects": [], "sessions": [], "source": None}
        try:
            if self.codex is None or not list(self.codex.home.glob("state_*.sqlite")):
                return empty
            base = self.codex.snapshot()
        except Unavailable as exc:
            states.append({"id": "codex", "label": "Codex", "ok": False, "error": str(exc)})
            return empty
        except (TypeError, ValueError, KeyError, AttributeError, OSError) as exc:
            states.append({"id": "codex", "label": "Codex", "ok": False,
                           "error": str(exc) or type(exc).__name__})
            return empty
        states.append({"id": "codex", "label": "Codex", "ok": True, "count": len(base["sessions"])})
        return base

    def project_of(self, cwd, projects):
        """Imported projects first; auto projects key on the resolved repository root.

        Resolving the repository before matching auto projects is what stops an
        auto-generated parent folder from swallowing a child git repository,
        whichever session is seen first.
        """
        found = match_root(cwd, [p for p in projects if not is_auto_project(p)])
        if found:
            return found
        root = folder_root(cwd, self.roots)
        for project in projects:
            if is_auto_project(project) and root in project["roots"]:
                return project["id"]
        ident = "dir:" + hashlib.sha256(root.encode()).hexdigest()[:16]
        projects.append({"id": ident, "name": Path(root).name or root, "roots": [root]})
        return ident

    def source(self, codex_source, states, now):
        ok = [s for s in states if s["ok"]]
        source = dict(codex_source or {
            "mode": "local-readonly", "updatedAt": now, "refreshSeconds": 8, "compatibilityAdapter": True,
            "readStateAvailable": False, "readStateSource": "unavailable", "limitations": [],
        })
        source["label"] = "本机 " + (" · ".join(s["label"] for s in ok) or "个人待办")
        source["scope"] = "当前电脑 · Codex 已导入的本地项目与其他 agent 的工作目录 · 未归档主会话"
        source["sources"] = states
        source["limitations"] = list(source.get("limitations", [])) + [
            reader.limitation for reader in self.others
            if getattr(reader, "limitation", None) and any(s["id"] == reader.agent and s["ok"] for s in states)]
        source["limitations"] += [f"{s['label']} 暂不可读取：{s['error']}" for s in states if not s["ok"]]
        return source

    def result(self, session_id):
        for reader in self.others:
            if session_id.startswith(f"{reader.agent}:"):
                return reader.result(session_id)
        if self.codex is None:
            raise ValueError("会话不存在或不属于已识别的项目")
        return self.codex.result(session_id)

    def resume(self, session_id):
        for reader in self.others:
            if session_id.startswith(f"{reader.agent}:"):
                return reader.resume(session_id)
        return None


def terminal_command(command):
    """AppleScript that opens a Terminal window running `command` (macOS)."""
    escaped = command.replace("\\", "\\\\").replace('"', '\\"')
    return ["osascript", "-e", 'tell application "Terminal"', "-e", "activate", "-e", f'do script "{escaped}"', "-e", "end tell"]
