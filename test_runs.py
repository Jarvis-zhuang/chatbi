# -*- coding: utf-8 -*-
"""runs.py 单测：断线续传缓冲（MOCK 链路，不花 LLM key）。python test_runs.py 直接跑。"""
import os
import tempfile
import time
import unittest

# 必须在导入 text2sql/runs 之前摘掉 key，否则 USE_LLM=True 会真调 LLM
for _k in ("OPENAI_API_KEY", "ZHIPU_API_KEY"):
    os.environ.pop(_k, None)

import runs
import sessions


class TestRuns(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = sessions.SQLITE_PATH
        sessions.SQLITE_PATH = os.path.join(self.tmp.name, "sessions.db")
        sessions.init_db()

    def tearDown(self):
        sessions.SQLITE_PATH = self.old_path
        self.tmp.cleanup()

    def _wait_done(self, run, timeout_s=20.0):
        deadline = time.time() + timeout_s
        while time.time() < deadline and run.status == "running":
            time.sleep(0.1)
        return run.status

    def test_seq_monotonic_and_resume_window(self):
        s = sessions.create_session()
        run = runs.start_run("各省份装机容量排名", s["id"])
        self.assertEqual(self._wait_done(run), "done")

        # HTTP /api/ask 默认 after_seq=0，必须能拿到第一条事件
        events, status = run.snapshot_after(0)
        seqs = [e["seq"] for e in events]
        self.assertTrue(seqs)
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))  # seq 从 1 单调递增

        # 断线重连语义：after_seq=最后一条之前 → 只补发尾巴
        tail, _ = run.snapshot_after(seqs[-2])
        self.assertEqual([e["seq"] for e in tail], seqs[-1:])

        head, _ = run.snapshot_after(len(seqs))
        self.assertEqual(head, [])

    def test_worker_persists_assistant_after_user(self):
        # 与 /api/ask 的契约一致：user 由接口层即时落库，worker 只补助手消息
        s = sessions.create_session()
        sessions.append_message(s["id"], "user", "上个月总发电量")
        run = runs.start_run("上个月总发电量", s["id"])
        self.assertEqual(self._wait_done(run), "done")
        events, _ = run.snapshot_after(-1)

        detail = sessions.get_session(s["id"])
        self.assertEqual([m["role"] for m in detail["messages"]], ["user", "assistant"])
        self.assertEqual(detail["title"], "上个月总发电量")
        self.assertEqual(len(detail["messages"][1]["events"]), len(events))

    def test_run_id_is_idempotent(self):
        r1 = runs.start_run("各省份装机容量排名", "", run_id="fixed-run-id")
        r2 = runs.start_run("另一个问题", "", run_id="fixed-run-id")
        self.assertIs(r1, r2)  # 同 id 重复提交不重复执行
        self.assertEqual(r1.question, "各省份装机容量排名")
        self._wait_done(r1)

    def test_unknown_run_id(self):
        self.assertIsNone(runs.get_run("nope"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
