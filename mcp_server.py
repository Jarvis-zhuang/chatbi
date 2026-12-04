# -*- coding: utf-8 -*-
"""
mcp_server.py —— D10（2026-11-30）MCP 最小实做 · ChatBI 工具层暴露为 MCP 服务

【定位】把 agent_graph.py 的三个工具（选表 / 口径检索 / 只读执行）按 MCP（Model
Context Protocol）标准暴露。两条使用路径共用同一份实现：
  1. 本地 AGENT_MCP=1：agent_graph 的 tools_node 经 mcp_client 走 stdio 协议调本 server；
  2. 外部 MCP 客户端：Claude Desktop 等 host 配置本 server 后，可直接调用 ChatBI 的
     问数原子能力——系统不只是「用 MCP」，也「是 MCP server」。

【物理隔离】与 agent_graph.py（D8 langgraph）同一先例：本文件不被 main.py /
text2sql.py 引用；requirements-deploy.txt 不装 mcp，云端零引用，线上不可能误启用。
默认问数链路一行未改。

【为什么返回值统一 json.dumps 成文本】
MCP tool result 是 TextContent 文本；若不约定形状，str/list/dict 三种返回在客户端
解析处分叉。统一「JSON 文本出 -> 客户端 json.loads」后，client 拿到的 python 类型与
进程内直连完全一致——AGENT_MCP 开关对上游（agent_graph 的 update 逻辑）透明。

【stdout 纪律】stdio 传输下 stdout 是 JSON-RPC 通道：本文件任何一行都不许 print。
日志走 logging（默认 stderr），FastMCP 自身日志也写 stderr，不污染协议通道。

【安全边界】run_readonly_sql 原样复用 text2sql.run_sql 的四层校验 + 行数封顶 +
chatbi_ro 只读账号——MCP 只是传输层替换，不构成绕过安全校验的后门（test_mcp.py
里有专门的拒绝用例：经 MCP 传 DROP TABLE 同样被拦）。

运行（手动验证，stdio 模式等待客户端握手）：
    .venv\\Scripts\\python.exe mcp_server.py
"""
from __future__ import annotations

import json
import logging

import text2sql as t2s
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("chatbi-tools")


def _wrap(obj) -> str:
    """统一出参形状：任何返回值 -> JSON 文本（client 侧 json.loads 还原）。"""
    return json.dumps(obj, ensure_ascii=False, default=str)


@mcp.tool()
def get_schema(question: str) -> str:
    """查表结构：只返回与问题相关的表，注释写的是业务口径而不是字段名。"""
    return _wrap(t2s.render_schema(t2s.select_tables(question)))


@mcp.tool()
def retrieve_metrics(question: str) -> str:
    """查业务口径定义：返回指标名 / 定义 / 公式列表，生成 SQL 前注入。"""
    return _wrap(t2s.retrieve_metrics(question))


@mcp.tool()
def run_readonly_sql(sql: str) -> str:
    """执行只读 SQL：复用四层校验、行数封顶与只读账号，返回列与行。
    返回 dict 含 ok / columns / rows / elapsed_ms；被校验拒绝时 ok=False 并带 error。"""
    return _wrap(t2s.run_sql(sql))


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)  # stderr only
    mcp.run()  # stdio transport（默认）
