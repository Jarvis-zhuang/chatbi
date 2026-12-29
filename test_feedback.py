# -*- coding: utf-8 -*-
"""
test_feedback.py —— bad case 回流单测（无 LLM / 无网络 / 不碰真实数据）

隔离手法：setUpModule 里直接 patch feedback/sessions 的模块级路径常量到临时库，
tearDownModule 恢复。不能靠 import 前的环境变量——unittest discover 时
test_api 可能先 import main，main 顶层就 import 了 feedback，常量那时已固定到
真实库；2026-12-11 实测踩过这个坑（测试数据写进了 data/sessions.db）。

跑法：
  .venv/Scripts/python.exe -m unittest test_feedback -v
"""
import json
import os
import shutil
import tempfile
import unittest

import feedback
import sessions

_TMP = tempfile.mkdtemp(prefix="chatbi_fb_test_")
_ORIG = {}


def setUpModule():
    """在任何测试类加载前把所有写路径切到临时库，与 import 顺序无关。"""
    for mod in (feedback, sessions):
        _ORIG[mod.__name__] = {
            k: getattr(mod, k) for k in ("SQLITE_PATH", "CANDIDATES_PATH") if hasattr(mod, k)
        }
    tmp_db = os.path.join(_TMP, "sessions.db")
    feedback.SQLITE_PATH = tmp_db
    feedback.CANDIDATES_PATH = os.path.join(_TMP, "candidates.jsonl")
    sessions.SQLITE_PATH = tmp_db  # 与 feedback 同一个库：消息和反馈要能对上
    sessions.init_db()
    feedback.init_db()


def tearDownModule():
    for mod_name, attrs in _ORIG.items():
        mod = feedback if mod_name == feedback.__name__ else sessions
        for k, v in attrs.items():
            setattr(mod, k, v)
    shutil.rmtree(_TMP, ignore_errors=True)


def _seed_message(content="各省份装机容量排名", events=None):
    """造一条 assistant 消息 + 对应 user 问题，走 sessions 的真实写入路径。"""
    sid = sessions.create_session("回流单测")["id"]
    sessions.append_message(sid, "user", content)
    evs = events if events is not None else [
        {"event": "step", "step": 1, "title": "选表", "text": "dim_plant、fact_daily_generation"},
        {"event": "sql", "step": 3, "text": "SELECT p.province, SUM(p.capacity_mw) FROM dim_plant p GROUP BY 1"},
        {"event": "result", "step": 4, "text": "执行完成", "rows": [["青海", 100.0]]},
    ]
    msg = sessions.append_message(sid, "assistant", "回答文本", evs)
    return msg["id"], sid


class ParseEventsTest(unittest.TestCase):
    def test_tables_metrics_sql(self):
        ev = [
            {"event": "step", "title": "选表", "text": "dim_plant、fact_daily_generation"},
            {"event": "step", "title": "口径检索", "text": "装机容量、等效利用小时"},
            {"event": "sql", "text": "SELECT 1"},
            {"event": "sql", "text": "SELECT 2"},  # 自修正：取最后一条
            {"event": "result", "text": "ok"},
        ]
        t = feedback._parse_events(ev)
        self.assertEqual(t["tables"], ["dim_plant", "fact_daily_generation"])
        self.assertEqual(t["metrics"], ["装机容量", "等效利用小时"])
        self.assertEqual(t["sql"], "SELECT 2")
        self.assertTrue(t["has_result"])
        self.assertFalse(t["refused"])

    def test_miss_metric_marker(self):
        t = feedback._parse_events([{"event": "step", "title": "口径检索", "text": "未命中，按表结构推断"}])
        self.assertEqual(t["metrics"], [])

    def test_string_events(self):
        t = feedback._parse_events(json.dumps([{"event": "refuse", "text": "不支持"}]))
        self.assertTrue(t["refused"])


class ClassifyTest(unittest.TestCase):
    def test_guard_refuse_first(self):
        t = feedback._parse_events([{"event": "refuse", "text": "不支持"}])
        reason, ev = feedback.classify(t, expected_sql="SELECT 1")
        self.assertEqual(reason, "guard_refuse")
        self.assertIn("refused", ev)

    def test_execution_error(self):
        t = feedback._parse_events([{"event": "error", "text": "syntax error"}])
        self.assertEqual(feedback.classify(t)[0], "execution_error")

    def test_metric_recall(self):
        t = feedback._parse_events([
            {"event": "step", "title": "口径检索", "text": "弃光率"},
            {"event": "sql", "text": "SELECT 1"},
        ])
        self.assertEqual(feedback.classify(t, expected_metric="等效利用小时")[0], "metric_recall")
        # 口径命中 + 给了正确 SQL → 才是生成逻辑错；没给 SQL 时不能瞎归因，落 other
        self.assertEqual(feedback.classify(t, expected_metric="弃光率")[0], "other")
        self.assertEqual(feedback.classify(t, expected_metric="弃光率",
                                           expected_sql="SELECT 1")[0], "sql_logic")

    def test_generation_failure(self):
        t = feedback._parse_events([{"event": "step", "title": "选表", "text": "dim_plant"}])
        self.assertEqual(feedback.classify(t)[0], "generation_failure")

    def test_selfcheck_suspect(self):
        t = feedback._parse_events([
            {"event": "sql", "text": "SELECT 1"},
            {"event": "selfcheck", "text": "结果可疑"},
        ])
        self.assertEqual(feedback.classify(t)[0], "selfcheck_suspect")


class FeedbackFlowTest(unittest.TestCase):
    def test_record_auto_fills_question_and_suggests_reason(self):
        mid, _ = _seed_message("各省份装机容量排名")
        r = feedback.record_feedback(mid, "bad", expected_metric="等效利用小时")
        self.assertEqual(r["question"], "各省份装机容量排名")
        self.assertEqual(feedback.classify(feedback.trace_for_message(mid),
                                           expected_metric="等效利用小时")[0],
                         "metric_recall")
        items = feedback.list_feedback("open")
        self.assertTrue(any(i["id"] == r["id"] for i in items))
        self.assertEqual(feedback.stats()["total"], len(items))

    def test_record_replaces_previous_open(self):
        mid, _ = _seed_message("上月总发电量")
        r1 = feedback.record_feedback(mid, "bad")
        r2 = feedback.record_feedback(mid, "good")
        ids = {i["id"] for i in feedback.list_feedback()}
        self.assertNotIn(r1["id"], {i["id"] for i in feedback.list_feedback("open")})
        self.assertIn(r2["id"], ids)

    def test_reject_bad_verdict(self):
        with self.assertRaises(ValueError):
            feedback.record_feedback("whatever", "maybe")


class PromoteTest(unittest.TestCase):
    def _bad_fb(self, sql):
        mid, _ = _seed_message("各省份装机容量排名")
        return feedback.record_feedback(mid, "bad", expected_sql=sql)["id"]

    def test_promote_rejects_dangerous_sql(self):
        fid = self._bad_fb("DROP TABLE dim_plant")
        with self.assertRaises(ValueError) as cm:
            feedback.promote(fid)
        self.assertIn("safety validation", str(cm.exception))

    def test_promote_rejects_empty_rows(self):
        fid = self._bad_fb("SELECT * FROM dim_plant WHERE plant_id = -99999")
        with self.assertRaises(ValueError) as cm:
            feedback.promote(fid)
        self.assertIn("empty rows", str(cm.exception))

    def test_promote_and_export(self):
        fid = self._bad_fb("SELECT plant_name FROM dim_plant LIMIT 1")
        r = feedback.promote(fid)
        self.assertTrue(r["ok"])
        self.assertIn("candidate_id", r)
        with self.assertRaises(ValueError):
            feedback.promote(fid)  # 幂等：重复晋升拒绝
        out = feedback.export_eval_set(os.path.join(_TMP, "badcase_eval_test.json"))
        self.assertGreaterEqual(out["cases"], 1)
        with open(out["path"], encoding="utf-8") as f:
            data = json.load(f)
        self.assertTrue(all({"id", "q", "type", "sql"} <= set(c) for c in data["cases"]))

    def test_dismiss(self):
        fid = self._bad_fb("SELECT 1")
        self.assertTrue(feedback.dismiss(fid)["ok"])
        with self.assertRaises(ValueError):
            feedback.promote(fid)


if __name__ == "__main__":
    unittest.main()
