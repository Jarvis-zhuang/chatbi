# -*- coding: utf-8 -*-
"""FastAPI 接口测试（P2）：不花 LLM key，MOCK 链路打真实 HTTP 层。
python test_api.py 直接跑。"""
import os
import tempfile
import time
import unittest

# 必须在 import main 之前：① 不让 text2sql 走真模型 ② 固定访问码 ③ 会话库隔离
for _k in ("OPENAI_API_KEY", "ZHIPU_API_KEY"):
    os.environ.pop(_k, None)
os.environ["CHATBI_ACCESS_CODE"] = "testcode"

import sessions

_TMP = tempfile.TemporaryDirectory()
sessions.SQLITE_PATH = os.path.join(_TMP.name, "api_sessions.db")

import runs
import main
from fastapi.testclient import TestClient

HEADERS = {"X-Access-Code": "testcode"}


class TestAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app)

    def test_healthz_public_and_request_id(self):
        r = self.client.get("/healthz")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")
        self.assertTrue(r.headers.get("X-Request-Id"))  # 结构化日志的 request_id 回到响应头

    def test_access_code_guard(self):
        self.assertEqual(self.client.get("/api/sessions").status_code, 401)
        self.assertEqual(self.client.get("/api/sessions", headers=HEADERS).status_code, 200)

    def test_visitors_endpoint_shape(self):
        r = self.client.get("/api/visitors", headers=HEADERS)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        for key in ("total_hits", "unique_ips", "visitors", "recent"):
            self.assertIn(key, data)
        self.assertIsInstance(data["visitors"], list)
        self.assertIsInstance(data["recent"], list)

    def test_meta_and_stats(self):
        meta = self.client.get("/api/meta", headers=HEADERS).json()
        self.assertIn(meta["mode"], ("MOCK", "LLM"))
        stats = self.client.get("/api/stats", headers=HEADERS).json()
        self.assertIn("gateway", stats)
        self.assertIsInstance(stats["running_runs"], int)

    def test_ask_sync(self):
        r = self.client.post("/api/ask_sync", headers=HEADERS,
                             json={"question": "各省份装机容量排名"})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["rows"])

    def test_ask_stream_with_session_and_resume_buffer(self):
        s = self.client.post("/api/sessions", headers=HEADERS, json={"title": "新对话"}).json()
        run_id = "test-run-api-001"
        r = self.client.post("/api/ask", headers=HEADERS, json={
            "question": "各省份装机容量排名",
            "session_id": s["id"],
            "run_id": run_id,
            "after_seq": 0,
            "resume": False,
        })
        self.assertEqual(r.status_code, 200)
        self.assertIn("[DONE]", r.text)
        self.assertIn('"event": "result"', r.text)

        deadline = time.time() + 15
        run = runs.get_run(run_id)
        while time.time() < deadline and run.status == "running":
            time.sleep(0.1)
        self.assertEqual(run.status, "done")

        detail = self.client.get(f"/api/sessions/{s['id']}", headers=HEADERS).json()
        self.assertEqual([m["role"] for m in detail["messages"]], ["user", "assistant"])

        # 重连语义：带 after_seq 只补尾巴，且不重跑
        tail = self.client.post("/api/ask", headers=HEADERS, json={
            "question": "各省份装机容量排名", "session_id": s["id"],
            "run_id": run_id, "after_seq": 999, "resume": True,
        })
        self.assertEqual(tail.status_code, 200)
        self.assertNotIn('"event": "result"', tail.text)  # 999 之后没有事件了

        # 不存在的 run_id 必须 404，而不是悄悄重跑一次
        self.assertEqual(self.client.post("/api/ask", headers=HEADERS, json={
            "question": "x", "run_id": "does-not-exist", "resume": True,
        }).status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
