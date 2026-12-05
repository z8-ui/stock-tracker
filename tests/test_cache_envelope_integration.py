"""S3-7A 集成验收：Mock 守卫、元数据可信性、API 契约与请求状态（离线）。

X4  无元数据历史 Mock（raw）→ 行扫描拒绝
X5  v2 meta 非 Mock + 行内 Mock → 拒绝
X6  真实内存 + 旧 Mock 文件 + 超 TTL + 上游失败 → 返回 stale 真实内存
X7  v2 时间/来源/hash 不一致 → 不得 complete/fresh；hash 不匹配不返回值
X9  v2 list 经 API → 数组契约不变，Headers 提供时间/新鲜度
X13 envelope.source ≠ meta.source → 拒绝可信状态
X14 asof / asof_source 不一致 → 拒绝可信状态
X15 data_hash 被篡改 → 不把受损数据作为业务值返回
X16 未知版本缺 meta / meta=null → 不误判 raw、不返回、不被覆盖
X18 新写 v2 缺数据或抓取时间 → 拒绝写入
X19 Provider empty + 旧真实缓存 → fetch_status=empty，数据 stale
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
from services.data import cache_envelope as ce
from services.data.base import ProviderResult

TS = 1763000000.0


def rows(n=5, flow=2.5, change=1.0):
    return [{"code": "BK%04d" % i, "name": "板块%d" % i,
             "change": change, "flow": flow} for i in range(n)]


def sector_ok(data=None, total=None):
    data = rows() if data is None else data
    return ProviderResult(
        data=data, source="eastmoney_sector", status="success", asof="",
        extra={"total": len(data) if total is None else total,
               "completeness": "complete", "missing": [],
               "missing_pages": [], "duplicates": 0})


def v2_entry(key="sector_flow", data=None, ts=None, completeness="complete",
             total=None, source="eastmoney_sector"):
    data = rows() if data is None else data
    params = {"mode": "flow"} if key == "sector_flow" else {"mode": "valuation"}
    if total is None:
        total = len(data) if isinstance(data, list) else None
    return ce.build_entry(key, data, TS if ts is None else ts, source=source,
                          params=params,
                          meta={"completeness": completeness, "rows":
                                (len(data) if isinstance(data, list) else None),
                                "total": total, "asof": "2026-11-17",
                                "asof_source": "provider"})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_file = d._CACHE_FILE
        self._old_status = d._market_status
        d._CACHE_FILE = os.path.join(self.tmp.name, "_data_cache.json")
        d._market_status = lambda: ("交易中", True)
        d.clear_cache_readonly()
        self._clear()
        self._old_mock_state = (dict(d._MOCK_REPAIR_LAST), dict(d._MOCK_REPAIR_RESULT))
        d._MOCK_REPAIR_LAST.clear()
        d._MOCK_REPAIR_RESULT.clear()

    def tearDown(self):
        d._CACHE_FILE = self._old_file
        d._market_status = self._old_status
        d.clear_cache_readonly()
        self._clear()
        d._MOCK_REPAIR_LAST.clear()
        d._MOCK_REPAIR_LAST.update(self._old_mock_state[0])
        d._MOCK_REPAIR_RESULT.clear()
        d._MOCK_REPAIR_RESULT.update(self._old_mock_state[1])
        self.tmp.cleanup()

    def _clear(self):
        d._IN_MEMORY_CACHE.clear()
        d._LAST_SUCCESS.clear()
        d._LEGACY_MIGRATION_AT.clear()
        with d._CACHE_LOCK:
            d._IN_FLIGHT.clear()

    def read_cache(self):
        if not os.path.exists(d._CACHE_FILE):
            return {}
        with open(d._CACHE_FILE, encoding="utf-8") as fh:
            return json.load(fh)

    def write_cache(self, cache):
        with open(d._CACHE_FILE, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, ensure_ascii=False)

    def provider(self, result):
        return mock.patch.object(d, "_sector_provider_result", return_value=result)


class TestMockGuard(Base):
    def test_x4_raw_mock_rows_are_rejected(self):
        mock_rows = [{"code": "BK1", "name": "假板块", "change": 1.0,
                      "flow": 1.0, "is_mock": True}]
        self.write_cache({"sector_flow": mock_rows})     # 旧 raw，无任何元数据
        trace = {}
        with self.provider(ProviderResult(status="failed", error={"message": "x"})):
            out = d.get_sector_flow(trace=trace)
        self.assertIsNone(out, "无元数据的旧 Mock 不得进入响应")
        self.assertTrue(trace.get("mock_rejected"))
        self.assertEqual(self.read_cache()["sector_flow"], mock_rows, "旧文件不得被删除")

    def test_x5_meta_not_mock_but_rows_are_mock(self):
        entry = v2_entry()
        entry["__data"] = [{"code": "BK1", "name": "假板块", "change": 1.0,
                            "flow": 1.0, "is_mock": True}]
        entry["meta"]["rows"] = 1
        entry["meta"]["total"] = 1
        entry["meta"]["data_hash"] = ce.data_hash(entry["__data"])
        entry["meta"]["bind_hash"] = ce.bind_hash(
            "sector_flow", entry["params"], entry["meta"]["data_hash"],
            entry["fetched_at"], entry["source"])
        self.write_cache({"sector_flow": entry, "__data_meta__":
                          {"sector_flow": ce.build_mirror_v1(entry)}})
        trace = {}
        with self.provider(ProviderResult(status="failed")):
            out = d.get_sector_flow(trace=trace)
        self.assertIsNone(out, "meta.is_mock=false 不能覆盖行级 Mock")
        self.assertTrue(trace.get("mock_rejected"))

    def test_x6_verified_memory_survives_old_mock_file(self):
        real = rows(4, flow=3.0)
        mock_rows = [{"code": "BK1", "name": "假板块", "change": 1.0,
                      "flow": 1.0, "is_mock": True}]
        d._IN_MEMORY_CACHE["sector_flow"] = d._memory_entry(
            real, time.time() - 100, {"mode": "flow"})   # 已过期
        self.write_cache({"sector_flow": mock_rows})
        trace = {}
        with self.provider(ProviderResult(status="failed")):
            out = d.get_sector_flow(trace=trace)
        self.assertIsNotNone(out)
        self.assertFalse(any(r.get("is_mock") for r in out), "旧 Mock 不得覆盖真实内存")
        self.assertEqual([r["code"] for r in out], [r["code"] for r in real])
        self.assertTrue(trace.get("stale"), "过期内存必须标 stale")
        self.assertTrue(trace.get("fetch_failed"))


class TestMetaTrust(Base):
    def _degraded_meta(self, mutate):
        entry = v2_entry()
        mutate(entry)
        self.write_cache({"sector_flow": entry,
                          "__data_meta__": {"sector_flow": ce.build_mirror_v1(
                              v2_entry())}})     # 镜像仍是旧的可信版本（模拟漂移）
        trace = {}
        with self.provider(ProviderResult(status="failed")):
            out = d.get_sector_flow(trace=trace)
        meta = d.data_meta("sector_flow", served_from=trace.get("served"),
                           trace=trace, data=out)
        return out, meta

    def test_x13_source_mismatch_not_trusted(self):
        out, meta = self._degraded_meta(
            lambda e: e["meta"].__setitem__("source", "other_provider"))
        self.assertIsNotNone(out, "业务值完好，允许降级返回")
        self.assertEqual(meta["meta_status"], "mismatch")
        self.assertEqual(meta["completeness"], "unknown")
        self.assertNotEqual(meta["freshness"], "fresh")

    def test_x14_asof_mismatch_not_trusted(self):
        out, meta = self._degraded_meta(
            lambda e: e["meta"].__setitem__("asof", "2020-01-01"))
        self.assertIsNotNone(out)
        self.assertEqual(meta["meta_status"], "mismatch")
        self.assertEqual(meta["completeness"], "unknown")

    def test_x14_asof_source_mismatch_not_trusted(self):
        out, meta = self._degraded_meta(
            lambda e: e["meta"].__setitem__("asof_source", "derived"))
        self.assertIsNotNone(out)
        self.assertEqual(meta["meta_status"], "mismatch")

    def test_x7_fetched_at_mismatch_not_fresh(self):
        out, meta = self._degraded_meta(
            lambda e: e["meta"].__setitem__("fetched_at", TS + 60))
        self.assertIsNotNone(out)
        self.assertEqual(meta["meta_status"], "fetched_at")
        self.assertNotEqual(meta["freshness"], "fresh")
        self.assertEqual(meta["completeness"], "unknown")

    def test_x15_data_hash_mismatch_returns_no_value(self):
        entry = v2_entry()
        entry["__data"] = rows(3)
        self.write_cache({"sector_flow": entry,
                          "__data_meta__": {"sector_flow": ce.build_mirror_v1(v2_entry())}})
        trace = {}
        with self.provider(ProviderResult(status="failed")):
            out = d.get_sector_flow(trace=trace)
        self.assertIsNone(out, "data_hash 不匹配不得作为业务值返回")
        meta = d.data_meta("sector_flow", served_from=trace.get("served"),
                           trace=trace, data=out)
        self.assertEqual(meta["meta_status"], "mismatch")
        self.assertIn("meta:hash_mismatch", meta["missing"])

    def test_x16_unknown_versions_not_raw_and_preserved(self):
        for bad in ({"__data": rows(2), "v": 3},
                    {"__data": rows(2), "v": 2, "meta": None}):
            self.write_cache({"sector_flow": bad})
            trace = {}
            with self.provider(ProviderResult(status="failed")):
                out = d.get_sector_flow(trace=trace)
            self.assertIsNone(out, "未知/损坏信封不得按普通业务 dict 返回")
            self.assertEqual(self.read_cache()["sector_flow"], bad, "原条目必须保留")

        # 写别的 key 时也必须保留未知版本条目
        d._cache_update("sector_valuation", rows(3), time.time(),
                        meta={"source": "eastmoney_sector", "completeness": "unknown",
                              "rows": 3, "total": None})
        cache = self.read_cache()
        self.assertIn("sector_flow", cache)
        self.assertEqual(cache["sector_flow"]["v"], 2)
        self.assertIsNone(cache["sector_flow"]["meta"])
        self.assertIn("sector_valuation", cache)

    def test_x18_write_refused_without_data_or_time(self):
        meta = {"source": "eastmoney_sector", "completeness": "unknown"}
        self.assertFalse(d._cache_update("sector_flow", None, time.time(), meta=meta))
        self.assertFalse(d._cache_update("sector_flow", rows(2), None, meta=meta))
        self.assertFalse(os.path.exists(d._CACHE_FILE), "拒绝写入时不应留下文件")
        stats = d.cache_write_stats()
        self.assertGreaterEqual(stats["failed"], 2)
        self.assertIn("envelope:", stats["last_reason"])


class TestRequestStatusAndApi(Base):
    def test_x19_provider_empty_keeps_empty_status_with_stale_data(self):
        old = v2_entry(ts=time.time() - 120)
        self.write_cache({"sector_flow": old,
                          "__data_meta__": {"sector_flow": ce.build_mirror_v1(old)}})
        trace = {}
        with self.provider(ProviderResult(data=None, status="empty",
                                          error={"message": "klines 为空"})):
            out = d.get_sector_flow(trace=trace)
        self.assertIsNotNone(out, "上游 empty 时可以降级到旧真实缓存")
        self.assertTrue(trace.get("fetch_empty"))
        meta = d.data_meta("sector_flow", served_from=trace.get("served"),
                           trace=trace, data=out)
        self.assertEqual(meta["fetch_status"], "empty", "empty 不得被改写成 failed")
        self.assertEqual(meta["freshness"], "stale")
        self.assertEqual(meta["completeness"], "complete", "数据本身仍是旧的真实完整版本")

    def test_x9_v2_list_api_contract_unchanged(self):
        app = Flask(__name__)
        app.register_blueprint(routes.bp)
        client = app.test_client()
        with self.provider(sector_ok()):
            resp = client.get("/api/heatmap")
        body = resp.get_json()
        self.assertEqual(resp.status_code, 200)
        self.assertIsInstance(body["data"], list, "API 数组契约不得改成 {data,meta}")
        self.assertEqual(set(body), {"code", "data", "_market_status", "is_mock",
                                     "is_stale", "asof", "stale_reason"})
        self.assertEqual(resp.headers["X-Data-Completeness"], "complete")
        self.assertEqual(resp.headers["X-Data-Freshness"], "fresh")
        self.assertEqual(resp.headers["X-Data-Fetch-Status"], "success")
        self.assertEqual(resp.headers["X-Data-AsOf"], "unknown")
        entry = self.read_cache()["sector_flow"]
        self.assertEqual(entry["v"], 2, "落盘必须是 v2 信封")
        self.assertEqual(entry["params"], {"mode": "flow"})
        self.assertIsInstance(entry["__data"], list)
        self.assertEqual(ce.read_entry(entry, "sector_flow", {"mode": "flow"}).status,
                         ce.READ_OK_V2)


if __name__ == "__main__":
    unittest.main()
