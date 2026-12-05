# -*- coding: utf-8 -*-
"""S3-6 Commit B：/api/index-analysis 契约、失败分支、旁路接口回归。"""
import re
import unittest
from unittest import mock

from flask import Flask

import routes
from services.data.base import ProviderResult


def _rows(n=40, start=3000.0):
    out = []
    for i in range(n):
        c = start + i
        out.append({"date": "2026-09-%02d" % (i + 1) if i < 30 else "2026-10-%02d" % (i - 29),
                    "open": c - 1, "high": c + 2, "low": c - 2, "close": c,
                    "volume": 1000 + i, "is_mock": False})
    return out


class IndexAnalysisApiTest(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.register_blueprint(routes.bp)
        self.client = self.app.test_client()
        self.rows = _rows()

    def test_success_keeps_old_fields_and_adds_data_asof(self):
        res = ProviderResult(data=self.rows, source="tencent", status="success",
                             asof="2026-11-13", fetched_at=1763000000.0)
        with mock.patch.object(routes, "get_index_history_result", return_value=res) as m:
            body = self.client.get("/api/index-analysis?code=000001&name=%E4%B8%8A%E8%AF%81").get_json()
        self.assertEqual(m.call_count, 1)
        m.assert_called_once_with("000001", 40)
        self.assertEqual(body["code"], 200)
        d = body["data"]
        for key in ("index_name", "dates", "closes", "ema20", "deviation",
                    "fibonacci", "is_mock", "asof", "source"):
            self.assertIn(key, d)
        self.assertIs(d["is_mock"], False)
        self.assertEqual(d["data_asof"], "2026-11-13")
        self.assertRegex(d["asof"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertEqual(d["dates"], [r["date"] for r in self.rows])
        self.assertEqual(d["closes"], [r["close"] for r in self.rows])
        self.assertEqual(len(d["ema20"]), len(self.rows))
        self.assertEqual(len(d["deviation"]), len(self.rows))

    def test_empty_is_500_empty_status_and_insufficient_message(self):
        res = ProviderResult(data=[], source="tencent", status="empty",
                             notes=["insufficient_bars:1"], asof="")
        with mock.patch.object(routes, "get_index_history_result", return_value=res):
            resp = self.client.get("/api/index-analysis?code=899050&name=%E5%8C%97%E8%AF%8150")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(body["code"], 500)
        self.assertEqual(body["fetch_status"], "empty")
        self.assertIn("1 根", body["msg"])
        self.assertIn("至少 5 根", body["msg"])
        self.assertNotIn("data", body)

    def test_empty_without_note_has_generic_message(self):
        res = ProviderResult(data=[], source="tencent", status="empty", notes=["no_rows"])
        with mock.patch.object(routes, "get_index_history_result", return_value=res):
            body = self.client.get("/api/index-analysis?code=000001").get_json()
        self.assertEqual(body["fetch_status"], "empty")
        self.assertIn("上游返回空", body["msg"])

    def test_failed_timeout_is_500_failed_and_no_leak(self):
        res = ProviderResult(data=None, source="tencent", status="failed",
                             error={"type": "ProviderTimeout", "message": "https://x/y timeout"})
        with mock.patch.object(routes, "get_index_history_result", return_value=res):
            body = self.client.get("/api/index-analysis?code=000001").get_json()
        self.assertEqual(body["code"], 500)
        self.assertEqual(body["fetch_status"], "failed")
        self.assertIn("超时", body["msg"])
        self.assertNotIn("https://", body["msg"])

    def test_failed_http_status(self):
        res = ProviderResult(data=None, source="tencent", status="failed",
                             error={"type": "ProviderStepError", "field": "http", "http_status": 500})
        with mock.patch.object(routes, "get_index_history_result", return_value=res):
            body = self.client.get("/api/index-analysis?code=000001").get_json()
        self.assertIn("HTTP 500", body["msg"])

    def test_unsupported_code_no_upstream(self):
        res = ProviderResult(data=None, source="tencent", status="failed",
                             error={"type": "ProviderStepError", "field": "code"})
        with mock.patch.object(routes, "get_index_history_result", return_value=res):
            body = self.client.get("/api/index-analysis?code=123456").get_json()
        self.assertIn("不支持的指数代码", body["msg"])
        self.assertIn("123456", body["msg"])

    def test_bypass_apis_still_use_get_kline_not_index_provider(self):
        fake = [{"date": "2026-11-%02d" % (i + 1), "open": 10 + i, "high": 11 + i,
                 "low": 9 + i, "close": 10.5 + i, "volume": 100} for i in range(25)]
        with mock.patch.object(routes, "get_kline", return_value=fake) as k, \
             mock.patch.object(routes, "get_stock_quote", return_value={"price": 30.0}), \
             mock.patch.object(routes, "get_index_history_result") as idx:
            a = self.client.get("/api/fibonacci?code=600519")
            b = self.client.get("/api/swing-analysis?code=600519")
        self.assertEqual(a.get_json()["code"], 200)
        self.assertEqual(b.get_json()["code"], 200)
        self.assertGreaterEqual(k.call_count, 2)
        self.assertEqual(idx.call_count, 0)


if __name__ == "__main__":
    unittest.main()
