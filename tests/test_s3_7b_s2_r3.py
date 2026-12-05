# -*- coding: utf-8 -*-
"""S3-7B S2-r3：旧 market_flow 缓存的深层非有限数值（N9–N14）。

覆盖 GPT 复审指出的缺口：`_has_valid_data()` 只检查顶层金额，旧 v1 缓存的
`indices[*]`、`index_price`、`index_change` 含 NaN/Infinity 时仍会作为
file_fallback 返回，并进入图表。
"""

import hashlib
import json
import math
import os
import tempfile
import time
import unittest
from unittest import mock

import requests as real_requests
from flask import Flask

import chart_builder
import data_service as d
import routes

NAMES = {"000001": "上证指数", "399001": "深证成指"}


class Resp:
    def __init__(self, text):
        self.text = text
        self.status_code = 200
        self.encoding = None


def quote_text():
    parts = [""] * 88
    parts[0], parts[1], parts[2], parts[3] = "1", "上证指数", "000001", "3649.18"
    parts[30], parts[32] = "20261106150000", "-1.10"
    return "~".join(parts)


def flow_text(rows):
    return json.dumps({"data": {"diff": rows}})


def snap(code="000001", **over):
    row = {"f12": code, "f14": NAMES.get(code, ""),
           "f62": 5.0e8, "f66": 2.0e8, "f72": 3.0e8,
           "f78": 1.5e8, "f84": -6.5e8}
    row.update(over)
    for key in list(row):
        if row[key] is None:
            row.pop(key)
    return row


def poisoned_cache(**mutate):
    row = {"code": "000001", "name": "上证指数",
           "main_force": 5.0, "super_large": 2.0, "large_order": 3.0,
           "middle_order": 1.5, "small_order": -6.5, "partial": False}
    data = {
        "_flow_fields_v": 2, "_flow_available": True, "_flow_partial": False,
        "main_force": 5.0, "super_large": 2.0, "large_order": 3.0,
        "middle_order": 1.5, "small_order": -6.5,
        "date": "20261106", "flow_asof": "unknown",
        "index_name": "上证指数", "index_price": 3649.18,
        "index_change": -1.1,
        "configured_indices": ["000001", "399001"],
        "configured_names": ["上证指数", "深证成指"],
        "configured_index_coverage": "partial",
        "full_market_coverage": "unknown",
        "missing_indices": ["399001"], "missing_amount_indices": [],
        "duplicates": 0, "unexpected_indices": [],
        "indices": [row],
    }
    for key, value in mutate.items():
        if key.startswith("indices__"):
            data["indices"][0][key.split("__", 1)[1]] = value
        else:
            data[key] = value
    return data


def walk_nonfinite(obj, path="root"):
    bad = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            bad += walk_nonfinite(v, "%s.%s" % (path, k))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            bad += walk_nonfinite(v, "%s[%d]" % (path, i))
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        if not math.isfinite(float(obj)):
            bad.append(path)
    return bad


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._cache_file = d._CACHE_FILE
        self._status = d._market_status
        d._CACHE_FILE = os.path.join(self.tmp.name, "_data_cache.json")
        d._market_status = lambda: ("交易中", True)
        d._IN_MEMORY_CACHE.clear()
        d._IN_FLIGHT.clear()
        d._LAST_SUCCESS.clear()
        d._LEGACY_MIGRATION_AT.clear()

    def tearDown(self):
        d._CACHE_FILE = self._cache_file
        d._market_status = self._status
        d._IN_MEMORY_CACHE.clear()
        d._IN_FLIGHT.clear()
        d._LAST_SUCCESS.clear()
        d._LEGACY_MIGRATION_AT.clear()
        self.tmp.cleanup()

    def seed(self, data):
        with open(d._CACHE_FILE, "w", encoding="utf-8") as fh:
            json.dump({"market_flow": {"__data": data,
                                       "fetched_at": time.time() - 60}}, fh)

    def sha(self):
        with open(d._CACHE_FILE, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()

    def failing_http(self):
        calls = {"quote": 0, "flow": 0}

        def fake(url, params=None, **kw):
            if "gtimg" in url:
                calls["quote"] += 1
                return Resp(quote_text())
            calls["flow"] += 1
            raise real_requests.Timeout("flow down")

        return mock.patch.object(d.requests, "get", side_effect=fake), calls

    def assert_rejected_fallback(self, data):
        self.seed(data)
        before = self.sha()
        trace = {}
        patch, calls = self.failing_http()
        with patch:
            out = d.get_market_flow(trace=trace)
        self.assertIsNone(out, "非有限旧缓存不得作为 file_fallback 返回")
        self.assertEqual(trace.get("served"), "file_fallback")
        self.assertEqual(trace.get("cache_rejected"), "invalid_fallback")
        self.assertEqual(trace["providers"]["flow"]["status"], "failed")
        self.assertEqual(calls, {"quote": 1, "flow": 1})
        self.assertEqual(self.sha(), before, "拒绝旧缓存不得改写原文件")
        json.dumps(out, allow_nan=False)      # None 必须能严格序列化
        meta = d.data_meta("market_flow", served_from="file_fallback", trace=trace)
        self.assertEqual(meta["fetch_status"], "failed")
        return out


class OldCacheDeepNonFinite(Base):
    def test_n9_nested_main_force_nan(self):
        self.assert_rejected_fallback(
            poisoned_cache(indices__main_force=float("nan")))

    def test_n10_nested_super_large_infinity(self):
        self.assert_rejected_fallback(
            poisoned_cache(indices__super_large=float("inf")))

    def test_n11_index_price_nan(self):
        self.assert_rejected_fallback(poisoned_cache(index_price=float("nan")))

    def test_n12_index_change_negative_infinity(self):
        self.assert_rejected_fallback(
            poisoned_cache(index_change=float("-inf")))

    def test_n13_legal_partial_zero_negative_none_not_rejected(self):
        legal = poisoned_cache()
        legal["main_force"] = 0.0
        legal["super_large"] = -1.0
        legal["large_order"] = 0.0
        legal["middle_order"] = None
        legal["small_order"] = None
        legal["index_price"] = None
        legal["index_change"] = None
        legal["indices"][0]["main_force"] = 0.0
        legal["indices"][0]["super_large"] = -1.0
        legal["indices"][0]["large_order"] = 0.0
        legal["indices"][0]["middle_order"] = None
        legal["indices"][0]["small_order"] = None
        self.assertTrue(d._has_valid_data(legal),
                        "真实 0、负数、合法的 None 不能被误拒绝")

        # 走真实服务路径：部分数据（中单/小单缺失）仍应可用
        rows = [snap("000001", f78=None, f84=None), snap("399001")]
        patch, _ = self.failing_http()
        with mock.patch.object(d.requests, "get",
                               side_effect=lambda url, **kw: (
                                   Resp(quote_text()) if "gtimg" in url
                                   else Resp(flow_text(rows)))):
            out = d.get_market_flow(trace={})
        self.assertIsNotNone(out)
        self.assertIsNone(out["middle_order"])
        self.assertEqual(walk_nonfinite(out), [])

    def test_n14_service_and_chart_have_no_nonfinite(self):
        rows = [snap("000001", f62=0, f66=0, f72=0, f78=0, f84=0),
                snap("399001", f62=-5.0e8, f66=-1.0e8, f72=-4.0e8,
                     f78=1.0e6, f84=-1.0e6)]
        calls = {"quote": 0, "flow": 0}

        def fake(url, params=None, **kw):
            if "gtimg" in url:
                calls["quote"] += 1
                return Resp(quote_text())
            calls["flow"] += 1
            return Resp(flow_text(rows))

        with mock.patch.object(d.requests, "get", side_effect=fake):
            out = d.get_market_flow(trace={})
        self.assertIsNotNone(out)
        self.assertEqual(out["main_force"], -5.0)
        self.assertEqual(walk_nonfinite(out), [])
        chart = chart_builder.build_market_flow_chart(out)
        self.assertEqual(walk_nonfinite(chart), [])
        json.dumps(chart, allow_nan=False)
        self.assertEqual(chart["main_force"], -5.0)
        self.assertEqual(chart["items"][0]["value"], -1.0)

        # 图表层自身也要防御直接传入的 NaN（不改变结构，只显示为空）
        dirty = {"main_force": float("nan"), "super_large": float("inf"),
                 "large_order": 1.0, "middle_order": None,
                 "small_order": float("-inf"), "index_price": float("nan"),
                 "index_change": float("inf"), "date": "",
                 "configured_indices": [], "configured_names": []}
        chart2 = chart_builder.build_market_flow_chart(dirty)
        self.assertEqual(walk_nonfinite(chart2), [])
        self.assertIsNone(chart2["main_force"])
        self.assertIsNone(chart2["index_price"])
        self.assertIsNone(chart2["items"][0]["value"])
        json.dumps(chart2, allow_nan=False)


class ApiDeepNonFinite(Base):
    def setUp(self):
        super().setUp()
        self.app = Flask(__name__)
        self.app.register_blueprint(routes.bp)
        self.client = self.app.test_client()

    def test_n14_api_returns_controlled_failure_not_nan(self):
        self.seed(poisoned_cache(index_price=float("nan")))
        patch, _ = self.failing_http()
        with patch:
            r = self.client.get("/api/market-flow")
        self.assertEqual(r.status_code, 500)
        body = r.get_json()
        self.assertEqual(body["code"], 500)
        self.assertEqual(body["_providers"]["flow"]["status"], "failed")
        self.assertEqual(walk_nonfinite(body), [])


if __name__ == "__main__":
    unittest.main()
