# -*- coding: utf-8 -*-
"""
sessions.py —— 会话持久化（2026-12-04，P1）
=========================================
与业务库解耦：默认写本地 SQLite `data/sessions.db`；配置 CHATBI_SESSION_DSN
时改用 Postgres（写账号，与 chatbi_ro 只读账号物理隔离）。

为什么不复用 db.py 的业务库连接：
  - 业务库走 chatbi_ro 只读账号（最小权限原则），会话要写入，不能混用；
  - 方言差异锁在这一层，main.py 只认 dict，不关心底层是 SQLite 还是 PG。

表结构两方言通用：id 用 UUID 文本，不用自增，避免 SQLite/PG 主键方言差异。
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SQLITE_PATH = os.path.join(BASE_DIR, "data", "sessions.db")
SESSION_DSN = os.getenv("CHATBI_SESSION_DSN", "").strip()
CN_TZ = timezone(timedelta(hours=8))


def _now() -> str:
    # 毫秒级：同一秒内 user/assistant 两条消息也要有稳定先后（UUID 排序是随机的）
    t = datetime.now(CN_TZ)
    return t.strftime("%Y-%m-%d %H:%M:%S.") + f"{t.microsecond // 1000:03d}"


def _connect():
    """返回 (conn, dialect)。调用方负责 close。"""
    if SESSION_DSN:
        import psycopg
        conn = psycopg.connect(SESSION_DSN, autocommit=True)
        return conn, "postgres"
    os.makedirs(os.path.dirname(SQLITE_PATH), exist_ok=True)
    conn = sqlite3.connect(SQLITE_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn, "sqlite"


def init_db() -> None:
    conn, _ = _connect()
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS chat_session (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS chat_message (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                events_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_msg_session ON chat_message(session_id)")
        conn.commit()
    finally:
        conn.close()


def _rows(cur) -> List[Dict[str, Any]]:
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def create_session(title: str = "新对话") -> Dict[str, Any]:
    sid = uuid.uuid4().hex
    now = _now()
    conn, dialect = _connect()
    try:
        cur = conn.cursor()
        if dialect == "postgres":
            cur.execute(
                "INSERT INTO chat_session (id,title,created_at,updated_at) VALUES (%s,%s,%s,%s)",
                (sid, title[:120], now, now))
        else:
            cur.execute(
                "INSERT INTO chat_session (id,title,created_at,updated_at) VALUES (?,?,?,?)",
                (sid, title[:120], now, now))
        conn.commit()
        return {"id": sid, "title": title[:120], "created_at": now, "updated_at": now}
    finally:
        conn.close()


def list_sessions(limit: int = 50) -> List[Dict[str, Any]]:
    conn, dialect = _connect()
    try:
        cur = conn.cursor()
        if dialect == "postgres":
            cur.execute(
                "SELECT id,title,created_at,updated_at FROM chat_session "
                "ORDER BY updated_at DESC LIMIT %s", (min(max(limit, 1), 200),))
        else:
            cur.execute(
                "SELECT id,title,created_at,updated_at FROM chat_session "
                "ORDER BY updated_at DESC LIMIT ?", (min(max(limit, 1), 200),))
        return _rows(cur)
    finally:
        conn.close()


def get_session(session_id: str) -> Optional[Dict[str, Any]]:
    conn, dialect = _connect()
    try:
        cur = conn.cursor()
        p = "%s" if dialect == "postgres" else "?"
        cur.execute(f"SELECT id,title,created_at,updated_at FROM chat_session WHERE id={p}",
                    (session_id,))
        rows = _rows(cur)
        if not rows:
            return None
        cur.execute(
            f"SELECT id,role,content,events_json,created_at FROM chat_message "
            f"WHERE session_id={p} ORDER BY created_at ASC, id ASC", (session_id,))
        messages = []
        for m in _rows(cur):
            try:
                events = json.loads(m.pop("events_json") or "[]")
            except (TypeError, ValueError):
                events = []
            m["events"] = events
            messages.append(m)
        return {**rows[0], "messages": messages}
    finally:
        conn.close()


def delete_session(session_id: str) -> bool:
    conn, dialect = _connect()
    try:
        cur = conn.cursor()
        p = "%s" if dialect == "postgres" else "?"
        cur.execute(f"DELETE FROM chat_message WHERE session_id={p}", (session_id,))
        cur.execute(f"DELETE FROM chat_session WHERE id={p}", (session_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def append_message(session_id: str, role: str, content: str,
                   events: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """追加一条消息并刷新会话的 updated_at（列表按最近活动排序）。"""
    mid = uuid.uuid4().hex
    now = _now()
    try:
        events_json = json.dumps(events or [], ensure_ascii=False)
    except (TypeError, ValueError):
        events_json = "[]"
    conn, dialect = _connect()
    try:
        cur = conn.cursor()
        p = "%s" if dialect == "postgres" else "?"
        cur.execute(
            f"INSERT INTO chat_message (id,session_id,role,content,events_json,created_at) "
            f"VALUES ({p},{p},{p},{p},{p},{p})",
            (mid, session_id, role, (content or "")[:8000], events_json, now))
        cur.execute(f"UPDATE chat_session SET title=CASE WHEN title='新对话' AND {p}='user' "
                    f"THEN substr({p},1,40) ELSE title END, updated_at={p} WHERE id={p}",
                    (role, (content or "")[:40], now, session_id))
        conn.commit()
        return {"id": mid, "role": role, "content": content, "created_at": now}
    finally:
        conn.close()
