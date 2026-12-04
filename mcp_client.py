# -*- coding: utf-8 -*-
"""
mcp_client.py —— D10（2026-11-30）MCP 客户端 · 同步封装（短命会话 v1）

【调用方式】stdio 传输：每次 call_tool 起一个 mcp_server.py 子进程，走完整 MCP
握手（initialize -> tools/call -> 关闭）。每次调用多花约 1-2 秒子进程启动，
换来零长命进程状态管理（无会话泄漏、无事件循环驻留、崩溃即回收）——
最小实做的明确取舍，升级为持久会话是预留项不是欠账。

【类型契约】与 mcp_server._wrap 对偶：server 端统一 JSON 文本出，
本端统一 json.loads 入——call_tool 返回的 python 类型与进程内直连完全一致，
AGENT_MCP 开关对 agent_graph 的 update 逻辑透明。

【Windows 备注】asyncio.run 每次新建事件循环，anyio 的 stdio_client 在
Windows 默认 Proactor 循环下工作正常；不驻留循环，不与 uvicorn 冲突
（本文件只被 agent_graph 的 AGENT_MCP=1 路径引用，不进云端部署）。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SERVER_PATH = os.path.join(BASE_DIR, "mcp_server.py")
DEFAULT_TIMEOUT_S = 60.0  # 覆盖子进程冷启动 + 工具执行；SQL 侧另有 5s statement_timeout


def call_tool(name: str, arguments: dict | None = None,
              timeout: float = DEFAULT_TIMEOUT_S):
    """同步调用 MCP 工具。失败抛 RuntimeError（上游 reflect 节点按工具失败处理）。"""
    try:
        return asyncio.run(_call_once(name, arguments or {}, timeout))
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"MCP tool call failed [{name}]: {exc}") from exc


async def _call_once(name: str, arguments: dict, timeout: float):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=sys.executable, args=[SERVER_PATH],
                                   cwd=BASE_DIR)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await asyncio.wait_for(session.initialize(), timeout)
            result = await asyncio.wait_for(session.call_tool(name, arguments), timeout)

    if getattr(result, "isError", False):
        raise RuntimeError(_first_text(result) or f"MCP tool error [{name}]")
    text = _first_text(result)
    if text is None:
        raise RuntimeError(f"MCP tool returned no text content [{name}]")
    return json.loads(text)


def _first_text(result):
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if text is not None:
            return text
    return None
