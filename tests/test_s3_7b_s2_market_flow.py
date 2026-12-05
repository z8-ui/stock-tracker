# -*- coding: utf-8 -*-
"""S3-7B S2：指数严格对齐、Provider 状态与 market_flow v2（全部离线）。

覆盖 GPT 授权的 S2 强制测试 16 项：

 1  请求参数确实包含 f12/f14
 2  返回指数顺序颠倒
 3  多返回一个非请求指数
 4  同代码重复返回
 5  只返回 1/2 个指数
 6  两个指数都没有返回（diff 空）
 7  指数存在但金额字段缺失
 8  Provider partial 与 completeness=partial
 9  腾讯报价失败、东财资金成功
10  东财资金失败、腾讯报价成功
11  v1→v2 惰性兼容
12  v2 hash、参数、Mock 拒绝
13  同键并发刷新（single-flight）
14  失败回退和请求级状态真实性
15  现有 API 和前端契约不变
16  原 S3-6 / S3-7A / S1 回归（由全量日志另行提供）

所有报文都是受控构造，不依赖真实网络。
"""

import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import requests as real_requests
from flask import Flask

import chart_builder
import data_service as d
import routes
from services.data import cache_envelope as ce
from services.data.providers import eastmoney_flow as ef

IDX = ({"name": "上证指数", "code": "000001"},
       {"name": "深证成指", "code": "399001"})
NAMES = {"000001": "上证指数", "399001": "深证成指"}
CODE = "600519"


class Resp:
    def __init__(self, text="", payload=None, status=200):
        self.text = text if text is not None else json.dumps(payload or {})
        self.status_code = status
        self.encoding = None


def tencent_text(price="3649.18", when="20261106150000", change="-1.10"):
    parts = [""] * 88
    parts[0] = "1"
    parts[1] = "上证指数"
    parts[2] = "000001"
    parts[3] = price
    parts[30] = when
    parts[32] = change
    return "~".join(parts)


def snap_row(code="000001", name=None, **over):
    base = {"f12": code, "f14": NAMES.get(code, name or ""),
            "f62": 5.0e8, "f66": 2.0e8, "f72": 3.0e8,
            "f78": 1.5e8, "f84": -6.5e8}
    base.update(over)
    for key in list(base):
        if base[key] is None:
            base.pop(key)
    return base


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


def v1_market_data(**over):
    base = {"_flow_fields_v": 2, "_flow_available": True, "_flow_partial": False,
            "main_force": 6.0, "super_large": 2.5, "large_order": 3.5,
            "middle_order": 1.7, "small_order": -5.7, "date": "20261106",
            "index_name": "上证指数", "index_price": 3649.18,
            "index_change": -1.1,
            "configured_indices": ["000001", "399001"],
            "configured_names": ["上证指数", "深证成指"],
            "configured_index_coverage": "complete",
            "full_market_coverage": "unknown",
            "missing_indices": [], "missing_amount_indices": [],
            "duplicates": 0, "unexpected_indices": []}
    base.update(over)
    return base


# ============================================================== Provider
class ProviderSnapshots(unittest.TestCase):
    """S2-A：只按 f12 对齐。"""

    def setUp(self):
        self.provider = ef.EastMoneyFlowProvider()

    def snap(self, rows, indices=IDX, text=None):
        payload = text if text is not None else flow_text(rows)
        with mock.patch.object(ef.requests, "get", return_value=Resp(text=payload)):
            return self.provider.fetch(mode="market_snapshot", indices=indices)

    def test_request_contains_f12_f14_and_exact_secids(self):
        seen = {}

        def spy(url, params=None, **kw):
            seen.update(params or {})
            return Resp(text=flow_text([snap_row(), row_399001()]))

        with mock.patch.object(ef.requests, "get", side_effect=spy):
            self.provider.fetch(mode="market_snapshot", indices=IDX)
        fields = seen["fields"].split(",")
        self.assertIn("f12", fields, "请求必须包含 f12，否则无法按代码对齐")
        self.assertIn("f14", fields)
        self.assertEqual(seen["secids"], "1.000001,0.399001")
        self.assertEqual(seen["fltt"], "2")

    def test_reversed_order_aligned_by_code(self):
        res = self.snap([row_399001(), snap_row()])
        self.assertEqual(res.status, "success")
        rows = res.data["indices"]
        self.assertEqual([r["code"] for r in rows], ["000001", "399001"])
        self.assertEqual([r["name"] for r in rows], ["上证指数", "深证成指"])
        self.assertEqual([r["main_force"] for r in rows], [5.0, 1.0],
                         "乱序返回必须按代码贴值，不能按数组位置")
        self.assertEqual(res.data["total"]["main_force"], 6.0)
        self.assertEqual(res.data["configured_index_coverage"], "complete")

    def test_extra_index_is_ignored(self):
        extra = snap_row("000300", f62=9.9e9, f66=9.9e9, f72=9.9e9)
        res = self.snap([snap_row(), row_399001(), extra])
        self.assertEqual(res.status, "success")
        self.assertEqual(res.data["total"]["main_force"], 6.0,
                         "非请求指数不得参与合计")
        self.assertEqual(res.data["unexpected"], ["000300"])
        self.assertIn("extra:1", res.notes)

    def test_duplicate_code_not_double_counted(self):
        duplicate = snap_row(f62=5.0e9, f66=2.0e9, f72=3.0e9)
        res = self.snap([snap_row(), duplicate, row_399001()])
        self.assertEqual(res.status, "success")
        self.assertEqual(res.data["total"]["main_force"], 6.0,
                         "同代码重复返回不得重复累加")
        self.assertEqual(res.data["duplicates"], 1)
        self.assertIn("duplicate:000001", res.notes)
        self.assertEqual(len(res.data["indices"]), 2)

    def test_only_one_of_two_is_partial(self):
        res = self.snap([snap_row()])
        self.assertEqual(res.status, "partial")
        self.assertTrue(res.data["partial"])
        self.assertEqual(res.data["missing"], ["399001"])
        self.assertIn("index:399001", res.missing)
        self.assertEqual(res.data["total"]["main_force"], 5.0)
        self.assertEqual(res.data["configured_index_coverage"], "partial")

    def test_none_returned_is_empty(self):
        res = self.snap([])
        self.assertEqual(res.status, "empty")
        self.assertIsNone(res.data)

    def test_amount_missing_index_not_counted_and_no_zero(self):
        res = self.snap([snap_row(),
                         row_399001(f72=None)], indices=IDX)
        self.assertEqual(res.status, "partial")
        self.assertEqual(res.data["total"]["main_force"], 5.0,
                         "缺金额的指数不得补 0 参与合计")
        self.assertEqual(res.data["missing"], ["399001"])
        self.assertEqual(res.data["missing_amounts"], ["399001"])
        self.assertIn("index:399001", res.missing)

    def test_no_f12_is_partial_and_never_positional(self):
        rows = [{"f62": 5.0e8, "f66": 2.0e8, "f72": 3.0e8},
                {"f62": 1.0e8, "f66": 5.0e7, "f72": 5.0e7}]
        res = self.snap(rows)
        self.assertEqual(res.status, "partial")
        self.assertIsNone(res.data["total"], "无法对齐时不得造 0 合计")
        self.assertEqual(res.data["indices"], [])
        self.assertEqual(res.data["missing"], ["000001", "399001"])
        self.assertIn("unidentified:2", res.notes)

    def test_complete_is_only_configured_coverage_not_full_market(self):
        res = self.snap([snap_row(), row_399001()])
        self.assertEqual(res.data["configured_index_coverage"], "complete")
        self.assertEqual(res.data["full_market_coverage"], "unknown",
                         "两个指数齐全不能推断全市场覆盖")

    def test_dict_diff_shape_is_supported(self):
        payload = json.dumps({"data": {"diff": {
            "0": snap_row(), "1": row_399001()}}})
        res = self.snap(None, text=payload)
        self.assertEqual(res.status, "success")
        self.assertEqual(res.data["total"]["main_force"], 6.0)


# ============================================================== Service
class ServiceBase(unittest.TestCase):
    SESSION = ("交易中", True)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._cache_file = d._CACHE_FILE
        self._status = d._market_status
        d._CACHE_FILE = os.path.join(self.tmp.name, "_data_cache.json")
        d._market_status = lambda: self.SESSION
        self._clear()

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
        d._INDUSTRY_PE_LAST_DIAG = {}

    def read_cache(self):
        if not os.path.exists(d._CACHE_FILE):
            return {}
        with open(d._CACHE_FILE, encoding="utf-8") as fh:
            return json.load(fh)

    def seed(self, key, data, age_sec=60):
        with open(d._CACHE_FILE, "w", encoding="utf-8") as fh:
            json.dump({key: {"__data": data, "fetched_at": time.time() - age_sec}},
                      fh)

    def http(self, rows=None, quote=None, quote_exc=None, flow_exc=None,
             flow_delay=0.0):
        calls = {"quote": 0, "flow": 0}
        body = flow_text(rows if rows is not None else [snap_row(), row_399001()])

        def fake(url, params=None, **kw):
            if "gtimg" in url:
                calls["quote"] += 1
                if quote_exc is not None:
                    raise quote_exc
                return Resp(text=quote if quote is not None else tencent_text())
            calls["flow"] += 1
            if flow_delay:
                time.sleep(flow_delay)
            if flow_exc is not None:
                raise flow_exc
            return Resp(text=body)

        return mock.patch.object(d.requests, "get", side_effect=fake), calls


class ServiceStatusAndCache(ServiceBase):
    def test_partial_writes_v2_meta_partial(self):
        trace = {}
        patch, _ = self.http([snap_row()])
        with patch:
            out = d.get_market_flow(trace=trace)
        self.assertIsNotNone(out)
        self.assertEqual(out["_providers"]["flow"]["status"], "partial")
        entry = self.read_cache()["market_flow"]
        self.assertEqual(entry["v"], 2)
        self.assertEqual(entry["params"], {})
        self.assertIn("data_hash", entry["meta"])
        self.assertEqual(entry["meta"]["completeness"], "partial")
        self.assertEqual(entry["meta"]["rows"], 1)
        self.assertEqual(entry["meta"]["total"], 2)
        self.assertIn("index:399001", entry["meta"]["missing"])
        # 元数据只描述数据本身：不写 full_market 覆盖，也不写请求级状态
        self.assertNotIn("full_market_coverage", entry["meta"])
        self.assertNotIn("providers", entry["meta"])
        self.assertNotIn("fetch_status_now", entry["meta"])

    def test_quote_failure_keeps_flow_success(self):
        trace = {}
        patch, calls = self.http([snap_row(), row_399001()],
                                 quote_exc=real_requests.Timeout("quote down"))
        with patch:
            out = d.get_market_flow(trace=trace)
        self.assertIsNotNone(out, "腾讯报价失败不能让东财资金数据变成 empty")
        self.assertEqual(out["main_force"], 6.0)
        self.assertEqual(out["super_large"], 2.5)
        self.assertIsNone(out["index_price"], "报价失败时不得写 0 价格")
        self.assertIsNone(out["index_change"])
        self.assertTrue(out["_flow_available"])
        self.assertEqual(out["_providers"]["quote"]["status"], "failed")
        self.assertEqual(out["_providers"]["flow"]["status"], "success")
        self.assertEqual(calls["quote"], 1)
        self.assertEqual(calls["flow"], 1)
        self.assertIn("market_flow", self.read_cache())

    def test_flow_failure_does_not_fabricate_from_quote(self):
        trace = {}
        patch, _ = self.http(quote=tencent_text(),
                             flow_exc=real_requests.Timeout("flow down"))
        with patch:
            out = d.get_market_flow(trace=trace)
        self.assertIsNone(out, "资金源失败必须返回 None，不能用报价造 0 亿")
        self.assertEqual(trace["providers"]["flow"]["status"], "failed")
        self.assertEqual(trace["providers"]["quote"]["status"], "success")
        self.assertNotIn("market_flow", self.read_cache())

    def test_v1_lazy_compat_then_v2_on_refresh(self):
        self.seed("market_flow", v1_market_data(), age_sec=60)
        # 休市：优先文件缓存，不联网；旧 v1 条目必须可读且不被删除
        d._market_status = lambda: ("周末休市", False)
        with mock.patch.object(d.requests, "get",
                               side_effect=AssertionError("休市不许联网")):
            out = d.get_market_flow(trace={"served": None})
        self.assertIsNotNone(out)
        self.assertEqual(out["main_force"], 6.0)
        self.assertIn("market_flow", self.read_cache())
        self.assertNotIn("v", self.read_cache()["market_flow"])
        meta = d.data_meta("market_flow", served_from="file")
        self.assertEqual(meta["meta_status"], "missing")
        self.assertEqual(meta["completeness"], "unknown",
                         "v1 旧数据不得冒充 complete")
        self.assertEqual(meta["freshness"], "unknown",
                         "没有可信元数据时不得冒充 fresh")

        # 交易时段清内存后自然刷新 → 同键写 v2
        d._market_status = lambda: ("交易中", True)
        d._IN_MEMORY_CACHE.clear()
        patch, _ = self.http([snap_row(), row_399001()])
        with patch:
            out2 = d.get_market_flow(trace={})
        self.assertEqual(out2["main_force"], 6.0)
        entry = self.read_cache()["market_flow"]
        self.assertEqual(entry["v"], 2)
        self.assertEqual(entry["meta"]["completeness"], "complete")

    def test_v2_hash_tamper_rejected_and_refetched(self):
        patch, _ = self.http([snap_row(), row_399001()])
        with patch:
            d.get_market_flow(trace={})
        cache = self.read_cache()
        cache["market_flow"]["__data"]["main_force"] = 999.0
        with open(d._CACHE_FILE, "w", encoding="utf-8") as fh:
            json.dump(cache, fh)
        d._IN_MEMORY_CACHE.clear()
        d._market_status = lambda: ("周末休市", False)
        trace = {}
        patch, _ = self.http([snap_row(), row_399001()])
        with patch:
            out = d.get_market_flow(trace=trace)
        self.assertNotEqual(out["main_force"], 999.0, "hash 不符的 v2 必须拒绝")
        self.assertEqual(out["main_force"], 6.0)
        self.assertEqual(trace.get("cache_rejected"), ce.READ_INTEGRITY_REJECTED)

    def test_v2_params_mismatch_rejected(self):
        patch, _ = self.http([snap_row(), row_399001()])
        with patch:
            d.get_market_flow(trace={})
        entry = self.read_cache()["market_flow"]
        self.assertEqual(ce.read_entry(entry, "market_flow", {}).status,
                         ce.READ_OK_V2)
        self.assertEqual(ce.read_entry(entry, "market_flow", {"days": 5}).status,
                         ce.READ_PARAMS_MISMATCH)

    def test_mock_data_never_written(self):
        ts = time.time()
        mock_data = v1_market_data(is_mock=True)
        ok = d._cache_update("market_flow", mock_data, ts,
                             meta=d._market_flow_meta(mock_data, ts))
        self.assertFalse(ok)
        self.assertNotIn("market_flow", self.read_cache())

    def test_same_key_concurrent_refresh_is_single_flight(self):
        results = {}
        patch, calls = self.http([snap_row(), row_399001()], flow_delay=0.2)

        def worker(idx):
            results[idx] = d.get_market_flow(trace={})

        with patch:
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(calls["flow"], 1, "同键并发只允许一次真实上游请求")
        self.assertEqual(results[0]["main_force"], 6.0)
        self.assertEqual(results[1]["main_force"], 6.0)

    def test_failure_fallback_request_status_is_truthful(self):
        self.seed("market_flow", v1_market_data(), age_sec=1800)
        trace = {}
        patch, _ = self.http(flow_exc=real_requests.Timeout("flow down"))
        with patch:
            out = d.get_market_flow(trace=trace)
        self.assertIsNotNone(out, "有旧缓存时失败应降级返回旧值")
        self.assertEqual(trace["served"], "file_fallback")
        self.assertEqual(trace["providers"]["flow"]["status"], "failed",
                         "本次确实打了上游并失败，不能写成 not_attempted")
        meta = d.data_meta("market_flow", served_from="file_fallback", trace=trace)
        self.assertEqual(meta["freshness"], "stale")
        self.assertEqual(meta["fetch_status"], "failed")

    def test_cache_hit_reports_not_attempted(self):
        patch, _ = self.http([snap_row(), row_399001()])
        with patch:
            d.get_market_flow(trace={})
        trace = {}
        with mock.patch.object(d.requests, "get",
                               side_effect=AssertionError("内存命中不许联网")):
            out = d.get_market_flow(trace=trace)
        self.assertEqual(out["main_force"], 6.0)
        self.assertEqual(trace["served"], "memory")
        self.assertEqual(trace["providers"]["flow"]["status"], "not_attempted",
                         "缓存命中不得把上次抓取状态当成本次请求状态")


# ============================================================== API
class ApiContract(ServiceBase):
    def setUp(self):
        super().setUp()
        self.app = Flask(__name__)
        self.app.register_blueprint(routes.bp)
        self.client = self.app.test_client()

    def test_api_contract_keeps_old_fields_and_adds_status(self):
        patch, _ = self.http([snap_row(), row_399001()])
        with patch:
            r = self.client.get("/api/market-flow")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["code"], 200)
        data = body["data"]
        for key in ("title", "date", "main_force", "index_name", "index_price",
                    "index_change", "items", "colors"):
            self.assertIn(key, data, key)
        self.assertEqual([i["name"] for i in data["items"]],
                         ["超大单", "大单", "中单", "小单"])
        self.assertIn("指定指数资金合计", data["title"])
        self.assertNotIn("全市", data["title"])
        self.assertEqual(data["configured_index_coverage"], "complete")
        self.assertEqual(data["full_market_coverage"], "unknown")
        self.assertIn("_providers", body)
        self.assertEqual(body["_providers"]["flow"]["status"], "success")
        self.assertIn("coverage", body)
        self.assertIn("_cache", body)
        self.assertEqual(body["_cache"]["completeness"], "complete")
        self.assertIsInstance(body["is_stale"], bool)
        self.assertIn("asof", body)

        # 第二次请求走内存：_cache 仍然是 complete，但 provider 状态必须是 not_attempted
        r2 = self.client.get("/api/market-flow")
        self.assertEqual(r2.status_code, 200)
        body2 = r2.get_json()
        self.assertEqual(body2["_providers"]["flow"]["status"], "not_attempted")
        self.assertEqual(body2["_cache"]["completeness"], "complete")

    def test_api_quote_failure_still_returns_flow(self):
        patch, _ = self.http([snap_row(), row_399001()],
                             quote_exc=real_requests.Timeout("quote down"))
        with patch:
            r = self.client.get("/api/market-flow")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertIsNone(body["data"]["index_price"])
        self.assertEqual(body["_providers"]["quote"]["status"], "failed")
        self.assertEqual(body["_providers"]["flow"]["status"], "success")
        self.assertEqual(body["data"]["main_force"], 6.0)

    def test_api_flow_failure_is_500_with_status(self):
        patch, _ = self.http(flow_exc=real_requests.Timeout("flow down"))
        with patch:
            r = self.client.get("/api/market-flow")
        self.assertEqual(r.status_code, 500)
        body = r.get_json()
        self.assertEqual(body["code"], 500)
        self.assertEqual(body["_providers"]["flow"]["status"], "failed")
        self.assertEqual(body["_providers"]["quote"]["status"], "success")

    def test_partial_title_says_partial_and_missing(self):
        patch, _ = self.http([snap_row()])
        with patch:
            r = self.client.get("/api/market-flow")
        body = r.get_json()
        self.assertEqual(body["_providers"]["flow"]["status"], "partial")
        title = body["data"]["title"]
        self.assertIn("部分", title)
        self.assertIn("缺深证成指", title)
        self.assertEqual(body["coverage"]["configured_index_coverage"], "partial")
        self.assertEqual(body["_cache"]["completeness"], "partial")


class ChartContract(unittest.TestCase):
    def test_unknown_coverage_does_not_claim_full_market(self):
        chart = chart_builder.build_market_flow_chart(
            v1_market_data(configured_indices=[], configured_names=[],
                           configured_index_coverage="unknown"))
        # 旧 v1 只有腾讯报价日期，没有资金 asof：标题必须标明"报价日"
        self.assertEqual(chart["title"], "指定指数资金合计（报价日 20261106）")
        self.assertEqual(chart["date_source"], "tencent_quote")
        self.assertEqual(chart["flow_asof"], "unknown")
        self.assertEqual(chart["total_scope"], "configured_indices")
        self.assertEqual(chart["full_market_coverage"], "unknown")


if __name__ == "__main__":
    unittest.main()
