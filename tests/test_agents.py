import hashlib
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "src"
sys.path.insert(0, str(SOURCE))
from supercodex import __version__
from supercodex import agents as agents_module
from supercodex.agents import Absent, ClaudeReader, DevinReader, KimiReader, MultiReader, QoderReader, epoch, terminal_command
from supercodex.data import CodexReader, Store, Unavailable
from supercodex.server import Service

ISO = "2026-11-17T10:00:00.000Z"
STAMP = int(epoch(ISO))


def kimi_prompt(text, turn=1, origin="user"):
    return {"type": "turn.prompt", "agentId": "main", "turnId": turn, "time": STAMP * 1000,
            "origin": {"kind": origin}, "input": [{"type": "text", "text": text}]}


def kimi_answer(text, role="assistant"):
    return {"type": "agent.message.appended", "message": {"message": {"role": role, "content": [
        {"type": "think", "think": "hidden reasoning"},
        {"type": "text", "text": text},
    ]}}}


def record(kind, sid, cwd, content=None, **extra):
    base = {"type": kind, "sessionId": sid, "cwd": cwd, "uuid": str(uuid.uuid4()), "timestamp": ISO}
    if content is not None:
        base["message"] = {"role": kind, "content": content, **({"stop_reason": extra.pop("stop")} if "stop" in extra else {})}
    base.update(extra)
    return base


def prompt(sid, cwd, text):
    return record("user", sid, cwd, text)


def answer(sid, cwd, text, stop="end_turn", **extra):
    return record("assistant", sid, cwd, [{"type": "text", "text": text}], stop=stop, **extra)


def tool_call(sid, cwd):
    return record("assistant", sid, cwd, [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}], stop="tool_use")


class AgentsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        # Never read the developer's real agents from tests.
        self.env = mock.patch.dict(os.environ, {"SCX_CLAUDE_DIRS": "", "SCX_DISABLE_OPEN": "1",
                                                    "SCX_QODER_DB": "", "SCX_QODER_DIRS": "",
                                                    "SCX_KIMI_DIRS": "", "SCX_DEVIN_DB": "",
                                                    "SCX_SOURCES": "codex,claude",
                                                    # Fixtures live in the temp folder, which is skipped by default.
                                                    "SCX_SKIP_TEMP": "0"})
        self.env.start()
        self.codex_home = self.root / "codex"
        self.codex_home.mkdir()
        self.fake_home = self.root / "home"
        self.fake_home.mkdir()
        self.claude = self.root / "claude-config"
        (self.claude / "projects").mkdir(parents=True)
        self.repo = self.root / "repo"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / "pkg").mkdir()

    def tearDown(self):
        self.env.stop()

    def test_external_session_normalizes_invalid_timestamps(self):
        for value in (float("nan"), float("inf"), None):
            with self.subTest(value=value):
                row = {"id": "qoder:s1", "title": "Title", "status": "unknown",
                       "nativeStatus": None, "turnId": None, "updatedAt": value,
                       "completedAt": None, "startedAt": None}
                session = agents_module.external_session(row, "p1", "qoder", "Qoder")
                self.assertTrue(math.isfinite(session["updatedAt"]))
                self.assertEqual(session["updatedAt"], 0.0)

    def transcript(self, cwd, records, mtime=None, sid=None, config=None):
        sid = sid or str(uuid.uuid4())
        folder = (config or self.claude) / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{sid}.jsonl"
        with path.open("w") as fh:
            for item in records(sid) if callable(records) else records:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return sid

    def reader(self, codex=None, others=None):
        return MultiReader(codex=codex or CodexReader(self.codex_home), others=others if others is not None else [ClaudeReader([self.claude])])

    def external(self, ident, cwd, updated=1):
        return {"id": ident, "cwd": str(cwd), "title": ident, "status": "unknown", "nativeStatus": None,
                "turnId": None, "updatedAt": updated, "completedAt": None, "startedAt": None}

    def stub_reader(self, rows, agent="antigravity", label="Antigravity"):
        class Stub:
            def sessions(self, now):
                return rows

            def result(self, session_id):
                return {"text": "stub answer", "truncated": False}

            def resume(self, session_id):
                return {"command": "stub resume", "runnable": False}
        Stub.agent, Stub.label, Stub.limitation = agent, label, "测试来源"
        return Stub()

    def test_home_and_root_workdirs_are_not_projects(self):
        home_cwd, root_cwd = str(self.fake_home), "/"
        self.transcript(home_cwd, lambda s: [prompt(s, home_cwd, "home"), answer(s, home_cwd, "ok")])
        self.transcript(root_cwd, lambda s: [prompt(s, root_cwd, "root"), answer(s, root_cwd, "ok")])
        kept = self.transcript(str(self.repo), lambda s: [prompt(s, str(self.repo), "repo"), answer(s, str(self.repo), "ok")])
        with mock.patch.object(Path, "home", return_value=self.fake_home):
            snap = self.reader().snapshot()
        self.assertEqual([s["id"] for s in snap["sessions"]], [f"claude:{kept}"])
        self.assertEqual([p["roots"] for p in snap["projects"]], [[str(self.repo)]])

    def test_auto_project_never_swallows_a_child_repository(self):
        rows = [self.external("antigravity:parent", self.root, 2), self.external("antigravity:child", self.repo / "pkg", 1)]
        first = self.reader(others=[self.stub_reader(rows)]).snapshot()
        second = self.reader(others=[self.stub_reader(list(reversed(rows)))]).snapshot()
        for snap in (first, second):
            by_id = {s["id"]: s for s in snap["sessions"]}
            self.assertNotEqual(by_id["antigravity:parent"]["projectId"], by_id["antigravity:child"]["projectId"])
            self.assertEqual({tuple(p["roots"]) for p in snap["projects"]},
                             {(str(self.root),), (str(self.repo),)})
        self.assertEqual({p["id"] for p in first["projects"]}, {p["id"] for p in second["projects"]})

    def test_malformed_source_is_isolated_from_working_sources(self):
        class Broken:
            agent, label, limitation = "broken", "Broken", "测试来源"

            def sessions(self, now):
                raise TypeError("unexpected schema")

            def result(self, session_id):
                raise AssertionError("unused")

            def resume(self, session_id):
                raise AssertionError("unused")

        good = self.stub_reader([self.external("antigravity:good", self.repo, 1)])
        snap = self.reader(others=[Broken(), good]).snapshot()
        self.assertEqual([s["id"] for s in snap["sessions"]], ["antigravity:good"])
        self.assertEqual([(s["id"], s["ok"]) for s in snap["source"]["sources"]], [("broken", False), ("antigravity", True)])
        self.assertIn("Broken 暂不可读取：unexpected schema", snap["source"]["limitations"])

    def test_malformed_claude_records_are_skipped_per_record(self):
        cwd = str(self.repo)
        good = self.transcript(cwd, lambda s: [prompt(s, cwd, "正常"), answer(s, cwd, "ok")])
        folder = self.claude / "projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd)
        (folder / "bad-lines.jsonl").write_text("\n".join([
            "[1, 2, 3]",
            "not json at all",
            json.dumps({"type": "assistant", "message": "not-a-dict", "sessionId": "sid-12345678", "cwd": cwd}),
        ]) + "\n")
        (folder / "bad-types.jsonl").write_text(json.dumps(
            {"type": "assistant", "sessionId": 12345678, "cwd": cwd,
             "message": {"content": "x", "stop_reason": "end_turn"}}) + "\n")
        snap = self.reader().snapshot()
        ids = {s["id"] for s in snap["sessions"]}
        self.assertIn(f"claude:{good}", ids)
        self.assertNotIn("claude:bad-types", ids)

    def test_registering_a_third_party_reader_needs_no_multi_reader_changes(self):
        rows = [self.external("antigravity:one", self.repo, 1)]

        class AntigravityReader:
            agent, label, limitation = "antigravity", "Antigravity", "尚无阅读状态"

            def sessions(self, now):
                return rows

            def result(self, session_id):
                return {"text": "antigravity answer", "truncated": False}

            def resume(self, session_id):
                return {"command": "antigravity resume one", "runnable": False}

        with mock.patch.dict(agents_module.READER_FACTORIES, {"antigravity": AntigravityReader}), \
                mock.patch.dict(os.environ, {"SCX_SOURCES": "antigravity"}):
            reader = MultiReader(codex=None)
            snap = reader.snapshot()
            result = reader.result("antigravity:one")
            resume = reader.resume("antigravity:one")
        self.assertEqual([r.agent for r in reader.others], ["antigravity"])
        self.assertEqual([s["id"] for s in snap["sessions"]], ["antigravity:one"])
        self.assertEqual(snap["sessions"][0]["projectId"], snap["projects"][0]["id"])
        self.assertEqual(result["text"], "antigravity answer")
        self.assertEqual(resume["command"], "antigravity resume one")

    def test_claude_sessions_report_turn_state_and_group_by_repository(self):
        cwd = str(self.repo / "pkg")
        now = time.time()
        done = self.transcript(cwd, lambda s: [
            {"type": "permission-mode", "sessionId": s}, prompt(s, cwd, "修一下导出"),
            record("assistant", s, cwd, [{"type": "thinking", "thinking": "never shown"}]),
            answer(s, cwd, "Sidechain text", isSidechain=True), answer(s, cwd, "导出已修好"),
            {"type": "ai-title", "sessionId": s, "aiTitle": "修复导出"}])
        running = self.transcript(cwd, lambda s: [prompt(s, cwd, "跑测试"), tool_call(s, cwd)])
        stale = self.transcript(cwd, lambda s: [prompt(s, cwd, "旧任务"), tool_call(s, cwd)], mtime=now - 4000)
        stopped = self.transcript(cwd, lambda s: [prompt(s, cwd, "停下"), tool_call(s, cwd), prompt(s, cwd, "[Request interrupted by user]")])
        failed = self.transcript(cwd, lambda s: [prompt(s, cwd, "调用失败"), answer(s, cwd, "API Error", stop=None, isApiErrorMessage=True)])
        self.transcript(cwd, lambda s: [{"type": "mode", "sessionId": s, "mode": "default"}, {"type": "last-prompt", "sessionId": s, "lastPrompt": "x"}])
        before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.claude.rglob("*.jsonl")}
        snap = self.reader().snapshot()
        by_id = {s["id"]: s for s in snap["sessions"]}
        self.assertEqual(set(by_id), {f"claude:{s}" for s in (done, running, stale, stopped, failed)})
        self.assertEqual({k: v["status"] for k, v in by_id.items()}, {
            f"claude:{done}": "completed", f"claude:{running}": "running", f"claude:{stale}": "unknown",
            f"claude:{stopped}": "interrupted", f"claude:{failed}": "failed"})
        self.assertEqual(by_id[f"claude:{done}"]["title"], "修复导出")
        self.assertEqual(by_id[f"claude:{stale}"]["title"], "旧任务")
        self.assertEqual({s["agent"] for s in snap["sessions"]}, {"claude"})
        self.assertFalse(any(s["unreadKnown"] or s["unread"] for s in snap["sessions"]))
        # A folder inside a git repository is grouped under the repository.
        self.assertEqual([(p["name"], p["roots"]) for p in snap["projects"]], [("repo", [str(self.repo)])])
        self.assertEqual({s["projectId"] for s in snap["sessions"]}, {snap["projects"][0]["id"]})
        reader = self.reader()
        reader.snapshot()
        self.assertEqual(reader.result(f"claude:{done}")["text"], "导出已修好")
        self.assertEqual(before, {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.claude.rglob("*.jsonl")})

    def test_claude_sessions_join_codex_projects_and_keep_project_unread_known(self):
        (self.codex_home / ".codex-global-state.json").write_text(json.dumps({"local-projects": {"p1": {"name": "Repo", "rootPaths": [str(self.repo)]}}}))
        import sqlite3
        with closing(sqlite3.connect(self.codex_home / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id TEXT, cwd TEXT, title TEXT, updated_at INTEGER, archived INTEGER)")
        with closing(sqlite3.connect(self.codex_home / "thread_history_1.sqlite")) as db, db:
            db.execute("CREATE TABLE thread_turns(thread_id TEXT,turn_id TEXT,status TEXT,started_at INTEGER,completed_at INTEGER,rollout_ordinal INTEGER)")
        cwd = str(self.repo / "pkg")
        sid = self.transcript(cwd, lambda s: [prompt(s, cwd, "看看"), answer(s, cwd, "好了")])
        service = Service(self.reader(), Store(self.root / "personal"))
        snap = service.snapshot(force=True)
        self.assertEqual([p["id"] for p in snap["projects"]], ["p1"])
        self.assertEqual(snap["sessions"][0]["projectId"], "p1")
        self.assertEqual([s["id"] for s in snap["source"]["sources"] if s["ok"]], ["codex", "claude"])
        # Claude has no read state; it must not make the project's unread count unknown.
        self.assertIs(snap["projects"][0]["unreadKnown"], True)
        todo = service.action("todo", {"title": "跟进", "projectId": "p1", "sessionId": f"claude:{sid}"})
        self.assertEqual(todo["sessionId"], f"claude:{sid}")

    def test_a_long_final_record_beyond_the_tail_window_is_still_read(self):
        cwd = str(self.repo)
        filler = [{"type": "api-request", "sessionId": "x", "body": "z" * 4000}] * 120
        sid = self.transcript(cwd, lambda s: [prompt(s, cwd, "写长文")] + filler + [answer(s, cwd, "长" * 400000)])
        reader = self.reader()
        snap = reader.snapshot()
        self.assertEqual(snap["sessions"][0]["status"], "completed")
        self.assertEqual(snap["sessions"][0]["title"], "写长文")
        result = reader.result(f"claude:{sid}")
        self.assertTrue(result["truncated"])

    def test_one_missing_agent_does_not_hide_the_others(self):
        cwd = str(self.repo)
        self.transcript(cwd, lambda s: [prompt(s, cwd, "只有 Claude"), answer(s, cwd, "ok")])
        snap = self.reader().snapshot()  # no Codex database at all
        self.assertEqual(len(snap["sessions"]), 1)
        self.assertEqual(snap["source"]["readStateAvailable"], False)
        self.assertIn("Claude Code", snap["source"]["label"])
        with self.assertRaisesRegex(Unavailable, "没有发现"):
            self.reader(others=[ClaudeReader([])]).snapshot()

    def test_claude_session_resumes_in_its_own_config_folder(self):
        cwd = str(self.root / "it's here")
        sid = self.transcript(cwd, lambda s: [prompt(s, cwd, "hi"), answer(s, cwd, "hello")])
        service = Service(self.reader(), Store(self.root / "personal"))
        service.snapshot(force=True)
        opened = service.action("open", {"id": f"claude:{sid}"})
        self.assertFalse(opened["dispatched"])
        self.assertEqual(opened["command"], f"cd '{self.root}/it'\"'\"'s here' && CLAUDE_CONFIG_DIR={self.claude} claude --resume {sid}")
        script = terminal_command('echo "a\\b"')
        self.assertEqual(script[script.index("-e", 4) + 1], 'do script "echo \\"a\\\\b\\""')

    def test_default_sources_are_codex_only(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("SCX_SOURCES", None)
            self.assertEqual(agents_module.enabled_sources(), ("codex",))
            self.assertEqual(MultiReader(codex=object()).others, [])
        with mock.patch.dict(os.environ, {"SCX_SOURCES": ""}):
            self.assertEqual(agents_module.enabled_sources(), ("codex",))

    def qoder_db(self):
        path = self.root / "qoder.sqlite"
        os.environ["SCX_QODER_DB"] = str(path)
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE chat_sessions (
                session_id TEXT PRIMARY KEY, title TEXT, cwd TEXT,
                created_at TIMESTAMP, updated_at TIMESTAMP,
                archived INTEGER DEFAULT 0, archived_at TIMESTAMP, deleted_at TIMESTAMP
            );
            CREATE TABLE chat_session_messages (
                session_id TEXT, message_id TEXT, turn_id TEXT, sequence INTEGER,
                payload_json TEXT, status TEXT DEFAULT 'completed', updated_at INTEGER,
                role TEXT, message_stream TEXT, turn_started_at INTEGER, has_visible_content INTEGER,
                PRIMARY KEY (session_id, message_id)
            );
        """)
        return db

    def qoder_desktop(self, db, *, sid=None, archived=0, archived_at=None, deleted_at=None):
        sid = sid or str(uuid.uuid4())
        db.execute("INSERT INTO chat_sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (sid, "Desktop title", str(self.repo), ISO, ISO, archived, archived_at, deleted_at))
        return sid

    def qoder_message(self, db, sid, sequence, *, turn="turn", role="assistant", status="completed",
                      payload=None, stream="thinking", visible=1):
        db.execute("INSERT INTO chat_session_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (sid, str(sequence), turn, sequence, json.dumps(payload or {"text": "Desktop reply"}),
                    status, int(epoch(ISO) * 1000), role, stream, int(epoch(ISO) * 1000), visible))

    def qoder_cli(self, sid, items):
        projects = self.root / "qoder config" / "projects"
        folder = projects / "workspace"
        folder.mkdir(parents=True, exist_ok=True)
        os.environ["SCX_QODER_DIRS"] = str(projects)
        path = folder / (sid + ".jsonl")
        with path.open("w", encoding="utf-8") as source:
            for item in items:
                source.write((item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)) + "\n")
        return path

    def codex_project_with_unread(self):
        (self.codex_home / ".codex-global-state.json").write_text(json.dumps({
            "local-projects": {"p1": {"name": "Repo", "rootPaths": [str(self.repo)]}},
            "electron-thread-read-state-v1": {
                "version": 1,
                "unreadByIdentity": {"account-a": {"local:machine-a": ["codex-session"]}},
                "legacyMigration": {"identityKey": "account-a", "adoptedHostIds": {"local": "local:machine-a"}},
            },
        }))
        with closing(sqlite3.connect(self.codex_home / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id TEXT, cwd TEXT, title TEXT, updated_at INTEGER, archived INTEGER)")
            db.execute("INSERT INTO threads VALUES ('codex-session', ?, 'Codex session', ?, 0)",
                       (str(self.repo), int(epoch(ISO))))
        with closing(sqlite3.connect(self.codex_home / "thread_history_1.sqlite")) as db, db:
            db.execute("CREATE TABLE thread_turns(thread_id TEXT,turn_id TEXT,status TEXT,started_at INTEGER,completed_at INTEGER,rollout_ordinal INTEGER)")
            db.execute("INSERT INTO thread_turns VALUES ('codex-session', 'turn', 'completed', ?, ?, 1)",
                       (int(epoch(ISO)), int(epoch(ISO))))

    def test_qoder_desktop_and_cli_merge_respects_tombstones_and_native_metadata(self):
        db = self.qoder_db()
        overlap = self.qoder_desktop(db)
        archived = self.qoder_desktop(db, archived=1)
        archived_by_date = self.qoder_desktop(db, archived_at=ISO)
        deleted = self.qoder_desktop(db, deleted_at=ISO)
        desktop_states = {"completed": overlap}
        for status in ("failed", "interrupted", "unknown"):
            desktop_states[status] = self.qoder_desktop(db)
        for status, sid in desktop_states.items():
            self.qoder_message(db, sid, 1, status=status if status != "unknown" else "idle")
        pending = self.qoder_desktop(db)
        self.qoder_message(db, pending, 1)
        self.qoder_message(db, pending, 2, turn="new-turn", role="user")
        self.qoder_message(db, pending, 3, turn="voice-turn", stream="voice")
        db.commit()
        db.close()
        cwd = str(self.repo / "pkg")
        cli_only = str(uuid.uuid4())
        for sid in (overlap, archived, archived_by_date, deleted, cli_only):
            first = prompt(sid, cwd, "CLI prompt")
            self.qoder_cli(sid, [first, answer(sid, cwd, "CLI reply", parentUuid=first["uuid"])])
        reader = QoderReader()
        rows = {row["id"]: row for row in reader.sessions(time.time())}
        self.assertEqual(set(rows), {"qoder:" + sid for sid in (*desktop_states.values(), pending, cli_only)})
        for status, sid in desktop_states.items():
            self.assertEqual(rows["qoder:" + sid]["status"], status)
        self.assertEqual(rows["qoder:" + pending]["status"], "unknown")
        native, cli = rows["qoder:" + overlap], rows["qoder:" + cli_only]
        self.assertEqual((native["title"], native["cwd"], native["completedAt"]), ("Desktop title", str(self.repo), epoch(ISO)))
        self.assertEqual((cli["title"], cli["cwd"], cli["status"]), ("CLI prompt", cwd, "completed"))
        self.assertIsNone(reader.resume("qoder:" + deleted))
        for suffix in ("-wal", "-shm"):
            self.assertFalse(Path(os.environ["SCX_QODER_DB"] + suffix).exists())

    def test_qoder_desktop_returns_latest_visible_main_turn_text_with_truncation(self):
        db = self.qoder_db()
        sid = self.qoder_desktop(db)
        self.qoder_message(db, sid, 1, turn="past", payload={"text": "Earlier turn"})
        self.qoder_message(db, sid, 2, role="user")
        self.qoder_message(db, sid, 3, role=None, payload={
            "role": "assistant", "parts": [{"type": "thinking", "text": "hidden reasoning"},
                                           {"type": "text", "text": "字" * 17000},
                                           {"type": "tool", "text": "hidden tool output"}],
        })
        self.qoder_message(db, sid, 4, visible=0, payload={"text": "Hidden message"})
        self.qoder_message(db, sid, 5, stream="voice", payload={"text": "Voice message"})
        db.commit()
        reader = QoderReader()
        reader.sessions(time.time())
        ident = "qoder:" + sid
        self.assertEqual(reader.result(ident), {"text": "字" * 16000, "truncated": True})
        self.qoder_message(db, sid, 6, turn="new-turn", role="user")
        db.commit()
        self.assertEqual(reader.result(ident)["text"], agents_module.QODER_NO_ANSWER)
        db.execute("UPDATE chat_sessions SET deleted_at = ? WHERE session_id = ?", (ISO, sid))
        db.commit()
        with self.assertRaises(ValueError):
            reader.result(ident)

    def test_qoder_cli_uses_active_branch_for_status_title_and_result(self):
        sid, cwd = str(uuid.uuid4()), str(self.repo)
        first = prompt(sid, cwd, "First prompt")
        reply = answer(sid, cwd, "Active reply", parentUuid=first["uuid"])
        abandoned = prompt(sid, cwd, "Abandoned prompt")
        failed = answer(sid, cwd, "API error", parentUuid=abandoned["uuid"], isApiErrorMessage=True)
        interrupted = record("user", sid, cwd, "[Request interrupted by user]", parentUuid=reply["uuid"])
        pending = record("user", sid, cwd, "Next turn", parentUuid=reply["uuid"])
        sidechain = answer(sid, cwd, "Side chain", parentUuid=reply["uuid"], isSidechain=True)
        reader = None
        for leaf, status, expected in (
            (reply, "completed", "Active reply"),
            (failed, "failed", agents_module.QODER_NO_ANSWER),
            (interrupted, "interrupted", "Active reply"),
            (pending, "unknown", agents_module.QODER_NO_ANSWER),
            (None, "unknown", agents_module.QODER_NO_ANSWER),
        ):
            with self.subTest(status=status, leaf=bool(leaf)):
                marker = {"type": "active-leaf", "sessionId": sid, "leafUuid": leaf["uuid"] if leaf else None}
                self.qoder_cli(sid, [first, reply, abandoned, failed, interrupted, pending, sidechain, marker])
                reader = reader or QoderReader()
                row, = reader.sessions(time.time())
                self.assertEqual(row["status"], status)
                if leaf is reply:
                    self.assertEqual(row["title"], "First prompt")
                self.assertEqual(reader.result(row["id"])["text"], expected)

    def test_qoder_cli_cache_reparses_changed_files_and_prunes_deleted_files(self):
        sid, cwd = str(uuid.uuid4()), str(self.repo)
        first = prompt(sid, cwd, "First title")
        path = self.qoder_cli(sid, [first])
        reader = QoderReader()
        with mock.patch.object(agents_module, "qoder_transcript", wraps=agents_module.qoder_transcript) as parse:
            self.assertEqual(reader.sessions(STAMP)[0]["title"], "First title")
            stamp = path.stat()
            reader.sessions(STAMP + 8)
            self.assertEqual(parse.call_count, 1)
            path.write_bytes(path.read_bytes().replace(b"First title", b"Other title"))
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000))
            self.assertEqual(path.stat().st_size, stamp.st_size)
            self.assertEqual(reader.sessions(STAMP + 9)[0]["title"], "Other title")
            self.assertEqual(parse.call_count, 2)
            path.unlink()
            self.assertEqual(reader.sessions(STAMP + 10), [])
            self.assertEqual(reader.cli_cache, {})

    def test_qoder_cli_reads_a_long_reply_with_a_total_byte_budget(self):
        sid, cwd = str(uuid.uuid4()), str(self.repo)
        first = prompt(sid, cwd, "First prompt")
        reply = answer(sid, cwd, "x" * (agents_module.TAIL_BYTES + 50), parentUuid=first["uuid"])
        marker = {"type": "active-leaf", "sessionId": sid, "leafUuid": reply["uuid"]}
        path = self.qoder_cli(sid, [first, "x" * (agents_module.MAX_TRANSCRIPT_BYTES * 2), reply, marker])
        reader = QoderReader()
        read_sizes = []
        open_file = Path.open

        def measured_open(file, *args, **kwargs):
            handle = open_file(file, *args, **kwargs)
            if file == path:
                read = handle.read

                def measured_read(size=-1):
                    self.assertGreaterEqual(size, 0)
                    read_sizes.append(size)
                    return read(size)

                handle.read = measured_read
            return handle

        with mock.patch.object(Path, "open", measured_open):
            row, = reader.sessions(time.time())
            self.assertLessEqual(sum(read_sizes), agents_module.MAX_TRANSCRIPT_BYTES)
            read_sizes.clear()
            self.assertEqual(reader.result(row["id"]), {"text": "x" * 16000, "truncated": True})
            self.assertLessEqual(sum(read_sizes), agents_module.MAX_TRANSCRIPT_BYTES)
        self.assertEqual((row["status"], row["title"]), ("completed", "First prompt"))

    def test_qoder_resume_requires_a_matching_cli_record_and_quotes_arguments(self):
        db = self.qoder_db()
        desktop_only = self.qoder_desktop(db)
        overlap = self.qoder_desktop(db)
        db.commit()
        cwd = str(self.root / "it's $(not executed)")
        path = self.qoder_cli(overlap, [prompt(overlap, cwd, "Resume me")])
        wrong_id = self.qoder_desktop(db)
        db.commit()
        self.qoder_cli(wrong_id, [prompt(str(uuid.uuid4()), cwd, "Wrong ID")])
        with mock.patch.dict(os.environ, {"SCX_SOURCES": "qoder"}):
            reader = MultiReader()
        service = Service(reader, Store(self.root / "personal"))
        service.snapshot(force=True)
        ident = "qoder:" + overlap
        resume = reader.resume(ident)
        self.assertTrue(resume["terminal"])
        self.assertEqual(shlex.split(resume["command"]),
                         ["qodercli", "--config-dir", str(path.parents[2].resolve()), "--cwd", cwd, "--resume", overlap])
        self.assertFalse(service.action("open", {"id": ident})["dispatched"])
        with self.assertRaisesRegex(ValueError, "没有可用的打开方式"):
            service.action("open", {"id": "qoder:" + desktop_only})
        self.assertIsNone(reader.resume("qoder:" + wrong_id))
        self.assertIsNone(reader.resume(ident + "\n"))
        self.assertIsNone(reader.resume(ident + "; touch file"))
        path.unlink()
        self.assertIsNone(reader.resume(ident))

    def test_qoder_malformed_sources_leave_other_readers_available(self):
        with self.assertRaises(Absent):
            QoderReader().sessions(time.time())
        db_path = self.root / "invalid.sqlite"
        db_path.write_bytes(b"not SQLite")
        os.environ["SCX_QODER_DB"] = str(db_path)
        with self.assertRaises(Unavailable) as error:
            QoderReader().sessions(time.time())
        self.assertNotIsInstance(error.exception, Absent)
        sid, cwd = str(uuid.uuid4()), str(self.repo)
        malformed = {"type": ["user"], "sessionId": sid}
        first = prompt(sid, cwd, "Working CLI")
        path = self.qoder_cli(sid, ["{", "null", malformed, first, answer(sid, cwd, "OK", parentUuid=first["uuid"])])
        good_root = os.environ["SCX_QODER_DIRS"]
        os.environ["SCX_QODER_DIRS"] = os.pathsep.join([str(db_path), good_root])
        reader = QoderReader()
        self.assertEqual([row["id"] for row in reader.sessions(time.time())], ["qoder:" + sid])
        self.assertEqual(reader.result("qoder:" + sid)["text"], "OK")
        path.unlink()
        os.environ["SCX_QODER_DIRS"] = str(db_path)
        self.transcript(cwd, lambda s: [prompt(s, cwd, "Claude still works")])
        self.codex_project_with_unread()
        snap = self.reader(others=[QoderReader(), ClaudeReader([self.claude])]).snapshot()
        self.assertEqual({s["id"]: s["ok"] for s in snap["source"]["sources"]},
                         {"codex": True, "qoder": False, "claude": True})
        self.assertEqual({s["agent"] for s in snap["sessions"]}, {"claude", "codex"})

    def test_qoder_opt_in_joins_codex_projects_and_preserves_unread_known(self):
        cwd = str(self.repo / "pkg")
        self.codex_project_with_unread()
        sid = str(uuid.uuid4())
        self.qoder_cli(sid, [prompt(sid, cwd, "Qoder session")])
        with mock.patch.dict(os.environ, {"SCX_SOURCES": "codex,qoder"}):
            self.assertEqual(agents_module.enabled_sources(), ("codex", "qoder"))
            reader = MultiReader(codex=CodexReader(self.codex_home))
        snap = Service(reader, Store(self.root / "personal")).snapshot(force=True)
        self.assertEqual([p["id"] for p in snap["projects"]], ["p1"])
        self.assertIs(snap["projects"][0]["unreadKnown"], True)
        self.assertEqual({(s["projectId"], s["agent"], s["unread"]) for s in snap["sessions"]},
                         {("p1", "codex", True), ("p1", "qoder", False)})
        self.assertEqual(snap["unreadBadge"], {"known": True, "count": 1})

    def kimi_session(self, events, *, cwd=None, **state):
        root = self.root / "kimi"
        os.environ["SCX_KIMI_DIRS"] = str(root)
        sid = "session_" + str(uuid.uuid4())
        directory = root / "wd_fixture" / sid
        wire = directory / "agents" / "main" / "wire.jsonl"
        wire.parent.mkdir(parents=True)
        (directory / "state.json").write_text(json.dumps({
            "id": sid, "cwd": str(cwd or self.repo), "createdAt": STAMP * 1000,
            "updatedAt": (STAMP + 20) * 1000, **state,
        }))
        with wire.open("w") as stream:
            for event in events:
                stream.write((event if isinstance(event, str) else json.dumps(event)) + "\n")
        return "kimi:" + sid, wire

    def devin_db(self):
        path = self.root / "devin.sqlite"
        os.environ["SCX_DEVIN_DB"] = str(path)
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        conn.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, working_directory TEXT, title TEXT,
                created_at INTEGER, last_activity_at INTEGER, main_chain_id INTEGER, hidden INTEGER
            );
            CREATE TABLE message_nodes (
                session_id TEXT, node_id INTEGER, parent_node_id INTEGER,
                chat_message TEXT, created_at INTEGER, PRIMARY KEY (session_id, node_id)
            );
        """)
        return conn

    def devin_session(self, conn, *, head=2, cwd=None, title=None, hidden=0, sid=None):
        sid = sid or uuid.uuid4().hex
        conn.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (sid, str(cwd or self.repo), title, STAMP, STAMP + 20, head, hidden))
        return "devin:" + sid

    def devin_node(self, conn, sid, node, parent, role=None, text="", *, reason=None,
                   user_input=None, raw=None, calls=None):
        payload = {"role": role, "content": text, "metadata": {
            "finish_reason": reason, "is_user_input": user_input,
        }, "tool_calls": calls, "thinking": {"thinking": "hidden reasoning"}}
        conn.execute("INSERT INTO message_nodes VALUES (?, ?, ?, ?, ?)",
                     (sid.removeprefix("devin:"), node, parent,
                      raw if raw is not None else json.dumps(payload), STAMP + node))

    def test_kimi_cache_checks_both_state_and_wire_and_prunes_deleted_files(self):
        _, wire = self.kimi_session([kimi_prompt("Initial prompt")], title="Old")
        reader = KimiReader()
        with (mock.patch.object(reader, "parse_state", wraps=reader.parse_state) as parse_state,
              mock.patch.object(reader, "parse_wire", wraps=reader.parse_wire) as parse_wire):
            self.assertEqual(reader.sessions(STAMP)[0]["title"], "Old")
            reader.sessions(STAMP + 8)
            self.assertEqual((parse_state.call_count, parse_wire.call_count), (1, 1))
            state = wire.parents[2] / "state.json"
            state.write_bytes(state.read_bytes().replace(b'"Old"', b'"Renamed"'))
            self.assertEqual(reader.sessions(STAMP + 9)[0]["title"], "Renamed")
            self.assertEqual((parse_state.call_count, parse_wire.call_count), (2, 1))
            stamp = wire.stat()
            with wire.open("a") as stream:
                stream.write(json.dumps({"type": "turn.ended", "turnId": 1, "reason": "done"}) + "\n")
            os.utime(wire, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertEqual(reader.sessions(STAMP + 10)[0]["status"], "completed")
            self.assertEqual((parse_state.call_count, parse_wire.call_count), (2, 2))
            wire.unlink()
            self.assertEqual(reader.sessions(STAMP + 11), [])
            self.assertEqual(reader.cache, {})

    def test_kimi_discovery_status_and_visible_result(self):
        completed, _ = self.kimi_session([
            kimi_prompt("synthetic prompt", origin="skill_activation"), kimi_prompt("  real prompt  "),
            "{malformed", kimi_answer("intermediate"), kimi_answer("latest answer"),
            kimi_answer("tool output", role="tool"), {**kimi_answer("subagent"), "agentId": "agent-1"},
            {"type": "turn.ended", "agentId": "main", "turnId": 1, "reason": "completed",
             "time": (STAMP + 12) * 1000},
        ])
        failed, _ = self.kimi_session([
            {"type": "agent.turn.ended", "turnId": 1, "outcome": "failed"},
        ], title="Saved title")
        interrupted, _ = self.kimi_session([{"type": "turn.ended", "turnId": 1, "reason": "cancelled"}])
        unknown, _ = self.kimi_session([
            kimi_prompt("old"), {"type": "turn.ended", "turnId": 1, "reason": "completed"},
            kimi_prompt("new", turn=2), {"type": "turn.ended", "turnId": 1, "reason": "completed"},
        ], lastTurnReason="completed")
        self.kimi_session([], archived=True)
        self.kimi_session([], cwd="relative")
        self.kimi_session([], id={"malformed": True})
        _, broken_wire = self.kimi_session([])
        (broken_wire.parents[2] / "state.json").write_text("{")
        (broken_wire.parents[2].parent / "session_not_a_directory").touch()
        missing = str(self.root / "absent-kimi")
        os.environ["SCX_KIMI_DIRS"] = missing + os.pathsep + os.environ["SCX_KIMI_DIRS"]
        reader = KimiReader()
        rows = {row["id"]: row for row in reader.sessions(STAMP + 86400)}
        self.assertEqual({sid: row["status"] for sid, row in rows.items()},
                         {completed: "completed", failed: "failed", interrupted: "interrupted", unknown: "unknown"})
        self.assertEqual(rows[completed]["title"], "real prompt")
        self.assertEqual(rows[failed]["title"], "Saved title")
        self.assertEqual(rows[completed]["startedAt"], STAMP)
        self.assertEqual(rows[completed]["completedAt"], STAMP + 12)
        self.assertEqual(rows[completed]["updatedAt"], STAMP + 20)
        self.assertEqual(rows[unknown]["turnId"], 2)
        self.assertEqual(reader.result(completed), {"text": "latest answer", "truncated": False})

    def test_kimi_new_turn_does_not_return_previous_answer(self):
        for start in (kimi_prompt("New prompt", turn=2),
                      {"type": "agent.turn.started", "turnId": 2}):
            with self.subTest(start=start["type"]):
                sid, _ = self.kimi_session([
                    kimi_prompt("Old prompt"), kimi_answer("Old answer"),
                    {"type": "turn.ended", "turnId": 1, "reason": "completed"},
                    start,
                ])
                reader = KimiReader()
                row = next(row for row in reader.sessions(STAMP) if row["id"] == sid)
                self.assertEqual((row["turnId"], row["status"]), (2, "unknown"))
                self.assertEqual(reader.result(sid), {"text": agents_module.QODER_NO_ANSWER,
                                                      "truncated": False})

    def test_kimi_large_files_use_a_strict_byte_budget(self):
        cap = agents_module.MAX_TRANSCRIPT_BYTES
        sid, wire = self.kimi_session([
            kimi_prompt("First prompt"),
            " " * cap,
            kimi_answer("A" * 17_000),
            {"type": "turn.ended", "turnId": 1, "reason": "completed"},
        ])
        _, oversized = self.kimi_session([])
        (oversized.parents[2] / "state.json").write_text(" " * (cap + 1))
        read_bytes = {}
        path_open = Path.open

        def tracked_open(path, *args, **kwargs):
            stream = path_open(path, *args, **kwargs)
            if path.suffix not in (".json", ".jsonl"):
                return stream
            real_read = stream.read

            def bounded_read(size=-1):
                self.assertGreaterEqual(size, 0)
                data = real_read(size)
                read_bytes[path] = read_bytes.get(path, 0) + len(data)
                self.assertLessEqual(read_bytes[path], cap)
                return data

            stream.read = bounded_read
            return stream

        reader = KimiReader()
        with mock.patch.object(Path, "open", tracked_open):
            rows = reader.sessions(STAMP)
            self.assertEqual([(row["id"], row["title"], row["status"]) for row in rows],
                             [(sid, "First prompt", "completed")])
            self.assertEqual(read_bytes[wire], cap)
            read_bytes.clear()
            self.assertEqual(reader.result(sid), {"text": "A" * 16_000, "truncated": True})
            self.assertEqual(read_bytes[wire], cap)

    def test_devin_reads_active_chain_and_filters_hidden_or_malformed_sessions(self):
        db = self.devin_db()
        sid = self.devin_session(db, head=6)
        self.devin_node(db, sid, 1, None, "user", "synthetic", user_input=False)
        self.devin_node(db, sid, 2, 1, "user", "actual first prompt", user_input=True)
        self.devin_node(db, sid, 3, 2, raw="{broken json")
        self.devin_node(db, sid, 4, 3, "assistant", "active answer", reason="stop")
        self.devin_node(db, sid, 5, 2, "assistant", "inactive answer", reason="error")
        self.devin_node(db, sid, 6, 4, "system", "system text")
        hidden = self.devin_session(db, hidden=1)
        self.devin_session(db, cwd="relative")
        self.devin_session(db, sid="invalid;$(command)")
        db.commit()
        reader = DevinReader()
        rows = reader.sessions(STAMP + 86400)
        self.assertEqual([row["id"] for row in rows], [sid])
        self.assertEqual(rows[0]["title"], "actual first prompt")
        self.assertEqual(rows[0]["status"], "completed")
        self.assertEqual(rows[0]["nativeStatus"], "stop")
        self.assertEqual(rows[0]["startedAt"], STAMP + 2)
        self.assertEqual(rows[0]["completedAt"], STAMP + 4)
        self.assertEqual(rows[0]["updatedAt"], STAMP + 20)
        self.assertEqual(reader.result(sid), {"text": "active answer", "truncated": False})
        with self.assertRaises(ValueError):
            reader.result(hidden)
        self.assertIsNone(reader.resume(hidden))

    def test_devin_status_requires_terminal_evidence_and_intact_chain(self):
        db = self.devin_db()
        expected = {}
        for reason, status, calls in (
            ("error", "failed", None), ("cancelled", "interrupted", None),
            (None, "unknown", None), ("tool_calls", "unknown", [{"id": "call"}]),
            ("stop", "unknown", [{"id": "call"}]),
        ):
            sid = self.devin_session(db, title="Saved title")
            self.devin_node(db, sid, 1, None, "user", "prompt", user_input=True)
            self.devin_node(db, sid, 2, 1, "assistant", reason=reason, calls=calls)
            expected[sid] = status
        for parent in (2, 99):
            sid = self.devin_session(db)
            self.devin_node(db, sid, 2, parent, "assistant", "untrusted branch", reason="stop")
            expected[sid] = "unknown"
        ongoing = self.devin_session(db, head=3)
        self.devin_node(db, ongoing, 1, None, "assistant", "old answer", reason="stop")
        self.devin_node(db, ongoing, 3, 1, "user", "", user_input=True)
        expected[ongoing] = "unknown"
        unmarked = self.devin_session(db, head=3)
        self.devin_node(db, unmarked, 1, None, "assistant", "old answer", reason="stop")
        self.devin_node(db, unmarked, 3, 1, "user", "new turn without an input marker")
        expected[unmarked] = "unknown"
        corrupt = self.devin_session(db, head=3)
        self.devin_node(db, corrupt, 1, None, "assistant", "old answer", reason="stop")
        self.devin_node(db, corrupt, 3, 1, raw="{malformed")
        expected[corrupt] = "unknown"
        for role in (123, "unrecognized", {"unexpected": True}):
            sid = self.devin_session(db, head=3)
            self.devin_node(db, sid, 1, None, "assistant", "old answer", reason="stop")
            self.devin_node(db, sid, 3, 1, role)
            expected[sid] = "unknown"
        blank_reply = self.devin_session(db, head=3)
        self.devin_node(db, blank_reply, 1, None, "assistant", "old answer", reason="stop")
        self.devin_node(db, blank_reply, 2, 1, "user", "new turn", user_input=True)
        self.devin_node(db, blank_reply, 3, 2, "assistant")
        expected[blank_reply] = "unknown"
        db.commit()
        reader = DevinReader()
        rows = {row["id"]: row for row in reader.sessions(STAMP + 86400)}
        self.assertEqual({sid: row["status"] for sid, row in rows.items()}, expected)
        self.assertTrue(all(row["completedAt"] is None for row in rows.values()))
        for sid in expected:
            with self.subTest(sid=sid):
                self.assertEqual(reader.result(sid)["text"], agents_module.QODER_NO_ANSWER)

    def test_devin_cache_reopens_changed_database_and_walks_only_changed_chains(self):
        db = self.devin_db()
        first, second = self.devin_session(db), self.devin_session(db)
        for sid in (first, second):
            self.devin_node(db, sid, 2, None, "assistant", "Answer", reason="stop")
        db.commit()
        reader = DevinReader()
        with (mock.patch.object(reader, "conversation", wraps=reader.conversation) as walk,
              mock.patch.object(reader, "connect", wraps=reader.connect) as connect):
            self.assertEqual(len(reader.sessions(STAMP)), 2)
            reader.sessions(STAMP + 8)
            self.assertEqual(walk.call_count, 2)
            self.assertEqual(connect.call_count, 1)
            self.devin_node(db, first, 3, 2, "assistant", "New answer", reason="failed")
            db.execute("UPDATE sessions SET main_chain_id = 3 WHERE id = ?", (first.removeprefix("devin:"),))
            db.commit()
            rows = {r["id"]: r for r in reader.sessions(STAMP + 9)}
            self.assertEqual(rows[first]["status"], "failed")
            self.assertEqual(rows[second]["status"], "completed")
            self.assertEqual(walk.call_count, 3)
            self.assertEqual(connect.call_count, 2)
            db.execute("UPDATE sessions SET last_activity_at = last_activity_at + 1 WHERE id = ?",
                       (second.removeprefix("devin:"),))
            db.execute("UPDATE sessions SET hidden = 1 WHERE id = ?", (first.removeprefix("devin:"),))
            db.commit()
            row, = reader.sessions(STAMP + 10)
            self.assertEqual(row["updatedAt"], STAMP + 21)
            self.assertEqual(walk.call_count, 4)
            self.assertEqual(len(reader.cache), 1)

    def test_devin_bounds_result_and_reads_wal_without_creating_sidecars(self):
        db = self.devin_db()
        sid = self.devin_session(db)
        self.devin_node(db, sid, 2, None, "assistant", "A" * 40_000, reason="stop")
        db.commit()
        path = Path(os.environ["SCX_DEVIN_DB"])
        reader = DevinReader()
        self.assertTrue(path.with_name(path.name + "-wal").exists())
        self.assertEqual(reader.result(sid), {"text": "A" * 16_000, "truncated": True})
        db.close()
        before = path.read_bytes()
        self.assertEqual(reader.sessions(STAMP)[0]["status"], "completed")
        self.assertEqual(reader.result(sid)["text"], "A" * 16_000)
        self.assertFalse(path.with_name(path.name + "-wal").exists())
        self.assertFalse(path.with_name(path.name + "-shm").exists())
        self.assertEqual(path.read_bytes(), before)
        path.with_name(path.name + "-wal").write_bytes(b"uncheckpointed")
        with self.assertRaises(Unavailable):
            reader.sessions(STAMP)
        self.assertFalse(path.with_name(path.name + "-shm").exists())

    def test_kimi_and_devin_resume_quote_directory_and_validate_ids(self):
        cwd = self.root / "folder 'with spaces' $(command)"
        kimi_sid, _ = self.kimi_session([], cwd=cwd)
        db = self.devin_db()
        devin_sid = self.devin_session(db, cwd=cwd)
        db.commit()
        db.close()
        kimi = KimiReader()
        kimi.sessions(STAMP)
        for reader, sid, flag in ((kimi, kimi_sid, "--session"), (DevinReader(), devin_sid, "--resume")):
            binary = str(self.root / "CLI dir" / reader.agent)
            with self.subTest(agent=reader.agent), mock.patch.object(agents_module.shutil, "which", return_value=binary):
                resume = reader.resume(sid)
                self.assertTrue(resume["terminal"])
                self.assertTrue(resume["runnable"])
                self.assertEqual(shlex.split(resume["command"]), ["cd", str(cwd), "&&", binary, flag, sid.split(":")[1]])
                self.assertIn(shlex.quote(str(cwd)), resume["command"])
                for invalid in (sid.split(":")[1], sid + ";pwd", sid + "$(pwd)", reader.agent + ":--option"):
                    self.assertIsNone(reader.resume(invalid))
            with mock.patch.object(agents_module.shutil, "which", return_value=None), \
                    mock.patch.object(Path, "is_file", return_value=False):
                fallback = reader.resume(sid)
                self.assertFalse(fallback["runnable"])
                self.assertEqual(shlex.split(fallback["command"])[3:], [reader.agent, flag, sid.split(":")[1]])

    def test_kimi_and_devin_source_errors_are_isolated_and_sanitized(self):
        for reader in (KimiReader(), DevinReader()):
            with self.assertRaises(Absent):
                reader.sessions(STAMP)
        for var, reader in (("SCX_KIMI_DIRS", KimiReader), ("SCX_DEVIN_DB", DevinReader)):
            os.environ[var] = str(self.root / "missing")
            with self.assertRaises(Absent):
                reader().sessions(STAMP)
        bad_root = self.root / "not-a-directory"
        bad_root.touch()
        os.environ["SCX_KIMI_DIRS"] = str(bad_root)
        self.devin_db().execute("DROP TABLE message_nodes")
        self.codex_project_with_unread()
        with mock.patch.dict(os.environ, {"SCX_SOURCES": "codex,kimi,devin"}):
            snapshot = MultiReader(codex=CodexReader(self.codex_home)).snapshot()
        sources = {item["id"]: item for item in snapshot["source"]["sources"]}
        self.assertEqual({name: state["ok"] for name, state in sources.items()},
                         {"codex": True, "kimi": False, "devin": False})
        for name in ("kimi", "devin"):
            self.assertNotIn(str(self.root), sources[name]["error"])
        self.assertEqual({row["agent"] for row in snapshot["sessions"]}, {"codex"})

    def test_kimi_and_devin_join_codex_projects_and_preserve_unread_known(self):
        cwd = self.repo / "pkg"
        self.codex_project_with_unread()
        self.kimi_session([kimi_prompt("Kimi prompt")], cwd=cwd)
        db = self.devin_db()
        self.devin_session(db, cwd=cwd, head=None, title="Devin session")
        db.commit()
        with mock.patch.dict(os.environ, {"SCX_SOURCES": "codex,kimi,devin"}):
            self.assertEqual(agents_module.enabled_sources(), ("codex", "kimi", "devin"))
            reader = MultiReader(codex=CodexReader(self.codex_home))
        state = Service(reader, Store(self.root / "personal")).snapshot(force=True)
        self.assertEqual([p["id"] for p in state["projects"]], ["p1"])
        self.assertIs(state["projects"][0]["unreadKnown"], True)
        self.assertEqual({(s["projectId"], s["agent"], s["unread"]) for s in state["sessions"]},
                         {("p1", "codex", True), ("p1", "kimi", False), ("p1", "devin", False)})
        self.assertEqual(state["unreadBadge"], {"known": True, "count": 1})

    def test_invalid_external_timestamps_preserve_sources_and_codex_project_activity(self):
        self.codex_project_with_unread()
        qoder_db = self.qoder_db()
        qoder_sid = self.qoder_desktop(qoder_db)
        qoder_db.execute("UPDATE chat_sessions SET created_at = NULL, updated_at = 'invalid'")
        qoder_db.commit()
        devin_db = self.devin_db()
        devin_sid = self.devin_session(devin_db, head=None)
        devin_db.execute("UPDATE sessions SET created_at = 'invalid', last_activity_at = NULL")
        devin_db.commit()
        huge = 10**400
        self.assertIsNone(agents_module.qoder_timestamp(huge))
        kimi_sid, wire = self.kimi_session([{**kimi_prompt("Kimi prompt"), "time": huge}],
                                           createdAt=huge, updatedAt=huge)
        os.utime(wire, (STAMP - 20, STAMP - 20))

        readers = [QoderReader(), KimiReader(), DevinReader()]
        expected = {"qoder:" + qoder_sid: 0.0, kimi_sid: STAMP - 20, devin_sid: 0.0}
        for reader in readers:
            with self.subTest(agent=reader.agent):
                row, = reader.sessions(STAMP)
                self.assertEqual(row["updatedAt"], expected[row["id"]])

        store = Store(self.root / "personal")
        state = Service(self.reader(others=readers), store).snapshot(force=True)
        self.assertEqual({s["id"]: s["updatedAt"] for s in state["sessions"]},
                         {"codex-session": STAMP, **expected})
        self.assertEqual({s["projectId"] for s in state["sessions"]}, {"p1"})
        self.assertTrue(all(source["ok"] for source in state["source"]["sources"]))
        self.assertEqual(state["projects"][0]["updatedAt"], STAMP)

        # A snapshot producer that still passes null must not break enrichment.
        next(s for s in state["sessions"] if s["id"] == devin_sid)["updatedAt"] = None
        self.assertEqual(store.enrich(state)["projects"][0]["updatedAt"], STAMP)

    def test_opt_in_sources_enable_claude_cleanly(self):
        with mock.patch.dict(os.environ, {"SCX_SOURCES": "codex,claude"}):
            self.assertEqual(agents_module.enabled_sources(), ("codex", "claude"))
            reader = MultiReader(codex=object())
        self.assertEqual([type(r) for r in reader.others], [ClaudeReader])
        with mock.patch.dict(os.environ, {"SCX_SOURCES": "claude"}):
            self.assertEqual(agents_module.enabled_sources(), ("claude",))

    def test_scratch_runs_in_temp_folders_are_not_projects(self):
        cwd = str(self.repo)
        self.transcript(cwd, lambda s: [prompt(s, cwd, "临时探测"), answer(s, cwd, "ok")])
        os.environ.pop("SCX_SKIP_TEMP")
        snap = self.reader().snapshot()
        self.assertEqual((snap["sessions"], snap["projects"]), ([], []))
        (self.codex_home / ".codex-global-state.json").write_text(json.dumps({"local-projects": {"p1": {"name": "Repo", "rootPaths": [cwd]}}}))
        import sqlite3
        with closing(sqlite3.connect(self.codex_home / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id TEXT, cwd TEXT, title TEXT, updated_at INTEGER, archived INTEGER)")
        with closing(sqlite3.connect(self.codex_home / "thread_history_1.sqlite")) as db, db:
            db.execute("CREATE TABLE thread_turns(thread_id TEXT,turn_id TEXT,status TEXT,started_at INTEGER,completed_at INTEGER,rollout_ordinal INTEGER)")
        # A folder the user imported into Codex counts even when it is under a temp folder.
        self.assertEqual(len(self.reader().snapshot()["sessions"]), 1)

    def test_iso_timestamps_from_both_agents(self):
        self.assertAlmostEqual(epoch("2026-11-18T03:57:41.07Z"), epoch("2026-11-18T03:57:41.070000+00:00"))
        self.assertAlmostEqual(epoch("2026-11-13T05:52:49.669519958-08:00"), epoch("2026-11-13T13:52:49.669519Z"))
        self.assertIsNone(epoch("not a date"))

    def test_stdio_launcher_runs_from_any_folder_for_claude_code(self):
        installed = self.root / "installed plugin"
        shutil.copytree(SOURCE, installed / "src", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(REPO / "assets", installed / "assets")
        cwd = str(self.repo)
        sid = self.transcript(cwd, lambda s: [prompt(s, cwd, "from launcher"), answer(s, cwd, "ok")])
        manifest = json.loads((REPO / ".claude-plugin/plugin.json").read_text())["mcpServers"]["supercodex"]
        args = [a.replace("${CLAUDE_PLUGIN_ROOT}", str(installed)) for a in manifest["args"]]
        env = {**os.environ, "CODEX_HOME": str(self.codex_home), "SCX_DATA_DIR": str(self.root / "personal"),
               "SCX_CLAUDE_DIRS": str(self.claude), "SCX_SOURCES": "codex,claude"}
        env.pop("PYTHONPATH", None)
        messages = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {}}}]
        proc = subprocess.run([sys.executable, *args], cwd=self.root, env=env, text=True, capture_output=True, timeout=20,
                              input="\n".join(json.dumps(m) for m in messages) + "\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        replies = {r["id"]: r for r in map(json.loads, proc.stdout.splitlines())}
        sessions = json.loads(replies[2]["result"]["content"][0]["text"])["sessions"]
        self.assertEqual([(s["id"], s["agent"]) for s in sessions], [(f"claude:{sid}", "claude")])

    def test_every_manifest_and_the_ui_bridge_carry_one_version(self):
        versions = {name: json.loads((REPO / name).read_text())["version"] for name in ("plugin.json", ".codex-plugin/plugin.json", ".claude-plugin/plugin.json")}
        self.assertEqual(set(versions.values()), {__version__}, versions)
        self.assertIn(f"version: '{__version__}'", (SOURCE / "supercodex/web/mcp-bridge.js").read_text())
        marketplace = json.loads((REPO / ".claude-plugin/marketplace.json").read_text())
        self.assertEqual(marketplace["plugins"][0]["name"], json.loads((REPO / ".claude-plugin/plugin.json").read_text())["name"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
