# -*- coding: utf-8 -*-
"""
main.py —— FastAPI 服务，SSE 流式推送	全链路事件，并托管简易前端

启动：uvicorn main:app --reload --port 8000
"""
import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import text2sql
import sessions
import runs
import feedback
from llm_gateway import default_gateway

sessions.init_db()  # 会话表建在独立库，不影响业务库与评测链路
feedback.init_db()  # 回流表与会话同库；IF NOT EXISTS 幂等，重启无副作用

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

app = FastAPI(title="ChatBI 智能问数 · 光伏电站场景")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# ---------- P2 结构化日志 / 可观测 ----------
# 每条 API 请求一行 JSON：request_id / 方法 / 路径 / 状态 / 耗时 / IP。
# request_id 同时回到响应头和 request.state，出了错能把「哪次请求」串起来。
@app.middleware("http")
async def request_logging(request: Request, call_next):
    if not request.url.path.startswith("/api/") and request.url.path != "/healthz":
        return await call_next(request)  # 静态资源不记，免得刷屏
    rid = uuid.uuid4().hex[:12]
    request.state.request_id = rid
    t0 = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({
            "request_id": rid, "method": request.method, "path": request.url.path,
            "status": 500, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "ip": client_ip(request), "error": type(exc).__name__,
        }, ensure_ascii=False), flush=True)
        raise
    response.headers["X-Request-Id"] = rid
    print(json.dumps({
        "request_id": rid, "method": request.method, "path": request.url.path,
        "status": response.status_code,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "ip": client_ip(request),
    }, ensure_ascii=False), flush=True)
    return response

# 公网演示护栏：设置 CHATBI_ACCESS_CODE 后，问数接口必须带 X-Access-Code。
# 防的不是黑客，是拿到链接的陌生人刷接口烧 LLM key（真金白银）。
# 未设置时护栏不启用 → 本地开发零影响；meta 接口永远放行（前端要先知道要不要输码）。
ACCESS_CODE = os.environ.get("CHATBI_ACCESS_CODE", "").strip()


def _read_env_file(key: str) -> str:
    """Read a single key from .env when not present in process env (startup-mode agnostic)."""
    if key in os.environ:
        return os.environ[key].strip()
    try:
        with open(os.path.join(BASE_DIR, ".env"), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith(key + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


# 本人设备精确标识：只有带匹配 X-Owner-Token 的请求才标记为 owner=self。
# 不用 IP 段 + 浏览器版本猜，避免误伤恰好同运营商/同浏览器版本的真实访客。
OWNER_TOKEN = _read_env_file("CHATBI_OWNER_TOKEN")


def check_access(x_access_code: str = Header(default="")):
    if not ACCESS_CODE:
        return
    if x_access_code != ACCESS_CODE:
        raise HTTPException(status_code=401, detail="访问码不对")


# ---------- 访客记录（2026-11-12） ----------
# 目的：区分「我自己的访问」和「真实访客」——谁打开了页面、谁提了什么问题。
# 存 data/visitors.jsonl（一行一条 JSON），与业务库/评测完全隔离。
# eval.py 是纯函数级评测不走 HTTP，不会混入；/api/ask_sync 给自动化脚本用，也不打点。
VISITOR_LOG = os.path.join(BASE_DIR, "data", "visitors.jsonl")


def client_ip(request: Request) -> str:
    """有反代/内网穿透时取 X-Forwarded-For 的第一跳，否则取直连地址"""
    xff = request.headers.get("x-forwarded-for", "")
    ip = xff.split(",")[0].strip() if xff else ""
    if not ip and request.client:
        ip = request.client.host or ""
    return ip or "unknown"


def log_visitor(request: Request, event: str, question: str = "") -> None:
    """event: open=打开页面 / ask=提问。记录失败绝不影响主链路。"""
    try:
        # Render 服务器跑在 UTC：访客时间必须显式落到北京时间（中国无夏令时，固定 +8）
        cn_now = datetime.now(timezone(timedelta(hours=8)))
        ua = (request.headers.get("user-agent", "") or "")[:120]
        if "uptime" in ua.lower():
            return  # UptimeRobot 保活 ping 不打点：~288 条/天噪音会把 /api/visitors 的 200 条窗口滚爆
        rec = {
            "ts": cn_now.strftime("%Y-%m-%d %H:%M:%S"),
            "ip": client_ip(request),
            "ua": ua,
            "event": event,
            "q": (question or "")[:120],
        }
        if OWNER_TOKEN and request.headers.get("x-owner-token", "") == OWNER_TOKEN:
            rec["owner"] = "self"
        os.makedirs(os.path.dirname(VISITOR_LOG), exist_ok=True)
        with open(VISITOR_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


class AskRequest(BaseModel):
    question: str
    session_id: str = ""
    run_id: str = ""      # P3：客户端生成；重连时用同一个 id 找回缓冲
    after_seq: int = 0    # P3：重连补发起点（已收到的最大 seq）
    resume: bool = False  # P3：True=重连续传（run 必须已存在）；False=新提问（run_id 作注册用）


class SessionCreate(BaseModel):
    title: str = "新对话"


class FeedbackCreate(BaseModel):
    message_id: str          # 被标注的 assistant 消息 id
    verdict: str             # good | bad
    reason: str = ""         # 人工归因（可覆盖规则建议）
    note: str = ""
    expected_sql: str = ""   # 用户/运营给出的正确 SQL（晋升 golden 用）
    expected_metric: str = ""  # 本该命中的口径名（区分"没召回" vs "召回了但用错"）


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/meta")
def meta(request: Request):
    """给前端展示当前运行模式，方便一眼看出是 MOCK 还是真模型"""
    log_visitor(request, "open")
    # 显示值直接问网关要真实队首槽位，不再靠环境变量猜（2026-12-04 修正）。
    # 之前 pin 了网关但 text2sql 默认裸调 DeepSeek，meta 却显示智谱——就是猜出来的假象。
    try:
        slots = default_gateway().slots
        model = slots[0].model if slots else "unknown"
    except Exception:  # noqa: BLE001
        model = os.getenv("OPENAI_MODEL", "deepseek-chat")
    return {
        "mode": "LLM" if text2sql.USE_LLM else "MOCK",
        "model": model,
        "max_retry": text2sql.MAX_RETRY,
        "row_limit": text2sql.ROW_LIMIT,
        "auth_required": bool(ACCESS_CODE),
    }


VISITOR_HISTORY_LOG = os.path.join(BASE_DIR, "data", "visitors_local.jsonl")
IP_GEO_FILE = os.path.join(BASE_DIR, "data", "ip_geo.json")
OWNER_IPS_FILE = os.path.join(BASE_DIR, "data", "owner_ips.json")


@app.get("/api/visitors")
def visitors(source: str = "local", _ok: None = Depends(check_access)):
    """访客统计：按 IP 聚合（次数/首末/UA/最近提问）+ 逐条访问明细。护栏与 /api/ask 一致。

    source:
      local   = 默认，仅本机 data/visitors.jsonl（保持原有行为）
      history = 仅线上同步快照 data/visitors_local.jsonl
      all     = 两份合并，按五元组去重
    """
    files = []
    if source in ("local", "all"):
        files.append(VISITOR_LOG)
    if source in ("history", "all"):
        files.append(VISITOR_HISTORY_LOG)
    agg: dict = {}
    recents: list = []
    seen: set = set()
    for path in files:
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    key = (rec.get("ts", ""), rec.get("ip", ""), rec.get("ua", ""),
                           rec.get("event", ""), rec.get("q", ""))
                    if key in seen:
                        continue
                    seen.add(key)
                    recents.append(rec)
                    ip = rec.get("ip") or "unknown"
                    v = agg.setdefault(ip, {"ip": ip, "hits": 0, "first": rec.get("ts", ""),
                                            "last": rec.get("ts", ""), "uas": [], "questions": []})
                    v["hits"] += 1
                    v["last"] = rec.get("ts", "") or v["last"]
                    ua = rec.get("ua") or ""
                    if ua and ua not in v["uas"]:
                        v["uas"].append(ua)
                    if rec.get("event") == "ask" and rec.get("q"):
                        v["questions"].append(rec["q"])
        except FileNotFoundError:
            pass
    lst = sorted(agg.values(), key=lambda v: v["last"], reverse=True)
    for v in lst:
        v["uas"] = v["uas"][:3]
        v["questions"] = v["questions"][-10:]
    recents.reverse()  # 最新在前
    # 最后同步时间：取所选数据源里最新的文件修改时间（UTC+8），供私有报表判断同步是否滞后
    sync_times = []
    for path in files:
        try:
            sync_times.append(os.path.getmtime(path))
        except OSError:
            pass
    tz8 = timezone(timedelta(hours=8))
    last_sync = (datetime.fromtimestamp(max(sync_times), tz8).isoformat(timespec="seconds")
                 if sync_times else None)
    try:
        with open(IP_GEO_FILE, encoding="utf-8") as f:
            geo = json.load(f)
        if not isinstance(geo, dict):
            geo = {}
    except (OSError, ValueError):
        geo = {}
    try:
        with open(OWNER_IPS_FILE, encoding="utf-8") as f:
            owner_cfg = json.load(f)
        owner_ips = owner_cfg.get("ips", []) if isinstance(owner_cfg, dict) else []
    except (OSError, ValueError):
        owner_ips = []
    return {
        "total_hits": sum(v["hits"] for v in lst),
        "unique_ips": len(lst),
        "visitors": lst,
        "recent": recents[:200],
        "last_sync": last_sync,
        "geo": geo,
        "owner_ips": owner_ips,
    }


@app.get("/healthz")
def healthz():
    """保活探针：不带访问码，UptimeRobot 之类的监控直接用。"""
    return {"status": "ok"}


@app.get("/api/stats")
def stats(_ok: None = Depends(check_access)):
    """运行态观测：网关槽位统计 + 当前在跑的问数数量。"""
    try:
        gateway_stats = default_gateway().stats()
    except Exception:  # noqa: BLE001
        gateway_stats = {"error": "没有可用模型槽位"}
    return {"gateway": gateway_stats, "running_runs": runs.active_count()}


# ---------- 会话持久化（P1 · 2026-12-04） ----------
# 与业务库解耦：sessions.py 自己管 SQLite/PG；所有接口同样过访问码护栏。
@app.get("/api/sessions")
def list_sessions(limit: int = 50, _ok: None = Depends(check_access)):
    return {"sessions": sessions.list_sessions(limit)}


@app.post("/api/sessions")
def create_session(payload: SessionCreate, _ok: None = Depends(check_access)):
    return sessions.create_session(payload.title)


@app.get("/api/sessions/{session_id}")
def get_session(session_id: str, _ok: None = Depends(check_access)):
    detail = sessions.get_session(session_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return detail


@app.delete("/api/sessions/{session_id}")
def delete_session(session_id: str, _ok: None = Depends(check_access)):
    if not sessions.delete_session(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"ok": True}


@app.post("/api/ask")
def ask_stream(req: AskRequest, request: Request, _ok: None = Depends(check_access)):
    """
    考点 8：为什么用 SSE？全链路 5-15 秒，分步推送让用户看到「AI 在思考」。
    事件分类（对齐 AG-UI 的思路）：生命周期(step) / 文本增量(text) / 结果快照(result) / 异常(error)。
    P3：执行与连接解耦——问数在后台线程跑（runs.py），SSE 只负责按 seq 补发缓冲。
    客户端断线后带 run_id + after_seq 重连，从断点续上，不重跑查询。
    """
    if req.resume:
        run = runs.get_run(req.run_id.strip())
        if run is None:
            raise HTTPException(status_code=404, detail="运行不存在或已过期，请重新提问")
    else:
        log_visitor(request, "ask", req.question)
        sid = (req.session_id or "").strip()
        # 用户提问立刻落库：即使后台执行失败，这一问也不会丢。
        if sid:
            try:
                sessions.append_message(sid, "user", req.question)
            except Exception:  # noqa: BLE001
                import traceback
                traceback.print_exc()
        run = runs.start_run(req.question, sid, req.run_id)

    def gen():
        after = max(int(req.after_seq or 0), 0)
        while True:
            pending, status = run.snapshot_after(after)
            for ev in pending:
                after = ev["seq"]
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            if status != "running" and not pending:
                break
            time.sleep(0.05)
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/ask_sync")
def ask_sync(req: AskRequest, _ok: None = Depends(check_access)):
    """非流式接口，给 eval.py 和自动化评测用"""
    return text2sql.ask(req.question)


# ---------- bad case 回流（2026-12-11） ----------
# 设计边界：只采集与归因，不碰检索策略、不实时改阈值。
# 轨迹从已落库的 assistant 消息事件里读，点踩不影响正在跑的问数。
@app.post("/api/feedback")
def create_feedback(req: FeedbackCreate, _ok: None = Depends(check_access)):
    try:
        return feedback.record_feedback(
            req.message_id, req.verdict, reason=req.reason, note=req.note,
            expected_sql=req.expected_sql, expected_metric=req.expected_metric)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/feedback")
def list_feedback(status: str = "", limit: int = 50,
                  _ok: None = Depends(check_access)):
    return {"items": feedback.list_feedback(status, limit), "stats": feedback.stats()}


@app.get("/api/feedback/trace/{message_id}")
def feedback_trace(message_id: str, _ok: None = Depends(check_access)):
    trace = feedback.trace_for_message(message_id)
    if trace is None:
        raise HTTPException(status_code=404, detail="消息不存在")
    return trace


@app.post("/api/feedback/{feedback_id}/promote")
def promote_feedback(feedback_id: str, _ok: None = Depends(check_access)):
    """人工确认后晋升为候选 golden。三道闸不合格返回 400，不静默吞掉。"""
    try:
        return feedback.promote(feedback_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/feedback/{feedback_id}/dismiss")
def dismiss_feedback(feedback_id: str, _ok: None = Depends(check_access)):
    try:
        return feedback.dismiss(feedback_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/feedback/export")
def export_feedback(_ok: None = Depends(check_access)):
    """导出候选集到 data/（不污染仓库根），供 eval.py --set data/badcase_eval.json 回归。"""
    return feedback.export_eval_set(os.path.join("data", "badcase_eval.json"))
