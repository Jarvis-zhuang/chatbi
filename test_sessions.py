# -*- coding: utf-8 -*-
"""会话持久化单测：不碰业务库、不花 LLM key；python test_sessions.py 直接跑。"""
import os
import tempfile
import unittest

import sessions


class TestSessions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = sessions.SQLITE_PATH
        sessions.SQLITE_PATH = os.path.join(self.tmp.name, "sessions.db")
        sessions.init_db()

    def tearDown(self):
        sessions.SQLITE_PATH = self.old_path
        self.tmp.cleanup()

    def test_create_list_get_delete(self):
        s = sessions.create_session("新对话")
        self.assertEqual(s["title"], "新对话")
        self.assertTrue(s["id"])

        sessions.append_message(s["id"], "user", "上个月总发电量")
        sessions.append_message(s["id"], "assistant", "返回 12 行",
                                [{"event": "result", "text": "返回 12 行"}])

        detail = sessions.get_session(s["id"])
        self.assertEqual(len(detail["messages"]), 2)
        self.assertEqual(detail["messages"][0]["role"], "user")
        self.assertEqual(detail["messages"][1]["events"][0]["event"], "result")
        # 首问自动成为会话标题（列表里不用看「新对话」）
        self.assertEqual(detail["title"], "上个月总发电量")

        names = [x["id"] for x in sessions.list_sessions()]
        self.assertIn(s["id"], names)

        self.assertTrue(sessions.delete_session(s["id"]))
        self.assertIsNone(sessions.get_session(s["id"]))
        self.assertFalse(sessions.delete_session(s["id"]))

    def test_events_json_bad_payload_does_not_break(self):
        s = sessions.create_session()
        sessions.append_message(s["id"], "assistant", "ok", [object()])  # 不可序列化
        detail = sessions.get_session(s["id"])
        self.assertEqual(detail["messages"][0]["events"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
