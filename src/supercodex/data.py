"""Read-only Codex compatibility adapter and an independent personal task store.

Codex's SQLite schema is not a public API. Keep that dependency here, fail closed
on missing schemas, and never mutate or migrate a Codex-owned database.
"""
from __future__ import annotations

import json
import hashlib
import math
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path


class Unavailable(RuntimeError):
    pass


def display_title(raw):
    text = str(raw or '').strip()
    if '# Files mentioned by the user:' in text:
        marker = '## My request:'
        text = text.split(marker, 1)[1].strip() if marker in text else '含附件的会话'
    text = re.sub(r'\s+', ' ', text).strip()
    return text[:150] + ('…' if len(text) > 150 else '') if text else '未命名会话'


def _open(uri):
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        # Opening is lazy; touch the schema so a failed open surfaces here.
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def readonly_uri(path: Path):
    path = path.resolve()
    uri = path.as_uri() + "?mode=ro"
    wal, shm = (path.with_name(path.name + suffix) for suffix in ("-wal", "-shm"))
    if wal.is_file() and shm.is_file():
        return uri
    try:
        wal_size = wal.stat().st_size
    except FileNotFoundError:
        wal_size = 0
    if wal_size:
        raise sqlite3.OperationalError("WAL has data but the shared-memory sidecar is missing")
    # SQLite can create sidecars even with mode=ro. With no WAL content, the
    # main file contains all committed data and can be opened as immutable.
    return uri + "&immutable=1"


def readonly(path: Path):
    if not path.is_file():
        raise Unavailable(f"找不到本机 Codex 数据文件：{path.name}")
    return _open(readonly_uri(path))


def finite_timestamp(value):
    if isinstance(value, (int, float)):
        try:
            stamp = float(value)
            if math.isfinite(stamp):
                return stamp
        except (TypeError, ValueError, OverflowError):
            pass
    return None


def status_of(turn, updated_at, now):
    if not turn:
        return "unknown"
    raw = turn["status"]
    if raw == "completed":
        return "completed"
    if raw in ("failed", "error"):
        return "failed"
    if raw in ("interrupted", "cancelled"):
        return "interrupted"
    if raw == "inProgress":
        # A persisted inProgress flag can survive a crashed app. Avoid claiming
        # those old turns are definitely still working.
        return "running" if now - updated_at < 7200 else "unknown"
    return "unknown"


def desktop_unread_index(state):
    """Resolve the desktop's account/host-scoped blue-dot state, read-only.

    The app's persisted v1 index was cross-checked against list_threads.isUnread.
    SQLite first_unread_turn can retain historical flags after the desktop has
    marked chats read, so it must never be used as a fallback here. A missing or
    ambiguous identity/host is unknown, not an instruction to merge accounts.
    """
    unknown = {"known": False, "ids": set(), "scope": None}
    data = state.get("electron-thread-read-state-v1")
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        return unknown
    identities = data.get("unreadByIdentity")
    migration = data.get("legacyMigration")
    if not isinstance(identities, dict) or len(identities) != 1 or not isinstance(migration, dict):
        return unknown
    identity, hosts = next(iter(identities.items()))
    adopted = migration.get("adoptedHostIds")
    if not isinstance(identity, str) or not isinstance(hosts, dict) or not isinstance(adopted, dict):
        return unknown
    host = adopted.get("local")
    if not isinstance(host, str) or not host.startswith("local:"):
        return unknown
    # Validate only the selected local host. Legacy lists and other hosts do not
    # describe the current desktop's unread state.
    ids = hosts.get(host)
    if not isinstance(ids, list) or any(not isinstance(value, str) or not value for value in ids):
        return unknown
    scope = hashlib.sha256((identity + "\n" + host).encode()).hexdigest()[:20]
    return {"known": True, "ids": set(ids), "scope": scope}


def match_root(cwd, projects):
    """The project whose root contains cwd; the longest root wins."""
    cwd = os.path.normpath(cwd)
    matches = [(len(root), p["id"]) for p in projects for root in p["roots"]
               if cwd == root or cwd.startswith(root.rstrip(os.sep) + os.sep)]
    return max(matches)[1] if matches else None


def project_for(row, projects, assignments, migration):
    explicit = assignments.get(row["id"], {}).get("projectId")
    by_id = {p["id"]: p for p in projects}
    if explicit in by_id:
        return explicit
    native = migration.get(row.get("project_id"), row.get("project_id"))
    if native in by_id:
        return native
    return match_root(row["cwd"], projects)


class CodexReader:
    def __init__(self, home=None):
        self.home = Path(home or os.environ.get("CODEX_HOME") or Path.home() / ".codex")

    def state_path(self):
        paths = list(self.home.glob("state_*.sqlite"))
        if not paths:
            raise Unavailable("没有发现本机 Codex 会话数据库")
        return max(paths, key=lambda p: int(p.stem.split("_")[-1]))

    def snapshot(self):
        now = time.time()
        try:
            global_path = self.home / ".codex-global-state.json"
            state = json.loads(global_path.read_text()) if global_path.exists() else {}
            if not isinstance(state, dict):
                raise Unavailable("Codex 全局状态格式已变化")
            desktop_read = desktop_unread_index(state)
            names = {}
            index_path = self.home / 'session_index.jsonl'
            if index_path.exists():
                for line in index_path.read_text().splitlines():
                    try:
                        entry = json.loads(line)
                        if isinstance(entry, dict) and isinstance(entry.get('id'), str) and isinstance(entry.get('thread_name'), str):
                            names[entry['id']] = entry['thread_name']
                    except ValueError:
                        continue  # An append may be partially written during polling.
            assignments = state.get("thread-project-assignments", {})
            if not isinstance(assignments, dict):
                assignments = {}
            with closing(readonly(self.state_path())) as db:
                columns = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
                if not {"id", "cwd", "title", "updated_at", "archived"} <= columns:
                    raise Unavailable("Codex 数据结构已变化，需要更新兼容适配器")
                projects, migration = self._projects(db, state)
                fields = [k for k in ("id", "cwd", "title", "name", "updated_at", "updated_at_ms", "project_id", "source", "agent_path") if k in columns]
                sql = "SELECT " + ",".join(fields) + " FROM threads WHERE archived=0"
                if "agent_path" in columns:
                    sql += " AND (agent_path IS NULL OR agent_path='/root')"
                rows = [dict(r) for r in db.execute(sql + " ORDER BY updated_at DESC")]
            sessions = []
            with closing(readonly(self.home / "thread_history_1.sqlite")) as history:
                for row in rows:
                    # Older versions encoded subagents in source, without agent_path.
                    if 'subagent' in str(row.get("source", "")).lower():
                        continue
                    project_id = project_for(row, projects, assignments, migration)
                    if not project_id:
                        continue
                    turn = history.execute("SELECT turn_id,status,started_at,completed_at FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1", (row["id"],)).fetchone()
                    updated = finite_timestamp(row["updated_at"]) or 0.0
                    status = status_of(turn, updated, now)
                    unread = row["id"] in desktop_read["ids"]
                    turn_id = turn["turn_id"] if turn else None
                    sessions.append({
                        "id": row["id"], "projectId": project_id,
                        "title": display_title(row.get("name") or names.get(row['id']) or row["title"]),
                        "status": status, "nativeStatus": turn["status"] if turn else None,
                        "turnId": turn["turn_id"] if turn else None,
                        "updatedAt": updated,
                        "completedAt": turn["completed_at"] if turn else None,
                        "startedAt": turn["started_at"] if turn else None,
                        "unread": unread,
                        "unreadKnown": desktop_read["known"],
                        "readStateSource": "desktop-v1" if desktop_read["known"] else "unavailable",
                        "readRevision": f"desktop-v1:{desktop_read['scope']}:{turn_id}:{int(unread)}" if desktop_read["known"] else None,
                        "url": "codex://threads/" + row["id"],
                        "agent": "codex", "agentLabel": "Codex",
                    })
            return {"projects": projects, "sessions": sessions, "source": {
                "mode": "local-readonly", "label": "本机 Codex", "updatedAt": now,
                "refreshSeconds": 8, "compatibilityAdapter": True,
                "readStateAvailable": desktop_read["known"],
                "readStateSource": "desktop-v1" if desktop_read["known"] else "unavailable",
                "scope": "当前电脑 · 已导入的本地项目 · 未归档主会话",
                "limitations": ["通过本机只读适配器接入；Codex 升级后可能需要适配。", "未读跟随桌面阅读状态；无法确定账号或主机时显示未知，不使用历史数据库标记推断。", "未接入云端与远程主机。运行中状态暂不能细分为等待审批或等待输入。", "长时间没有活动的运行记录显示为状态未知，不将会话结束等同于项目完成。"],
            }}
        except (sqlite3.Error, ValueError, TypeError, OSError, KeyError) as exc:
            raise Unavailable("本机 Codex 数据暂不可读取：" + str(exc)) from exc

    def _projects(self, db, state):
        projects, migration = [], {}
        local = state.get("local-projects", {})
        if not isinstance(local, dict):
            raise Unavailable("Codex 项目数据结构已变化")
        mappings = state.get("app-server-project-id-by-legacy-project-id-by-host", {})
        if isinstance(mappings, dict):
            for host, mapping in mappings.items():
                if host == f"local:{self.home}" and isinstance(mapping, dict):
                    migration.update({native: legacy for legacy, native in mapping.items()})
        for key, project in local.items():
            if not isinstance(key, str) or not isinstance(project, dict):
                continue  # skip one malformed project entry, keep the rest
            roots = [os.path.normpath(root) for root in project.get("rootPaths", []) if isinstance(root, str)]
            name = project.get("name") if isinstance(project.get("name"), str) else key
            projects.append({"id": key, "name": name, "roots": roots})
        legacy_ids = {project["id"] for project in projects}
        migration = {native: legacy for native, legacy in migration.items() if legacy in legacy_ids}
        # Projects created after desktop migration may appear only in SQLite.
        # Retain the legacy IDs for migrated projects so saved todos and pins stay linked.
        try:
            rows = db.execute("""
                SELECT p.id, p.name, r.path FROM projects p
                LEFT JOIN project_roots r ON r.project_id = p.id
                ORDER BY p.position, r.position
            """).fetchall()
        except sqlite3.Error as exc:
            if not projects:
                raise Unavailable("当前 Codex 版本没有可识别的项目目录") from exc
            return projects, migration

        native_projects = {}
        for row in rows:
            project_id = row["id"]
            if project_id in legacy_ids or project_id in migration:
                continue
            project = native_projects.setdefault(project_id, {"id": project_id, "name": row["name"], "roots": []})
            if isinstance(row["path"], str):
                project["roots"].append(os.path.normpath(row["path"]))
        return [*projects, *native_projects.values()], migration

    def result(self, thread_id):
        # Return only final user-visible output, never tool output or reasoning.
        with closing(readonly(self.home / "thread_history_1.sqlite")) as db:
            turn = db.execute("SELECT turn_id,status FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1", (thread_id,)).fetchone()
            if not turn:
                return {"text": "暂无可读取的本轮结果。", "truncated": False}
            rows = db.execute("SELECT item_json FROM thread_items WHERE thread_id=? AND turn_id=? AND item_type='agentMessage' ORDER BY rollout_ordinal DESC LIMIT 20", (thread_id, turn["turn_id"]))
            for row in rows:
                item = json.loads(row[0])
                if item.get("phase") == "final_answer":
                    text = item.get("text", "")
                    return {"text": text[:16000], "truncated": len(text) > 16000}
            return {"text": "本轮尚无最终答复，可以跳转到原对话查看进展。", "truncated": False}


def unread_badge(snapshot):
    known = (snapshot.get("source") or {}).get("readStateAvailable") is True
    count = sum(s["unreadKnown"] and s["unread"] for s in snapshot["sessions"]
                if s.get("agent", "codex") == "codex") if known else None
    return {"known": known, "count": count}


class Store:
    def __init__(self, directory=None):
        self.directory = Path(directory or os.environ.get("SCX_DATA_DIR") or Path.home() / ".local/share/supercodex")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.directory / "pulse.sqlite3"
        with closing(self.connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS todos (id TEXT PRIMARY KEY, title TEXT NOT NULL,
                  project_id TEXT NOT NULL, session_id TEXT, priority TEXT NOT NULL,
                  due_date TEXT, status TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS acknowledgements (session_id TEXT PRIMARY KEY, turn_id TEXT, read_revision TEXT);
                CREATE TABLE IF NOT EXISTS project_preferences (project_id TEXT PRIMARY KEY, pinned INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS project_names (project_id TEXT PRIMARY KEY, name TEXT NOT NULL);
            """)
            db.commit()
        self.path.chmod(0o600)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def list_todos(self, *, id=None, project_id=None, session_id=None, status=None):
        filters = {"id": id, "project_id": project_id, "session_id": session_id, "status": status}
        conditions = {column: value for column, value in filters.items() if value is not None}
        where = " WHERE " + " AND ".join(f"{column}=?" for column in conditions) if conditions else ""
        with closing(self.connect()) as db:
            return [self.todo_row(r) for r in db.execute(
                f"SELECT * FROM todos{where} ORDER BY created_at DESC", tuple(conditions.values())
            )]

    def enrich(self, snapshot):
        with closing(self.connect()) as db:
            todos = [self.todo_row(r) for r in db.execute("SELECT * FROM todos ORDER BY created_at DESC")]
            ack = {r["session_id"]: r for r in db.execute("SELECT * FROM acknowledgements")}
            pinned = {r[0] for r in db.execute("SELECT project_id FROM project_preferences WHERE pinned=1")}
            names = dict(db.execute("SELECT project_id, name FROM project_names"))
        todo_counts = {}
        for todo in todos:
            ident = todo["projectId"]
            todo_counts[ident] = todo_counts.get(ident, 0) + (todo["status"] != "done")
        project_ids = {p["id"] for p in snapshot["projects"]}
        snapshot["projects"].extend(
            {"id": ident, "name": names.get(ident, "暂不可用的项目"), "roots": [], "unavailable": True}
            for ident in todo_counts if ident not in project_ids
        )
        sessions_by_project = {}
        for s in snapshot["sessions"]:
            sessions_by_project.setdefault(s["projectId"], []).append(s)
            a = ack.get(s["id"])
            s["acknowledged"] = bool(a and a["turn_id"] == s["turnId"] and a["read_revision"] == s["readRevision"])
            # Processing a result and reading it in Codex are separate states.
            s["needsReview"] = s["status"] == "completed" and s["unreadKnown"] and s["unread"]
        for p in snapshot["projects"]:
            items = sessions_by_project.get(p["id"], ())
            p.update({"pinned": p["id"] in pinned, "sessionCount": len(items), "running": sum(s["status"] == "running" for s in items), "unread": sum(s["needsReview"] for s in items), "failed": sum(s["status"] == "failed" for s in items), "todoCount": todo_counts.get(p["id"], 0), "updatedAt": max((s["updatedAt"] or 0 for s in items), default=0)})
            # Only Codex has a read state. Other agents' sessions neither count as
            # unread nor make the whole project's unread count unknown.
            p["unreadKnown"] = all(s["unreadKnown"] for s in items if s.get("agent", "codex") == "codex")
        snapshot["todos"] = todos
        # The entrypoint badge follows unread chats regardless of their current
        # turn status. The existing completed-unread inbox keeps its own count.
        snapshot["unreadBadge"] = unread_badge(snapshot)
        return snapshot

    @staticmethod
    def todo_row(r):
        return {"id": r["id"], "title": r["title"], "projectId": r["project_id"], "sessionId": r["session_id"], "priority": r["priority"], "dueDate": r["due_date"], "status": r["status"], "createdAt": r["created_at"], "updatedAt": r["updated_at"]}

    def save_todo(self, values, snapshot, todo_id=None):
        if not isinstance(values, dict):
            raise ValueError("待办内容格式无效")
        for field in ("id", "title", "projectId", "priority", "status"):
            if field in values and not isinstance(values[field], str):
                raise ValueError("待办字段格式无效")
        for field in ("sessionId", "dueDate"):
            if values.get(field) is not None and not isinstance(values[field], str):
                raise ValueError("待办字段格式无效")
        if todo_id is not None and not isinstance(todo_id, str):
            raise ValueError("待办 ID 无效")
        with closing(self.connect()) as db:
            db.isolation_level = None
            # Lock before reading so concurrent edits merge instead of losing one.
            db.execute("BEGIN IMMEDIATE")
            try:
                old = None
                if todo_id:
                    r = db.execute("SELECT * FROM todos WHERE id=?", (todo_id,)).fetchone()
                    if not r:
                        raise ValueError("待办不存在")
                    old = self.todo_row(r)
                v = {**(old or {}), **values}
                raw_title = v.get("title")
                if not isinstance(raw_title, str):
                    raise ValueError("待办标题需要 1–240 个字符")
                title = raw_title.strip()
                if not title or len(title) > 240:
                    raise ValueError("待办标题需要 1–240 个字符")
                project_id = v.get("projectId")
                if not isinstance(project_id, str) or not project_id:
                    raise ValueError("请选择已导入的项目")
                retained_project = old and old['projectId'] == project_id
                project = next((p for p in snapshot["projects"] if p["id"] == project_id and not p.get("unavailable")), None)
                if not retained_project and project is None:
                    raise ValueError("请选择已导入的项目")
                session = v.get("sessionId") or None
                retained_session = old and retained_project and old['sessionId'] == session
                if session and not retained_session and not any(s["id"] == session and s["projectId"] == project_id for s in snapshot["sessions"]):
                    raise ValueError("绑定的会话必须属于所选项目")
                priority, status = v.get("priority", "normal"), v.get("status", "todo")
                if priority not in ("high", "normal", "low") or status not in ("todo", "doing", "done"):
                    raise ValueError("待办优先级或状态无效")
                due = v.get("dueDate") or None
                if due:
                    from datetime import date
                    try:
                        if date.fromisoformat(due).isoformat() != due:
                            raise ValueError()
                    except (ValueError, TypeError):
                        raise ValueError("截止日期格式应为 YYYY-MM-DD")
                ident, now = todo_id or str(uuid.uuid4()), time.time()
                db.execute("INSERT OR REPLACE INTO todos VALUES (?,?,?,?,?,?,?,?,?)", (ident, title, project_id, session, priority, due, status, old["createdAt"] if old else now, now))
                if project and project.get("name"):
                    db.execute("INSERT OR REPLACE INTO project_names VALUES (?,?)", (project_id, project["name"]))
                row = self.todo_row(db.execute("SELECT * FROM todos WHERE id=?", (ident,)).fetchone())
                db.execute("COMMIT")
                return row
            except BaseException:
                try:
                    db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def delete_todo(self, todo_id):
        with closing(self.connect()) as db:
            if db.execute("DELETE FROM todos WHERE id=?", (todo_id,)).rowcount == 0:
                raise ValueError("待办不存在")
            db.commit()

    def acknowledge(self, session):
        with closing(self.connect()) as db:
            db.execute("INSERT OR REPLACE INTO acknowledgements VALUES (?,?,?)", (session["id"], session["turnId"], session["readRevision"]))
            db.commit()

    def pin(self, project_id, pinned):
        with closing(self.connect()) as db:
            db.execute("INSERT OR REPLACE INTO project_preferences VALUES (?,?)", (project_id, int(bool(pinned))))
            db.commit()
