# -*- coding: utf-8 -*-
"""
runs.py —— SSE 断线续传的事件缓冲（P3 · 2026-12-04）
=====================================================
核心思想：**执行与连接解耦**。
  - 问数在后台线程里跑完（客户端断开也不受影响）；
  - 事件按 seq 顺序存进内存缓冲；
  - 客户端断线后带 run_id + after_seq 重连，从断点补发，不重跑查询、不重复烧 LLM。

为什么不用 asyncio 队列：text2sql.ask_stream 是同步生成器（阻塞调用），
线程 + 锁是最小改动方案；每个请求的 DB 连接都是短命的，线程安全由锁保证。
缓冲是进程内存态：重启即失效（客户端会拿到 404，重新提问即可），
落库由 sessions.py 负责，所以已完成对话不受影响。
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

import sessions
import text2sql

_RUN_TTL_S = 600          # 完成/失败后的缓冲保留时长：足够页面刷新重连
_MAX_RUNS = 100           # 进程内存上限，防泄漏


class RunBuffer:
    """一次问数执行的事件缓冲。seq 从 1 开始，单调递增；after_seq=0 表示从头补发。"""

    def __init__(self, run_id: str, session_id: str, question: str):
        self.run_id = run_id
        self.session_id = session_id
        self.question = question
        self.events: List[Dict[str, Any]] = []
        self.status = "running"  # running | done | error
        self.created_at = time.time()
        self._lock = threading.Lock()

    def append(self, ev: Dict[str, Any]) -> int:
        with self._lock:
            item = dict(ev)
            # seq 必须从 1 开始：snapshot_after(after_seq=0) 用 seq > after_seq 过滤，
            # 从 0 起会让第一条事件（如能力清单直答的唯一 glossary）永远发不出去。
            item["seq"] = len(self.events) + 1
            self.events.append(item)
            return item["seq"]

    def snapshot_after(self, after_seq: int) -> Tuple[List[Dict[str, Any]], str]:
        with self._lock:
            pending = [dict(e) for e in self.events if e.get("seq", 0) > after_seq]
            return pending, self.status


_RUNS: "OrderedDict[str, RunBuffer]" = OrderedDict()
_RUNS_LOCK = threading.Lock()


def _prune_locked() -> None:
    """调用方必须已持有 _RUNS_LOCK。只清已完成且过期的，正在跑的永远保留。"""
    now = time.time()
    stale = [rid for rid, r in _RUNS.items()
             if r.status != "running" and now - r.created_at > _RUN_TTL_S]
    for rid in stale:
        _RUNS.pop(rid, None)
    while len(_RUNS) > _MAX_RUNS:
        _RUNS.popitem(last=False)


def get_run(run_id: str) -> Optional[RunBuffer]:
    with _RUNS_LOCK:
        return _RUNS.get(run_id)


def active_count() -> int:
    """当前在跑的问数数量（/api/stats 用）。"""
    with _RUNS_LOCK:
        return sum(1 for r in _RUNS.values() if r.status == "running")


def start_run(question: str, session_id: str, run_id: str = "") -> RunBuffer:
    """启动后台执行。run_id 由客户端生成：重连时用同一个 id 找回缓冲。"""
    with _RUNS_LOCK:
        _prune_locked()
        rid = (run_id or "").strip() or uuid.uuid4().hex
        existing = _RUNS.get(rid)
        if existing is not None:
            return existing  # 幂等：同 id 重复提交不重复执行
        run = RunBuffer(rid, session_id, question)
        _RUNS[rid] = run

    pace = 0.05 if text2sql.USE_LLM else 0.45
    threading.Thread(target=_worker, args=(run, pace),
                     daemon=True, name=f"chatbi-run-{run.run_id[:8]}").start()
    return run


def _assistant_answer(collected: List[Dict[str, Any]]) -> str:
    result_ev = next((e for e in collected if e.get("event") == "result"), None)
    return (result_ev or {}).get("text") or next(
        (e.get("text", "") for e in collected if e.get("event") == "error"),
        "（尚未完成）")


def _worker(run: RunBuffer, pace: float) -> None:
    collected: List[Dict[str, Any]] = []
    failed = False
    try:
        for ev in text2sql.ask_stream(run.question):
            run.append(ev)
            collected.append(ev)
            if pace:
                time.sleep(pace)
    except Exception as e:  # noqa: BLE001
        failed = True
        run.append({"event": "error", "step": 4, "title": "服务端内部错误",
                    "text": type(e).__name__ + ": " + str(e)})

    # 与 P1 语义一致：用户提问已由接口层即时落库，这里补助手消息与完整轨迹。
    # 后台线程执行，客户端中途断开也不丢。
    sid = run.session_id
    if sid:
        try:
            sessions.append_message(sid, "assistant",
                                    _assistant_answer(collected), collected)
        except Exception:  # noqa: BLE001
            pass  # 落库失败不影响缓冲里的事件照常补发

    # 🔴 必须在落库之后再放行状态：客户端收到 [DONE] 后立刻拉会话详情，
    # 若先置 done 再落库，会偶发拉不到 assistant 消息（全量测试曾因此抓到竞态）。
    run.status = "error" if failed else "done"
