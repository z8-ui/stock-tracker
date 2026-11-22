# -*- coding: utf-8 -*-
"""S3-7B S1-hardening（P2-A / P2-B）：缓存键规范性与 HTTP days 异常安全。

覆盖 GPT 复审提出的两项 P2：

P2-A  注册表 parse/build 规则一致
  - d0 / d251 / d999 / d2500 越界或超长；
  - d005 / d05 前导零；
  - Unicode 数字（阿拉伯-印度、全角、天城文）；
  - 非法代码字符；
  - 合法键 build → parse → build 逐字节一致；
  - 非规范键既不是 scoped 也不是 legacy，params_for_key 不猜参数；
  - 旧未 scoped 键兼容不变。

P2-B  HTTP days 参数异常安全
  - 4400 位数字不得抛未处理异常，必须 400；
  - 所有非法 days 400，不调 Provider、不写缓存；
  - 非法代码 + 合法 days 报"代码"错误，不误报 days；
  - 非法 days + 合法代码报 days 错误；
  - 正常 5/20 透传不变。
"""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from flask import Flask

import data_service as d
import routes
from services.data import cache_keys as ck

CODE = "600519"


def flow_payload(days):
    return {
        "dates": ["2026-11-%02d" % (i + 1) for i in range(days)],
        "flows": {
            "super_large": [1.0] * days,
            "large": [0.5] * days,
            "middle": [0.1] * days,
            "small": [0.2] * days,
        },
        "unit": "亿元",
        "is_mock": False,
    }


class RegistryHardening(unittest.TestCase):
    """P2-A：parse 只接受 build 能规范构造的键。"""

    def test_rejects_out_of_range_days(self):
        for bad in ("d0", "d251", "d999", "d2500"):
            key = "stockflow_hist_%s_%s" % (CODE, bad)
            self.assertIsNone(ck.parse(key), bad)
            self.assertEqual(ck.family_of(key), "", bad)
            self.assertIsNone(ck.split_stockflow_key(key), bad)
            self.assertIsNone(ck.params_for_key(key), bad)
            self.assertFalse(ck.is_legacy_unscoped_stockflow(key), bad)

    def test_rejects_leading_zero_days(self):
        for bad in ("d005", "d05", "d00"):
            key = "stockflow_hist_%s_%s" % (CODE, bad)
            self.assertIsNone(ck.parse(key), bad)
            self.assertIsNone(ck.params_for_key(key), bad)

    def test_rejects_unicode_digits(self):
        # 阿拉伯-印度数字 ٠٠٥、全角 ５、天城文 ५ 都能通过 str.isdigit()
        for raw in ("\u0660\u0660\u0665", "\uff15", "\u096b"):
            key = "stockflow_hist_%s_d%s" % (CODE, raw)
            self.assertIsNone(ck.parse(key), key)
            self.assertIsNone(ck.params_for_key(key), key)

    def test_rejects_illegal_code_chars(self):
        for code in ("600 519", "600-519", "600/519", "600519;", "贵州茅台", ""):
            key = "stockflow_hist_%s_d5" % code
            self.assertIsNone(ck.parse(key), repr(key))
            self.assertIsNone(ck.split_stockflow_key(key), repr(key))

    def test_build_parse_build_roundtrip(self):
        for days in (1, 5, 20, 250):
            for code in ("600519", "000001", "399001", "830799"):
                key = ck.build("stockflow_hist", code=code, days=days)
                parsed = ck.parse(key)
                self.assertIsNotNone(parsed, key)
                self.assertEqual(parsed.params, {"code": code, "days": days})
                self.assertEqual(
                    ck.build("stockflow_hist", **parsed.params), key,
                    "parse 接受的键必须能被 build 逐字节重建")

    def test_build_canonicalizes_string_days(self):
        # build 允许字符串，但输出永远是无前导零的规范形态
        self.assertEqual(ck.build("stockflow_hist", code=CODE, days="005"),
                         "stockflow_hist_600519_d5")
        self.assertEqual(ck.build("stockflow_hist", code=CODE, days="250"),
                         "stockflow_hist_600519_d250")

    def test_build_rejects_huge_day_string_without_int_limit(self):
        with self.assertRaises(ValueError) as ctx:
            ck.build("stockflow_hist", code=CODE, days="9" * 4400)
        self.assertIn("days_invalid", str(ctx.exception))
        self.assertNotIn("4300", str(ctx.exception))

    def test_legacy_unscoped_still_compatible(self):
        key = "stockflow_hist_%s" % CODE
        parsed = ck.parse(key)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.spec.kind, "legacy")
        self.assertIsNone(parsed.params)
        self.assertIsNone(ck.params_for_key(key))
        self.assertEqual(ck.family_of(key), "stockflow_hist_legacy")
        self.assertTrue(ck.is_legacy_unscoped_stockflow(key))
        self.assertEqual(ck.split_stockflow_key(key), (CODE, None, True))

    def test_malformed_stockflow_key_is_not_guessed(self):
        key = "stockflow_hist_600519_d5x"
        self.assertIsNone(ck.parse(key))
        self.assertIsNone(ck.params_for_key(key),
                          "损坏键不得退化成 {} 被当成合法身份")
        self.assertEqual(ck.family_of(key), "")
        # 非资金流的未知键仍保持旧语义 {}
        self.assertEqual(ck.params_for_key("nonsense"), {})


class RouteHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._cache_file = d._CACHE_FILE
        self._status = d._market_status
        d._CACHE_FILE = os.path.join(self.tmp.name, "_data_cache.json")
        d._market_status = lambda: ("交易中", True)
        self._clear()
        self.app = Flask(__name__)
        self.app.register_blueprint(routes.bp)
        self.client = self.app.test_client()

    def tearDown(self):
        d._CACHE_FILE = self._cache_file
        d._market_status = self._status
        self._clear()
        self.tmp.cleanup()

    def _clear(self):
        d._IN_MEMORY_CACHE.clear()
        d._IN_FLIGHT.clear()
        d._LAST_SUCCESS.clear()
        d._LEGACY_MIGRATION_AT.clear()

    def read_cache(self):
        if not os.path.exists(d._CACHE_FILE):
            return {}
        with open(d._CACHE_FILE, encoding="utf-8") as fh:
            return json.load(fh)


class DaysHttpSafety(RouteHarness):
    """P2-B：HTTP days 预校验。"""

    def _get(self, query):
        return self.client.get("/api/stock-flow?" + query)

    def test_4400_digit_days_is_400_without_provider(self):
        huge = "9" * 4400
        with mock.patch.object(d._providers, "call") as call:
            r = self._get("code=600519&days=" + huge)
        self.assertEqual(r.status_code, 400)
        self.assertIn("1-250", r.get_json()["msg"])
        call.assert_not_called()
        self.assertEqual(self.read_cache(), {}, "非法参数不得写缓存")

    def test_normal_5_and_20_still_pass_through(self):
        seen = []

        def fake(code, days=20):
            seen.append((code, days))
            return flow_payload(days)

        with mock.patch.object(routes, "get_stock_money_flow", side_effect=fake):
            for days in ("5", "20"):
                r = self._get("code=600519&days=" + days)
                self.assertEqual(r.status_code, 200, days)
                self.assertEqual(len(r.get_json()["data"]["dates"]), int(days))
        self.assertEqual(seen, [("600519", 5), ("600519", 20)])

    def test_invalid_code_with_valid_days_reports_code_not_days(self):
        for code in ("abc", "60051", "700000", "600 519", ""):
            with mock.patch.object(d._providers, "call") as call:
                r = self._get("code=%s&days=5" % code)
            self.assertEqual(r.status_code, 400, code)
            msg = r.get_json()["msg"]
            self.assertIn("代码", msg, "%r 应报代码错误，实际：%s" % (code, msg))
            self.assertNotIn("1-250", msg, "非法代码不得误报为 days 非法")
            call.assert_not_called()
        self.assertEqual(self.read_cache(), {})

    def test_invalid_days_with_valid_code_reports_days(self):
        for raw in ("0", "251", "999", "0005", "abc", "", "1.5", "-5", "+5",
                    "%EF%BC%95"):
            with mock.patch.object(d._providers, "call") as call:
                r = self._get("code=600519&days=" + raw)
            self.assertEqual(r.status_code, 400, raw)
            self.assertIn("1-250", r.get_json()["msg"], raw)
            call.assert_not_called()
        self.assertEqual(self.read_cache(), {})

    def test_all_prevalidation_failures_call_provider_zero_times(self):
        cases = (
            ("600519", "0"), ("600519", "251"), ("600519", "9" * 4400),
            ("abc", "5"), ("700000", "20"), ("", "5"),
            ("600519", "\u0665"), ("600519", "1e2"),
        )
        with mock.patch.object(d._providers, "call") as call:
            for code, days in cases:
                r = self._get("code=%s&days=%s" % (code, days))
                self.assertEqual(r.status_code, 400, (code, days))
        call.assert_not_called()
        self.assertEqual(self.read_cache(), {})

    def test_service_still_rejects_invalid_days_directly(self):
        for bad in (0, 251, True, 5.0, "", None):
            with mock.patch.object(d._providers, "call") as call:
                with self.assertRaises(ValueError, msg=repr(bad)):
                    d.get_stock_money_flow(CODE, days=bad)
            call.assert_not_called()
        self.assertEqual(self.read_cache(), {})


if __name__ == "__main__":
    unittest.main()
