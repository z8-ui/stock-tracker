# -*- coding: utf-8 -*-
"""S3-7B S2-r2：P1-A 非有限金额 / P1-B asof 来源（全部离线）。

N1–N8：金额必须是有限实数；非法指数不参与合计，绝不补 0 / 不返回 NaN。
D1–D6：资金业务日期只认东财自己的 asof；腾讯报价日期只能标成"报价日"。

所有用例都走真实 Provider 解析与真实 `get_market_flow()`，不直接调用
`math.isfinite()` 代替业务路径。
"""

import json
import math
import os
import tempfile
import unittest
from unittest import mock

import requests as real_requests
from flask import Flask

import chart_builder
import data_service as d
import routes
from services.data import cache_envelope as ce
from services.data.base import ProviderResult
from services.data.providers import eastmoney_flow as ef
from services.data.normalizers import yuan_to_yi

IDX = ({"name": "上证指数", "code": "000001"},
       {"name": "深证成指", "code": "399001"})
NAMES = {"000001": "上证指数", "399001": "深证成指"}


class Resp:
    def __init__(self, text):
        self.text = text
        self.status_code = 200
        self.encoding = None


def snap(code="000001", **over):
    row = {"f12": code, "f14": NAMES.get(code, ""),
           "f62": 5.0e8, "f66": 2.0e8, "f72": 3.0e8,
           "f78": 1.5e8, "f84": -6.5e8}
    row.update(over)
    for key in list(row):
        if row[key] is None:
            row.pop(key)
    return row


def row_399001(**over):
    base = {"f12": "399001", "f14": "深证成指",
            "f62": 1.0e8, "f66": 5.0e7, "f72": 5.0e7,
            "f78": 2.0e7, "f84": 8.0e7}
    base.update(over)
    for key in list(base):
        if base[key] is None:
            base.pop(key)
    return base


def flow_text(rows):
    return json.dumps({"data": {"diff": rows}})


def tencent_text(when="20200102150000"):
    parts = [""] * 88
    parts[0], parts[1], parts[2], parts[3] = "1", "上证指数", "000001", "3649.18"
    parts[30], parts[32] = when, "-1.10"
    return "~".join(parts)


def walk_nonfinite(obj, path="root"):
    """返回所有非有限数值的路径；bool 不算数值。"""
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


def flow_data_payload(main=10.0, asof_ignored=None):
    rows = [
        {"code": "000001", "name": "上证指数", "main_force": 5.0,
         "super_large": 2.0, "large_order": 3.0, "middle_order": 1.5,
         "small_order": -6.5, "partial": False},
        {"code": "399001", "name": "深证成指", "main_force": main - 5.0,
         "super_large": 0.5, "large_order": 0.5, "middle_order": 0.2,
         "small_order": 0.8, "partial": False},
    ]
    return {
        "indices": rows,
        "total": {"main_force": main, "super_large": 2.5, "large_order": 3.5,
                  "middle_order": 1.7, "small_order": -5.7},
        "partial": False, "missing": [], "missing_amounts": [],
        "configured_indices": ["000001", "399001"],
        "configured_names": ["上证指数", "深证成指"],
        "configured_index_coverage": "complete",
        "full_market_coverage": "unknown",
        "duplicates": 0, "unexpected": [],
    }


class ProviderBase(unittest.TestCase):
    def fetch(self, rows):
        p = ef.EastMoneyFlowProvider()
        with mock.patch.object(ef.requests, "get",
                               return_value=Resp(flow_text(rows))):
            return p.fetch(mode="market_snapshot", indices=IDX)


class NonFiniteAmounts(ProviderBase):
    """N1–N7：Provider 层必须拒绝非法金额。"""

    def test_n1_nan_f62_excluded_other_index_valid(self):
        res = self.fetch([snap("000001"), snap("399001", f62="NaN")])
        self.assertEqual(res.status, "partial")
        self.assertEqual(res.extra["completeness"], "partial")
        self.assertEqual(res.data["total"]["main_force"], 5.0)
        self.assertTrue(math.isfinite(res.data["total"]["main_force"]))
        self.assertEqual(res.data["missing"], ["399001"])
        self.assertEqual(res.data["missing_amounts"], ["399001"])
        self.assertIn("index:399001", res.missing)
        self.assertEqual([r["code"] for r in res.data["indices"]], ["000001"])

    def test_n2_positive_infinity(self):
        res = self.fetch([snap("000001"),
                          snap("399001", f62=float("inf"))])
        self.assertEqual(res.status, "partial")
        self.assertEqual(res.data["total"]["main_force"], 5.0)
        self.assertEqual(res.data["missing_amounts"], ["399001"])
        self.assertEqual(walk_nonfinite(res.data), [])

    def test_n3_negative_infinity_in_super_large(self):
        res = self.fetch([snap("000001"),
                          snap("399001", f66=float("-inf"))])
        self.assertEqual(res.status, "partial")
        self.assertEqual(res.data["total"]["main_force"], 5.0)
        self.assertEqual(res.data["missing_amounts"], ["399001"])
        self.assertEqual(walk_nonfinite(res.data), [])

    def test_n4_nan_middle_small_is_unknown_not_zero(self):
        for field in ("f78", "f84"):
            res = self.fetch([snap("000001"),
                              row_399001(**{field: "NaN"})])
            self.assertEqual(res.status, "partial", field)
            self.assertEqual(res.data["total"]["main_force"], 6.0, field)
            self.assertIsNone(res.data["total"]["middle_order"], field)
            self.assertIsNone(res.data["total"]["small_order"], field)
            bad = [r for r in res.data["indices"] if r["code"] == "399001"][0]
            self.assertIsNone(bad["middle_order"])
            self.assertIsNone(bad["small_order"])
            self.assertEqual(walk_nonfinite(res.data), [], field)

    def test_n5_boolean_amount_is_rejected(self):
        with self.assertRaises(ValueError):
            yuan_to_yi(True)
        res = self.fetch([snap("000001"), snap("399001", f62=True)])
        self.assertEqual(res.status, "partial")
        self.assertEqual(res.data["missing_amounts"], ["399001"],
                         "bool 不能被 float(True) 静默接受")
        self.assertEqual(res.data["total"]["main_force"], 5.0)
        self.assertNotIn("399001", [r["code"] for r in res.data["indices"]])

    def test_n6_real_zero_negative_and_small_are_kept(self):
        self.assertEqual(yuan_to_yi(0), 0.0)
        self.assertEqual(yuan_to_yi(-5.0e8), -5.0)
        self.assertEqual(yuan_to_yi(1.0e6), 0.01)
        res = self.fetch([
            snap("000001", f62=0, f66=0, f72=0, f78=0, f84=0),
            snap("399001", f62=-5.0e8, f66=-1.0e8, f72=-4.0e8,
                 f78=1.0e6, f84=-1.0e6),
        ])
        self.assertEqual(res.status, "success")
        self.assertEqual(res.data["configured_index_coverage"], "complete")
        self.assertEqual(res.data["total"]["main_force"], -5.0)
        self.assertEqual(res.data["indices"][0]["main_force"], 0.0)
        self.assertEqual(res.data["indices"][1]["small_order"], -0.01)
        self.assertEqual(walk_nonfinite(res.data), [])

    def test_n7_all_critical_amounts_invalid_no_success_no_zero(self):
        res = self.fetch([snap("000001", f62="NaN"),
                          snap("399001", f62=float("inf"))])
        self.assertNotEqual(res.status, "success")
        self.assertNotEqual(res.extra["completeness"], "complete")
        self.assertIsNone(res.data["total"])
        self.assertEqual(res.data["configured_index_coverage"], "none")
        self.assertEqual(sorted(res.data["missing"]), ["000001", "399001"])


class ServiceBase(unittest.TestCase):
    SESSION = ("交易中", True)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._cache_file = d._CACHE_FILE
        self._status = d._market_status
        d._CACHE_FILE = os.path.join(self.tmp.name, "_data_cache.json")
        d._market_status = lambda: self.SESSION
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

    def cache(self):
        if not os.path.exists(d._CACHE_FILE):
            return {}
        with open(d._CACHE_FILE, encoding="utf-8") as fh:
            return json.load(fh)

    def http(self, rows=None, quote=None, quote_exc=None, flow_exc=None):
        body = flow_text(rows if rows is not None else [snap(), row_399001()])

        def fake(url, params=None, **kw):
            if "gtimg" in url:
                if quote_exc is not None:
                    raise quote_exc
                return Resp(quote if quote is not None else tencent_text())
            if flow_exc is not None:
                raise flow_exc
            return Resp(body)

        return mock.patch.object(d.requests, "get", side_effect=fake)

    def meta_from_cache(self):
        return (self.cache().get("market_flow") or {}).get("meta") or {}


class ServiceNonFinite(ServiceBase):
    """N8：生产 get_market_flow 不返回/不缓存 NaN、Infinity。"""

    def test_n8_partial_valid_is_finite_and_cache_clean(self):
        trace = {}
        with self.http([snap("000001"), snap("399001", f62="NaN")]):
            out = d.get_market_flow(trace=trace)
        self.assertIsNotNone(out)
        self.assertTrue(math.isfinite(out["main_force"]))
        self.assertEqual(out["main_force"], 5.0)
        self.assertEqual(walk_nonfinite(out), [])
        self.assertEqual(trace["providers"]["flow"]["status"], "partial")
        cache = self.cache()
        self.assertEqual(cache["market_flow"]["meta"]["completeness"], "partial")
        # allow_nan=False：缓存里只要有一个 NaN/Infinity 就会抛错
        json.dumps(cache, allow_nan=False)

    def test_n8_all_invalid_returns_none_and_writes_nothing(self):
        trace = {}
        with self.http([snap("000001", f62="NaN"),
                        snap("399001", f66=float("inf"))]):
            out = d.get_market_flow(trace=trace)
        self.assertIsNone(out)
        self.assertEqual(trace["providers"]["flow"]["status"], "partial")
        self.assertFalse(trace["providers"]["flow"]["usable"])
        self.assertNotIn("market_flow", self.cache())

    def test_n8_poisoned_old_cache_is_not_served(self):
        """旧缓存即使带 _flow_available=True，只要金额非有限就不能回退展示。"""
        import time as _time
        base = {"_flow_fields_v": 2, "_flow_available": True,
                "main_force": 5.0, "super_large": 1.0,
                "large_order": 2.0, "middle_order": 0.0,
                "small_order": 0.0, "date": "20200102",
                "index_name": "上证指数", "index_price": 3000.0,
                "index_change": 0.0,
                "configured_indices": ["000001", "399001"],
                "configured_names": ["上证指数", "深证成指"],
                "configured_index_coverage": "complete",
                "full_market_coverage": "unknown",
                "missing_indices": [], "missing_amount_indices": []}
        for field in ("main_force", "middle_order"):
            d._IN_MEMORY_CACHE.clear()
            poison = dict(base, **{field: float("nan")})
            with open(d._CACHE_FILE, "w", encoding="utf-8") as fh:
                json.dump({"market_flow": {"__data": poison,
                                           "fetched_at": _time.time() - 60}}, fh)
            with self.http(flow_exc=real_requests.Timeout("flow down")):
                out = d.get_market_flow(trace={})
            self.assertIsNone(out, "%s=NaN 的旧缓存不能作为失败回退返回" % field)


class AsofBase(ServiceBase):
    def setUp(self):
        super().setUp()
        self.app = Flask(__name__)
        self.app.register_blueprint(routes.bp)
        self.client = self.app.test_client()


class AsofSource(AsofBase):
    """D1–D6：资金日期只来自东财，不借腾讯报价日期。"""

    def test_d1_flow_without_asof_quote_has_date(self):
        trace = {}
        with self.http([snap(), row_399001()], quote=tencent_text("20200102150000")):
            out = d.get_market_flow(trace=trace)
        self.assertEqual(out["date"], "20200102", "旧字段保留腾讯报价日期")
        self.assertEqual(out["date_source"], "tencent_quote")
        self.assertEqual(out["flow_asof"], "unknown")
        meta = self.meta_from_cache()
        self.assertEqual(meta["source"], "eastmoney_flow")
        self.assertEqual(meta["asof"], "unknown")
        self.assertEqual(meta["asof_source"], "unknown")
        dm = d.data_meta("market_flow", served_from="network", trace=trace)
        self.assertEqual(dm["asof"], "unknown")

    def test_d2_flow_without_asof_quote_failed(self):
        trace = {}
        with self.http([snap(), row_399001()],
                       quote_exc=real_requests.Timeout("quote down")):
            out = d.get_market_flow(trace=trace)
        self.assertEqual(out["date"], "")
        self.assertEqual(out["date_source"], "unknown")
        self.assertEqual(out["flow_asof"], "unknown")
        meta = self.meta_from_cache()
        self.assertEqual(meta["asof"], "unknown")
        self.assertEqual(meta["asof_source"], "unknown")

    def test_d3_stale_quote_date_is_not_fund_asof(self):
        trace = {}
        with self.http([snap(), row_399001()], quote=tencent_text("20200102150000")):
            d.get_market_flow(trace=trace)
        meta = self.meta_from_cache()
        self.assertNotEqual(meta["asof"], "20200102")
        self.assertEqual(meta["asof"], "unknown")
        self.assertEqual(meta["asof_source"], "unknown")

    def test_d4_provider_asof_is_used_independently(self):
        def fake_call(name, *args, **kwargs):
            if name == "tencent_quote":
                return ProviderResult(data=tencent_text().split("~"),
                                      source="tencent_quote", status="success",
                                      asof="20200102")
            return ProviderResult(data=flow_data_payload(), source="eastmoney_flow",
                                  status="success", asof="20261106",
                                  extra={"completeness": "complete", "missing": []})

        trace = {}
        with mock.patch.object(d._providers, "call", side_effect=fake_call):
            out = d.get_market_flow(trace=trace)
        self.assertEqual(out["flow_asof"], "20261106")
        self.assertEqual(out["date"], "20200102")
        meta = self.meta_from_cache()
        self.assertEqual(meta["asof"], "20261106")
        self.assertEqual(meta["asof_source"], "provider")
        self.assertEqual(meta["source"], "eastmoney_flow")
        self.assertEqual(d.data_meta("market_flow", served_from="network",
                                     trace=trace)["asof"], "20261106")

    def test_d5_v2_hash_schema_and_rollback_still_valid(self):
        with self.http([snap(), row_399001()], quote=tencent_text("20200102150000")):
            d.get_market_flow(trace={})
        entry = self.cache()["market_flow"]
        self.assertEqual(entry["v"], 2)
        self.assertEqual(entry["meta"]["schema"], 2)
        self.assertEqual(entry["meta"]["asof"], "unknown")
        self.assertEqual(ce.read_entry(entry, "market_flow", {}).status,
                         ce.READ_OK_V2)
        self.assertEqual(ce.read_entry(entry, "market_flow", {"days": 5}).status,
                         ce.READ_PARAMS_MISMATCH)
        self.assertEqual(ce.classify(entry), "v2")

    def test_d6_api_keeps_fields_and_marks_quote_date(self):
        with self.http([snap(), row_399001()], quote=tencent_text("20200102150000")):
            r = self.client.get("/api/market-flow")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()["data"]
        for key in ("title", "date", "main_force", "index_name", "index_price",
                    "index_change", "items", "colors"):
            self.assertIn(key, data)
        self.assertEqual(data["date"], "20200102")
        self.assertEqual(data["quote_date"], "20200102")
        self.assertEqual(data["flow_asof"], "unknown")
        self.assertEqual(data["date_source"], "tencent_quote")
        self.assertIn("报价日 20200102", data["title"])
        self.assertNotIn("全市", data["title"])

    def test_d6_chart_without_quote_date_has_no_fake_date(self):
        chart = chart_builder.build_market_flow_chart(
            {"date": "", "flow_asof": "unknown",
             "configured_indices": [], "configured_names": []})
        self.assertEqual(chart["title"], "指定指数资金合计")
        self.assertEqual(chart["date"], "")
        self.assertEqual(chart["date_source"], "unknown")
        self.assertEqual(chart["flow_asof"], "unknown")


    def test_d7_old_v2_derived_asof_is_not_trusted(self):
        """r1 写下的 v2 条目 asof_source=derived，读到时必须降为 unknown。"""
        import time as _time
        ts = _time.time()
        data = flow_data_payload()
        meta = d._market_flow_meta(
            dict(data, flow_asof="20200102", _flow_partial=False), ts)
        self.assertEqual(meta["asof"], "20200102")
        meta["asof_source"] = "derived"          # 模拟 r1 的旧元数据
        entry = ce.build_entry("market_flow", data, ts,
                               source="eastmoney_flow", params={}, meta=meta)
        with open(d._CACHE_FILE, "w", encoding="utf-8") as fh:
            json.dump({"market_flow": entry}, fh)
        dm = d.data_meta("market_flow", served_from="file",
                         trace={"version": ts})
        self.assertEqual(dm["meta_status"], "ok")
        self.assertEqual(dm["asof"], "unknown",
                         "旧 v2 的 derived 日期不能继续冒充资金业务日期")


if __name__ == "__main__":
    unittest.main()
