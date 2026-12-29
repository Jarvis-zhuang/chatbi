# -*- coding: utf-8 -*-
"""
feedback.py —— bad case 回流（2026-12-11）
==========================================
闭环：用户点踩 → 存反馈 → 从会话轨迹归因 → 人工确认 → 晋升候选 golden
      → 独立回归集验证 → 决定补数据 / 补示例 / 调阈值（离线 + 灰度）

为什么不碰 text2sql 主链路：
  回流是【数据层】的事，不是【策略层】的事。改检索代码就要跑 32 题回归、
  还可能引入新 bug；而反馈采集只读会话 trajectory，对线上行为零影响。
  这条边界也是面试要讲清的：阈值不实时改，回流先攒证据。

三层隔离（沿用 sessions.py 的架构决定）：
  - 业务库 data/chatbi.db：chatbi_ro 只读，问数专用，反馈绝不写进去；
  - 会话库 data/sessions.db：本模块与 sessions 共用（都是"系统侧写库"）；
  - 候选 golden 存 data/badcase_candidates.jsonl：append-only，已进 .gitignore。

尺子先校准（check_gold.py 的原则延伸到回流）：
  promote 时不接受"用户说对的 SQL"直接进回归集——必须先 validate_sql
  再实际执行确认非空。脏 gold 会让回归数字失真，比没有回归更危险。

"归因建议"是规则化的、可解释的，不是 LLM 判的：
  和写操作护栏同理——漏判时你要能说清"为什么这么判"，概率归因做不到。
  classify() 只给建议，人工 reason_final 可覆盖。
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import db
import text2sql

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 与 sessions.py 同源：默认本地 SQLite；配置 DSN 时走 PG（写账号，与 chatbi_ro 隔离）。
# 额外口子 CHATBI_FEEDBACK_DB 只给单测注入临时库用，生产不设。
SESSION_DSN = os.getenv("CHATBI_SESSION_DSN", "").strip()
FEEDBACK_DB = os.getenv("CHATBI_FEEDBACK_DB", "").strip()
SQLITE_PATH = FEEDBACK_DB or os.path.join(BASE_DIR, "data", "sessions.db")
CANDIDATES_PATH = os.getenv(
    "CHATBI_FEEDBACK_CANDIDATES",
    os.path.join(BASE_DIR, "data", "badcase_candidates.jsonl"),
)
CN_TZ = timezone(timedelta(hours=8))

VALID_VERDICTS = ("good", "bad")
VALID_REASONS = (
    "metric_recall",     # 口径没召回：该命中的指标不在检索结果里 → 补同义词/定义
    "table_recall",      # 选表没选对：关键词表没覆盖这种问法 → 补 TABLE_KEYWORDS
    "guard_refuse",      # 误拦：合法问题被写操作/注入护栏拒了 → 调护栏词表
    "execution_error",   # 执行报错：SQL 方言/语法问题
    "generation_failure",  # 没生成 SQL（既非拒答也非报错）
    "sql_logic",         # SQL 逻辑错：值算错或口径理解错 → 补 few-shot
    "selfcheck_suspect",  # 自检提示可疑但没拦住
    "other",             # 兜底：人工补充
)


def _now() -> str:
    t = datetime.now(CN_TZ)
    return t.strftime("%Y-%m-%d %H:%M:%S.") + f"{t.microsecond // 1000:03d}"


def _connect() -> Tuple[Any, str]:
    """返回 (conn, dialect)。调用方负责 close。方言差异锁在这一层。"""
    if SESSION_DSN:
        import psycopg
        return psycopg.connect(SESSION_DSN, autocommit=True), "postgres"
    os.makedirs(os.path.dirname(SQLITE_PATH), exist_ok=True)
    conn = sqlite3.connect(SQLITE_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn, "sqlite"


def _rows(cur) -> List[Dict[str, Any]]:
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def init_db() -> None:
    """建反馈表。IF NOT EXISTS 保证幂等，可随服务启动反复调用。"""
    conn, _ = _connect()
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS chat_feedback (
                id TEXT PRIMARY KEY,
                message_id TEXT NOT NULL,
                session_id TEXT NOT NULL DEFAULT '',
                question TEXT NOT NULL,
                verdict TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                reason_final TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                expected_sql TEXT NOT NULL DEFAULT '',
                expected_metric TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_fb_status ON chat_feedback(status)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_fb_message ON chat_feedback(message_id)")
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- 轨迹提取
def _parse_events(events: Any) -> Dict[str, Any]:
    """从 ask_stream 的事件列表里摊开检索现场。事件名对齐 text2sql.ask_stream。

    为什么从 events_json 取而不是重新检索一遍：
      用户点踩的是【那一轮】的结果。事后重跑，数据/prompt/向量可能已变，
      归因就对不上了。留现场快照才能复盘"当时到底召回了什么"。
    """
    if isinstance(events, str):
        try:
            events = json.loads(events or "[]")
        except (TypeError, ValueError):
            events = []
    events = events or []

    tables: List[str] = []
    metrics: List[str] = []
    sql = ""
    selfchecks: List[str] = []
    refused = False
    error = ""
    has_result = False

    for e in events:
        if not isinstance(e, dict):
            continue
        kind = e.get("event") or ""
        title = e.get("title") or ""
        text = e.get("text") or ""
        if kind == "refuse":
            refused = True
        elif kind == "error" and not error:
            error = text
        elif kind == "result":
            has_result = True
        elif kind == "sql":
            sql = text  # 自修正循环可能有多条，取最后一条 = 最终采纳的
        elif kind == "selfcheck":
            selfchecks.append(text)
        elif kind == "step" and title == "选表":
            tables = [t for t in text.split("、") if t]
        elif kind == "step" and title == "口径检索" and "未命中" not in text:
            metrics = [m for m in text.split("、") if m]

    return {
        "tables": tables, "metrics": metrics, "sql": sql,
        "selfchecks": selfchecks, "refused": refused,
        "error": error, "has_result": has_result,
        "event_count": len(events),
    }


def _message_row(message_id: str) -> Optional[Dict[str, Any]]:
    conn, dialect = _connect()
    try:
        cur = conn.cursor()
        p = "%s" if dialect == "postgres" else "?"
        cur.execute(
            f"SELECT id, session_id, role, content, events_json, created_at "
            f"FROM chat_message WHERE id={p}", (message_id,))
        rows = _rows(cur)
        return rows[0] if rows else None
    finally:
        conn.close()


def trace_for_message(message_id: str) -> Optional[Dict[str, Any]]:
    """给前端/CLI 看的归因快照：消息本体 + 检索现场。找不到返回 None。"""
    row = _message_row(message_id)
    if row is None:
        return None
    try:
        events = json.loads(row.pop("events_json") or "[]")
    except (TypeError, ValueError):
        events = []
    return {**row, **_parse_events(events)}


def classify(trace: Dict[str, Any], expected_sql: str = "",
             expected_metric: str = "") -> Tuple[str, str]:
    """规则化归因建议 → (reason_code, evidence)。只读轨迹，不调模型。

    顺序即优先级：先判护栏/执行这类"链路没走完"的，再判召回，最后判生成质量。
    expected_metric 由人工填；填了才能区分"口径没召回"和"召回了但用错"。
    """
    ev: List[str] = []
    if trace.get("tables"):
        ev.append("tables=" + "/".join(trace["tables"]))
    if trace.get("metrics"):
        ev.append("metrics=" + "/".join(trace["metrics"]))
    if trace.get("sql"):
        ev.append("sql=" + trace["sql"][:120].replace("\n", " "))
    if trace.get("refused"):
        ev.append("refused")
    if trace.get("error"):
        ev.append("error=" + trace["error"][:80])
    if trace.get("selfchecks"):
        ev.append(f"selfcheck x{len(trace['selfchecks'])}")
    evidence = " | ".join(ev) or "无轨迹证据"

    if trace.get("refused"):
        return "guard_refuse", evidence
    if trace.get("error") and not trace.get("has_result"):
        return "execution_error", evidence
    if expected_metric and expected_metric not in (trace.get("metrics") or []):
        return "metric_recall", evidence
    if not trace.get("sql"):
        return "generation_failure", evidence
    if expected_sql and trace.get("sql"):
        return "sql_logic", evidence + "（需人工判：值算错 or 形状错）"
    if trace.get("selfchecks"):
        return "selfcheck_suspect", evidence
    return "other", evidence


# ---------------------------------------------------------------- 反馈 CRUD
def record_feedback(message_id: str, verdict: str, reason: str = "",
                    note: str = "", expected_sql: str = "",
                    expected_metric: str = "") -> Dict[str, Any]:
    """落一条反馈。message_id 是 assistant 消息的 id；问题/会话自动带出。

    重复提交同一条消息不报错：同一 id 再反馈是"改主意"，覆盖最新一条更合理，
    也不能让一个人反复点踩把候选池刷屏。
    """
    if verdict not in VALID_VERDICTS:
        raise ValueError(f"verdict must be one of {VALID_VERDICTS}")
    mid = (message_id or "").strip()
    if not mid:
        raise ValueError("message_id is required")

    row = _message_row(mid)
    trace = _parse_events((row or {}).get("events_json") or "[]") if row else {}
    question = (row or {}).get("content") or ""
    # assistant content 是回答文本；问题在同源 user 消息里，用 session_id 反查首条 user
    session_id = (row or {}).get("session_id") or ""
    if session_id:
        conn, dialect = _connect()
        try:
            cur = conn.cursor()
            p = "%s" if dialect == "postgres" else "?"
            cur.execute(
                f"SELECT content FROM chat_message WHERE session_id={p} "
                f"AND role='user' ORDER BY created_at ASC, id ASC LIMIT 1", (session_id,))
            found = _rows(cur)
            if found:
                question = found[0]["content"]
        finally:
            conn.close()

    suggested, evidence = classify(trace, expected_sql, expected_metric) if verdict == "bad" else ("", "")
    fid = uuid.uuid4().hex
    now = _now()
    conn, dialect = _connect()
    try:
        cur = conn.cursor()
        p = "%s" if dialect == "postgres" else "?"
        # 同 message_id 先关掉旧反馈（保留历史，不物理删：审计要留痕）
        cur.execute(f"UPDATE chat_feedback SET status='dismissed' "
                    f"WHERE message_id={p} AND status='open'", (mid,))
        cur.execute(
            f"INSERT INTO chat_feedback (id,message_id,session_id,question,verdict,reason,"
            f"reason_final,note,expected_sql,expected_metric,status,created_at) "
            f"VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})",
            (fid, mid, session_id, (question or "")[:8000], verdict, suggested,
             (reason or "").strip() or suggested, (note or "")[:2000],
             (expected_sql or "")[:8000], (expected_metric or "")[:200], "open", now))
        conn.commit()
    finally:
        conn.close()
    return {
        "id": fid, "message_id": mid, "verdict": verdict,
        "reason_suggested": suggested, "evidence": evidence,
        "question": question, "created_at": now,
    }


def list_feedback(status: str = "", limit: int = 50) -> List[Dict[str, Any]]:
    conn, dialect = _connect()
    try:
        cur = conn.cursor()
        p = "%s" if dialect == "postgres" else "?"
        n = min(max(int(limit or 50), 1), 200)
        if status:
            cur.execute(f"SELECT * FROM chat_feedback WHERE status={p} "
                        f"ORDER BY created_at DESC LIMIT {p}", (status, n))
        else:
            cur.execute(f"SELECT * FROM chat_feedback ORDER BY created_at DESC LIMIT {p}", (n,))
        return _rows(cur)
    finally:
        conn.close()


def stats() -> Dict[str, Any]:
    conn, _ = _connect()
    try:
        cur = conn.cursor()
        cur.execute("SELECT verdict, reason_final AS reason, status, COUNT(*) AS n "
                    "FROM chat_feedback GROUP BY verdict, reason_final, status")
        rows = _rows(cur)
    finally:
        conn.close()
    by_verdict: Dict[str, int] = {}
    by_reason: Dict[str, int] = {}
    by_status: Dict[str, int] = {}
    for r in rows:
        n = int(r["n"])
        by_verdict[r["verdict"]] = by_verdict.get(r["verdict"], 0) + n
        by_status[r["status"]] = by_status.get(r["status"], 0) + n
        if r["reason"]:
            by_reason[r["reason"]] = by_reason.get(r["reason"], 0) + n
    return {"total": sum(by_verdict.values()), "by_verdict": by_verdict,
            "by_reason": by_reason, "by_status": by_status}


# ---------------------------------------------------------------- 晋升 golden
def _read_candidates() -> List[Dict[str, Any]]:
    if not os.path.exists(CANDIDATES_PATH):
        return []
    out = []
    with open(CANDIDATES_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except (TypeError, ValueError):
                continue  # 坏行跳过，不让一条脏 JSON 毁掉整个候选池
    return out


def promote(feedback_id: str) -> Dict[str, Any]:
    """人工确认后把 bad case 晋升为候选 golden case。

    三道闸：① 必须是 open 且 verdict=bad；② expected_sql 通过安全校验；
    ③ 实际执行非空。任何一道不过就拒绝——这是 check_gold.py 的原则延伸：
    "gold SQL 跑出空结果说明题目本身有问题，不是模型有问题"。

    写进的是【候选】不是 eval_set.json：正式 golden set 必须人工逐条验收后
    才能合入，工具不替人做这个决定。
    """
    conn, dialect = _connect()
    try:
        cur = conn.cursor()
        p = "%s" if dialect == "postgres" else "?"
        cur.execute(f"SELECT * FROM chat_feedback WHERE id={p}", (feedback_id,))
        rows = _rows(cur)
    finally:
        conn.close()
    if not rows:
        raise ValueError("feedback not found")
    fb = rows[0]
    if fb["status"] != "open" or fb["verdict"] != "bad":
        raise ValueError(f"only open+bad feedback can be promoted (status={fb['status']})")

    sql = (fb.get("expected_sql") or "").strip()
    if not sql:
        raise ValueError("expected_sql is required to promote")
    ok, why = text2sql.validate_sql(sql)
    if not ok:
        raise ValueError(f"expected_sql failed safety validation: {why}")
    cols, rows_out, _ = db.execute_sql(sql)
    if not rows_out:
        raise ValueError("expected_sql returns empty rows — bad gold question")

    existing = _read_candidates()
    if any(c.get("feedback_id") == feedback_id for c in existing):
        raise ValueError("already promoted")

    bc_id = f"BC-{len(existing) + 1:03d}"
    rec = {
        "id": bc_id, "feedback_id": feedback_id,
        "q": fb["question"], "type": "sql", "sql": sql,
        "reason": fb.get("reason_final") or fb.get("reason") or "",
        "session_id": fb.get("session_id") or "",
        "created_at": _now(),
    }
    os.makedirs(os.path.dirname(CANDIDATES_PATH), exist_ok=True)
    with open(CANDIDATES_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    conn, dialect = _connect()
    try:
        cur = conn.cursor()
        p = "%s" if dialect == "postgres" else "?"
        cur.execute(f"UPDATE chat_feedback SET status='promoted' WHERE id={p}", (feedback_id,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "candidate_id": bc_id, "candidates_total": len(existing) + 1}


def dismiss(feedback_id: str) -> Dict[str, Any]:
    """人工判定不是问题（误报/已修复），关掉即可，不产生候选。"""
    conn, dialect = _connect()
    try:
        cur = conn.cursor()
        p = "%s" if dialect == "postgres" else "?"
        cur.execute(f"UPDATE chat_feedback SET status='dismissed' WHERE id={p}", (feedback_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise ValueError("feedback not found")
    finally:
        conn.close()
    return {"ok": True, "id": feedback_id}


def export_eval_set(out_path: str) -> Dict[str, Any]:
    """把候选 golden 导出成 eval.py --set 能直接吃的 JSON。

    导出的是候选，不是正式集：eval.py --set badcase_eval.json 跑分后
    由人决定是否合入 eval_set.json。held-out 集永不动（锁定规则）。
    """
    cases = _read_candidates()
    payload = {
        "meta": {
            "desc": "bad case 回流候选集：人工确认后由 feedback.export_eval_set 导出，"
                    "尚未合入正式 eval_set.json；held-out 集不受影响。",
            "anchor_date": text2sql.get_anchor_date(),
            "created": _now(),
        },
        "cases": [{"id": c["id"], "q": c["q"], "type": c["type"], "sql": c["sql"]} for c in cases],
    }
    path = out_path if os.path.isabs(out_path) else os.path.join(BASE_DIR, out_path)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return {"path": path, "cases": len(payload["cases"])}
