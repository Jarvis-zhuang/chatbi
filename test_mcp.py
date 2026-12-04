# -*- coding: utf-8 -*-
"""
test_mcp.py —— D10（2026-11-30）MCP 冒烟测试（MOCK 模式 · 零 API 成本）

三层断言：
  1. server 直连：list_tools + 三工具逐个调用（不经 Agent，验协议与类型契约）
  2. 安全不旁路：经 MCP 传 DROP TABLE，四层校验照样拒绝
  3. Agent 集成对照：AGENT_MCP=1 与 =0 各跑同一条问数（子进程，强制 MOCK），
     trace 带传输标记、columns/rows 完全一致——MCP 只是传输，结果必须等价。

运行：.venv\\Scripts\\python.exe test_mcp.py
"""
import json
import os
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

RESULTS = []


def check(label, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {label}" + (f" | {detail}" if detail else ""))
    RESULTS.append(bool(cond))


def _agent_subproc(question: str, mcp_on: bool) -> dict:
    env = os.environ.copy()
    env["AGENT_MCP"] = "1" if mcp_on else "0"
    env.pop("OPENAI_API_KEY", None)  # 强制 MOCK：本测试只验传输层，不烧 key
    proc = subprocess.run(
        [sys.executable, os.path.join(BASE, "agent_graph.py"), question],
        capture_output=True, cwd=BASE, env=env, timeout=300,
        encoding="utf-8", errors="replace",
    )
    out = proc.stdout or ""
    i = out.find("{")
    if i < 0:
        raise RuntimeError(f"agent stdout no JSON\nstdout={out[:400]}\nstderr={proc.stderr[:400]}")
    return json.loads(out[i:])


def main():
    import text2sql as t2s
    from mcp_client import call_tool

    table = next(iter(t2s.TABLE_SCHEMA))

    # ---- 1) server 直连冒烟（stdio 子进程，完整 MCP 握手）
    schema = call_tool("get_schema", {"question": "各省份装机容量"})
    check("get_schema 经 MCP 返回 str", isinstance(schema, str) and len(schema) > 0,
          f"len={len(schema) if isinstance(schema, str) else type(schema).__name__}")

    metrics = call_tool("retrieve_metrics", {"question": "综合效率"})
    check("retrieve_metrics 经 MCP 返回 list", isinstance(metrics, list),
          f"n={len(metrics) if isinstance(metrics, list) else '-'}")

    res = call_tool("run_readonly_sql", {"sql": f"SELECT COUNT(*) AS n FROM {table}"})
    check("run_readonly_sql 经 MCP 返回 dict 且 ok",
          isinstance(res, dict) and res.get("ok") is True,
          f"n_rows={len(res.get('rows') or []) if isinstance(res, dict) else '-'}")

    # ---- 2) 安全不旁路：MCP 传输照样被四层校验拒绝
    bad = call_tool("run_readonly_sql", {"sql": f"DROP TABLE {table}"})
    check("经 MCP 的 DROP TABLE 被校验拒绝",
          isinstance(bad, dict) and bad.get("ok") is False and bool(bad.get("error")),
          f"error={str(bad.get('error'))[:60] if isinstance(bad, dict) else '-'}")

    # ---- 3) Agent 两模式对照（MOCK，同一确定性 SQL）
    q = "各省份装机容量排名"
    via_mcp = _agent_subproc(q, True)
    direct = _agent_subproc(q, False)

    check("AGENT_MCP=1 trace 带 MCP(stdio) 标记",
          any("MCP(stdio)" in t for t in via_mcp.get("trace", [])))
    check("AGENT_MCP=0 trace 无 MCP 标记",
          not any("MCP(stdio)" in t for t in direct.get("trace", [])))
    check("两模式 columns/rows 完全一致",
          (via_mcp.get("columns"), via_mcp.get("rows"))
          == (direct.get("columns"), direct.get("rows")))
    check("两模式均 ok", bool(via_mcp.get("ok")) and bool(direct.get("ok")),
          f"mcp_ok={via_mcp.get('ok')} direct_ok={direct.get('ok')}")

    n_pass = sum(RESULTS)
    print(f"\n{'ALL PASS' if n_pass == len(RESULTS) else 'SOME FAILED'} ({n_pass}/{len(RESULTS)})")
    sys.exit(0 if n_pass == len(RESULTS) else 1)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
