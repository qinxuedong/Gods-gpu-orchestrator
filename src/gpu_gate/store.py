"""SQLite 轻量化任务与仲裁事件持久化（WAL 模式，线程安全）。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


class JobStore:
    """保存队列任务、待重提 ComfyUI workflow 与硬抢占/人工干预审计记录。"""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    base_priority INTEGER NOT NULL DEFAULT 20,
                    priority_boost INTEGER NOT NULL DEFAULT 0,
                    is_requeued INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    preempt_count INTEGER NOT NULL DEFAULT 0,
                    preempt_reason TEXT NOT NULL DEFAULT '',
                    request_method TEXT NOT NULL DEFAULT 'POST',
                    request_path TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL DEFAULT '',
                    partial_text TEXT NOT NULL DEFAULT '',
                    upstream_job_id TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, updated_at);

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    level TEXT NOT NULL,
                    category TEXT NOT NULL,
                    message TEXT NOT NULL,
                    detail_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts DESC);
                """
            )
            self._conn.commit()
            self._compact_payloads_locked()

    def _compact_payloads_locked(self) -> None:
        """清理历史非 ComfyUI 及已终态 ComfyUI 的大 payload，避免多模态 base64 撑爆库文件。"""
        c1 = self._conn.execute(
            "UPDATE jobs SET payload_json = '' WHERE kind != 'comfyui_prompt' AND payload_json != ''"
        ).rowcount
        c2 = self._conn.execute(
            "UPDATE jobs SET payload_json = '' "
            "WHERE kind = 'comfyui_prompt' AND status IN ('completed', 'failed', 'cancelled') AND payload_json != ''"
        ).rowcount
        if (c1 or 0) + (c2 or 0) > 0:
            self._conn.commit()
            try:
                self._conn.execute("VACUUM")
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass

    def upsert_job(self, job: dict[str, Any]) -> None:
        now = time.time()
        keep_payload = job["kind"] == "comfyui_prompt" and job["status"] not in ("completed", "failed", "cancelled")
        stored_payload = job.get("payload_json", "") if keep_payload else ""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs (
                    id, kind, agent_id, model, base_priority, priority_boost, is_requeued,
                    status, preempt_count, preempt_reason, request_method, request_path,
                    payload_json, partial_text, upstream_job_id, error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    model=excluded.model,
                    base_priority=excluded.base_priority,
                    priority_boost=excluded.priority_boost,
                    is_requeued=excluded.is_requeued,
                    status=excluded.status,
                    preempt_count=excluded.preempt_count,
                    preempt_reason=excluded.preempt_reason,
                    payload_json=CASE
                        WHEN excluded.kind = 'comfyui_prompt'
                             AND excluded.status NOT IN ('completed', 'failed', 'cancelled')
                        THEN jobs.payload_json
                        ELSE ''
                    END,
                    partial_text=excluded.partial_text,
                    upstream_job_id=excluded.upstream_job_id,
                    error=excluded.error,
                    updated_at=excluded.updated_at
                """,
                (
                    job["id"],
                    job["kind"],
                    job["agent_id"],
                    job.get("model", ""),
                    int(job.get("base_priority", 20)),
                    int(job.get("priority_boost", 0)),
                    1 if job.get("is_requeued") else 0,
                    job["status"],
                    int(job.get("preempt_count", 0)),
                    job.get("preempt_reason", ""),
                    job.get("request_method", "POST"),
                    job.get("request_path", ""),
                    stored_payload,
                    job.get("partial_text", ""),
                    job.get("upstream_job_id", ""),
                    job.get("error", ""),
                    float(job.get("created_at", now)),
                    now,
                ),
            )
            self._conn.commit()

    def list_recent_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT id, kind, agent_id, model, base_priority, priority_boost, is_requeued, "
                "status, preempt_count, preempt_reason, request_method, request_path, "
                "upstream_job_id, error, created_at, updated_at, length(partial_text) AS partial_len "
                "FROM jobs ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            )
            return [dict(row) for row in cur.fetchall()]

    def list_pending_comfyui_jobs(self) -> list[dict[str, Any]]:
        """重启或恢复后找回尚未完成的 ComfyUI 异步 workflow 任务。"""
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM jobs WHERE kind='comfyui_prompt' "
                "AND status IN ('queued', 'preempted_waiting', 'running') "
                "AND payload_json != '' ORDER BY created_at ASC"
            )
            return [dict(row) for row in cur.fetchall()]

    def add_event(self, category: str, message: str, level: str = "info", detail: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (ts, level, category, message, detail_json) VALUES (?, ?, ?, ?, ?)",
                (time.time(), level, category, message, json.dumps(detail or {}, ensure_ascii=False)),
            )
            # 控制事件表规模，保留最新 2000 条
            self._conn.execute(
                "DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 2000)"
            )
            self._conn.commit()

    def list_events(self, limit: int = 40) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT id, ts, level, category, message, detail_json FROM events ORDER BY id DESC LIMIT ?",
                (limit,),
            )
            rows = []
            for r in cur.fetchall():
                d = dict(r)
                try:
                    d["detail"] = json.loads(d.pop("detail_json") or "{}")
                except Exception:
                    d["detail"] = {}
                rows.append(d)
            return rows

    def close(self) -> None:
        with self._lock:
            self._conn.close()
