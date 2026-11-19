# -*- coding: utf-8 -*-
"""S3-6 Commit C：旧 Mock 缓存守卫 / P1-A 并发与限流。

这些用例直接走生产 `_sector_cached_get → _cached_get`，不 mock 这两个函数；
只替换上游 Provider（网络边界）和交易状态。所有缓存写入临时目录。
"""
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import data_service as d
import routes
from flask import Flask
from services.data.base import ProviderResult
try:                                    # `python -m unittest tests.x`
    from tests import offline_guard
except ImportError:                     # `unittest discover -s tests`
    import offline_guard


def mock_rows():
    return [{"name": "银行", "change": 1.25, "flow": 2.5, "is_mock": True}]


def real_rows(n=3):
    return [{"name": "银行%d" % i, "change": 1.0 + i, "flow": 2.0 + i}
            for i in range(n)]


def failed():
    return ProviderResult(data=None, source="eastmoney", status="failed",
                          error={"type": "ProviderNetworkError", "message": "down"})


def empty():
    return ProviderResult(data=None, source="eastmoney", status="empty",
                          error={"type": "ProviderEmpty", "message": "no rows"})


def success(rows=None):
    rows = real_rows() if rows is None else rows
    return ProviderResult(data=rows, source="eastmoney", status="success",
                          asof="2026-11-13", fetched_at=1763000000.0)


class MockGuardTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._cache = d._CACHE_FILE
        self._status = d._market_status
        self._last = dict(d._LAST_SUCCESS)
        d._CACHE_FILE = os.path.join(self.tmp.name, "cache.json")
        d._IN_MEMORY_CACHE.clear()
        d._LAST_SUCCESS.clear()
        d._LEGACY_MIGRATION_AT.clear()
        d._MOCK_REPAIR_LAST.clear()
        d._MOCK_REPAIR_RESULT.clear()
        with d._MOCK_REPAIR_LOCK:
            d._MOCK_REPAIR_INFLIGHT.clear()
        with d._CACHE_LOCK:
            d._IN_FLIGHT.clear()
        d._market_status = lambda: ("交易中", True)
        # 禁止孤儿 SWR 线程在 mock 撤销后真的打上游（见 tests/offline_guard.py）
        self._net = offline_guard.install(self)

    def tearDown(self):
        # 先等后台 SWR 线程收尾（它们可能在 mock 撤销后仍持有本次请求的 fetcher）
        d.wait_background(2.0)
        d._CACHE_FILE = self._cache
        d._market_status = self._status
        d._IN_MEMORY_CACHE.clear()
        d._LAST_SUCCESS.clear()
        d._LAST_SUCCESS.update(self._last)
        d._LEGACY_MIGRATION_AT.clear()
        d._MOCK_REPAIR_LAST.clear()
        d._MOCK_REPAIR_RESULT.clear()
        with d._MOCK_REPAIR_LOCK:
            d._MOCK_REPAIR_INFLIGHT.clear()
        with d._CACHE_LOCK:
            d._IN_FLIGHT.clear()
        self.tmp.cleanup()

    def put_cache(self, key, rows, fetched_at=None):
        ts = time.time() - 120 if fetched_at is None else fetched_at
        d._cache_update(key, rows, ts)
        return ts

    def put_memory(self, key, rows, age=0):
        d._IN_MEMORY_CACHE[key] = {"data": rows, "time": time.time() - age}

    def put_trusted_memory(self, key, rows, age=0):
        # 模拟成功 Provider 写入的内存版本（含 verified/hash）
        d._IN_MEMORY_CACHE[key] = d._memory_entry(rows, time.time() - age)

    def put_trusted_mock_cache(self, key="sector_flow"):
        rows = mock_rows()
        ts = self.put_cache(key, rows)
        d._cache_update(key, rows, ts, meta={
            "schema": d._META_SCHEMA, "data_hash": d._fingerprint(rows),
            "fetched_at": ts, "is_mock": True, "completeness": "complete",
            "rows": len(rows), "total": len(rows),
        })
        return rows

    def call(self, key="sector_flow", mode="flow"):
        trace = {}
        out = d._sector_cached_get(key, mode, 60, trace=trace)
        return out, trace

    def cache_bytes(self):
        if not os.path.exists(d._CACHE_FILE):
            return None
        with open(d._CACHE_FILE, "rb") as f:
            return f.read()


class SingleRequestGuard(MockGuardTestBase):
    def test_memory_mock_rejected_without_upstream(self):
        self.put_memory("sector_flow", mock_rows())
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()) as p:
            out, trace = self.call()
        self.assertIsNone(out)
        self.assertEqual(p.call_count, 1)       # 预检发现污染 → 只做一次强制恢复
        self.assertTrue(trace.get("mock_rejected"))
        self.assertEqual(trace.get("served"), "none")
        meta = d.data_meta("sector_flow", served_from=trace.get("served"), trace=trace, data=out)
        self.assertEqual(meta["fetch_status"], "failed")   # leader 确实打过上游

    def test_file_mock_rejected_and_file_unchanged_on_failure(self):
        self.put_cache("sector_flow", mock_rows())
        before = self.cache_bytes()
        before_mtime = os.stat(d._CACHE_FILE).st_mtime_ns
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()):
            out, trace = self.call()
        self.assertIsNone(out)
        self.assertTrue(trace.get("mock_rejected"))
        self.assertEqual(self.cache_bytes(), before)
        self.assertEqual(os.stat(d._CACHE_FILE).st_mtime_ns, before_mtime)

    def test_legacy_raw_mock_is_rejected(self):
        # 升级前可能只有裸 list，没有信封和元数据
        with open(d._CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"sector_flow": mock_rows()}, f, ensure_ascii=False)
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()) as p:
            out, trace = self.call()
        self.assertIsNone(out)
        self.assertEqual(p.call_count, 1)
        self.assertTrue(trace.get("mock_rejected"))

    def test_legitimate_old_cache_without_is_mock_is_not_rejected(self):
        rows = real_rows()
        self.put_memory("sector_flow", rows)
        with mock.patch.object(d, "_sector_provider_result") as p:
            out, trace = self.call()
        self.assertEqual(out, rows)
        self.assertEqual(p.call_count, 0)      # 合法缓存，不发上游

    def test_no_cache_upstream_failure_reports_failed(self):
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()) as p:
            out, trace = self.call()
        self.assertIsNone(out)
        self.assertEqual(p.call_count, 1)
        meta = d.data_meta("sector_flow", served_from=trace.get("served"), trace=trace, data=out)
        self.assertEqual(meta["fetch_status"], "failed")

    def test_legacy_real_old_cache_failure_returns_old_data(self):
        old = real_rows()
        with open(d._CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"sector_flow": old}, f, ensure_ascii=False)
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()) as p:
            out, trace = self.call()
        self.assertEqual(out, old)
        self.assertEqual(p.call_count, 1)
        self.assertFalse(trace.get("mock_rejected"))

    def test_closed_market_file_mock_rejected(self):
        d._market_status = lambda: ("休市", False)
        self.put_cache("sector_flow", mock_rows())
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()) as p:
            out, trace = self.call()
        self.assertIsNone(out)
        self.assertEqual(p.call_count, 1)
        self.assertTrue(trace.get("mock_rejected"))

    def test_stale_real_memory_uses_swr_not_guard(self):
        old = real_rows()
        self.put_memory("sector_flow", old, age=3600)
        with mock.patch.object(d, "_sector_provider_result") as p, \
             mock.patch.object(d, "_spawn_refresh") as swr:
            out, trace = self.call()
        self.assertEqual(out, old)
        self.assertEqual(p.call_count, 0)
        self.assertEqual(swr.call_count, 1)
        self.assertFalse(trace.get("mock_rejected"))

    def test_meta_mock_with_matching_data_is_rejected(self):
        rows = mock_rows()
        ts = self.put_cache("sector_flow", rows)
        d._cache_update("sector_flow", rows, ts, meta={
            "schema": d._META_SCHEMA, "data_hash": d._fingerprint(rows),
            "fetched_at": ts, "is_mock": True, "completeness": "complete",
            "rows": 1, "total": 1,
        })
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()):
            out, trace = self.call()
        self.assertIsNone(out)
        self.assertTrue(trace.get("mock_rejected"))

    def test_meta_mock_with_wrong_hash_does_not_kill_new_real_data(self):
        real = real_rows()
        ts = self.put_cache("sector_flow", real)
        # 旧 meta 声称 mock，但 hash 对不上这份真实数据 → 不能误杀
        d._cache_update("sector_flow", real, ts, meta={
            "schema": d._META_SCHEMA, "data_hash": "deadbeef",
            "fetched_at": ts, "is_mock": True, "completeness": "complete",
            "rows": len(real), "total": len(real),
        })
        with mock.patch.object(d, "_sector_provider_result", return_value=success()) as p:
            out, trace = self.call()
        self.assertEqual(out, real_rows())
        self.assertFalse(trace.get("mock_rejected"))
        self.assertEqual(p.call_count, 1)      # 元数据失配触发既有安全刷新，不是 Mock 误杀

    def test_swr_is_not_started_for_stale_memory_mock(self):
        self.put_memory("sector_flow", mock_rows(), age=3600)
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()) as p, \
             mock.patch.object(d, "_spawn_refresh") as swr:
            out, trace = self.call()
        self.assertIsNone(out)
        self.assertEqual(p.call_count, 1)
        self.assertEqual(swr.call_count, 0)    # 不走 SWR，避免后台与同步恢复同时打上游

    def test_F1_rejected_trusted_mock_meta_has_no_rows(self):
        self.put_trusted_mock_cache()
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()):
            out, trace = self.call()
        self.assertIsNone(out)
        meta = d.data_meta("sector_flow", served_from=trace.get("served"),
                           trace=trace, data=out)
        self.assertIsNone(meta["rows"])
        self.assertIsNone(meta["total"])
        self.assertEqual(meta["completeness"], "unknown")
        self.assertEqual(meta["freshness"], "unknown")
        self.assertFalse(meta["is_mock"])
        self.assertEqual(meta["fetch_status"], "failed")
        self.assertIsNone(meta["fetched_at"])
        self.assertEqual(meta["asof"], "unknown")

    def test_F2_file_mock_provider_failed_leader_status(self):
        self.put_cache("sector_flow", mock_rows())
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()) as p:
            out, trace = self.call()
        self.assertIsNone(out)
        self.assertEqual(p.call_count, 1)
        self.assertTrue(trace.get("fetch_failed"))
        self.assertFalse(trace.get("fetch_not_attempted"))
        meta = d.data_meta("sector_flow", served_from=trace.get("served"),
                           trace=trace, data=out)
        self.assertEqual(meta["fetch_status"], "failed")

    def test_F3_file_mock_provider_empty_leader_status(self):
        self.put_cache("sector_flow", mock_rows())
        with mock.patch.object(d, "_sector_provider_result", return_value=empty()) as p:
            out, trace = self.call()
        self.assertIsNone(out)
        self.assertEqual(p.call_count, 1)
        self.assertTrue(trace.get("fetch_empty"))
        self.assertFalse(trace.get("fetch_not_attempted"))
        meta = d.data_meta("sector_flow", served_from=trace.get("served"),
                           trace=trace, data=out)
        self.assertEqual(meta["fetch_status"], "empty")

    def test_F8_cooldown_then_retry_does_not_share_status(self):
        self.put_cache("sector_flow", mock_rows())
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()) as p:
            first, t1 = self.call()
            second, t2 = self.call()
            d._MOCK_REPAIR_LAST["sector_flow"] -= d._MOCK_REPAIR_COOLDOWN + 1
            third, t3 = self.call()
        self.assertIsNone(first)
        self.assertIsNone(second)
        self.assertIsNone(third)
        self.assertEqual(p.call_count, 2)
        self.assertTrue(t1.get("fetch_failed"))
        self.assertTrue(t2.get("fetch_not_attempted"))
        self.assertTrue(t3.get("fetch_failed"))
        self.assertFalse(t3.get("fetch_not_attempted"))

    def test_F5_success_then_memory_hit_is_not_attempted(self):
        self.put_memory("sector_flow", mock_rows())
        with mock.patch.object(d, "_sector_provider_result", return_value=success()) as p:
            first, t1 = self.call()
            second, t2 = self.call()
        self.assertEqual(p.call_count, 1)
        self.assertEqual(t1.get("served"), "network")
        self.assertEqual(t2.get("served"), "memory")
        m1 = d.data_meta("sector_flow", served_from=t1.get("served"), trace=t1, data=first)
        m2 = d.data_meta("sector_flow", served_from=t2.get("served"), trace=t2, data=second)
        self.assertEqual(m1["fetch_status"], "success")
        self.assertEqual(m2["fetch_status"], "not_attempted")
        self.assertFalse(m2["is_mock"])

    def test_successful_repair_write_failure_then_second_request_uses_real_memory(self):
        """P1 r2：磁盘 Mock + 恢复成功但落盘失败；第二次必须读真实内存，不碰文件。"""
        self.put_cache("sector_flow", mock_rows())
        before = self.cache_bytes()
        before_mtime = os.stat(d._CACHE_FILE).st_mtime_ns
        with mock.patch.object(d, "_sector_provider_result", return_value=success()) as p, \
                mock.patch.object(d, "_cache_update", return_value=False):
            first, t1 = self.call()
            second, t2 = self.call()
        self.assertEqual(len(first), 3)
        self.assertEqual(len(second), 3)
        self.assertEqual(p.call_count, 1, "第二次不得重新打上游")
        self.assertEqual(self.cache_bytes(), before)
        self.assertEqual(os.stat(d._CACHE_FILE).st_mtime_ns, before_mtime)
        self.assertTrue(t1.get("persisted") is False)
        self.assertEqual(t2.get("served"), "memory")
        self.assertTrue(t2.get("verified_memory"))
        self.assertTrue(t2.get("fetch_not_attempted"))
        meta = d.data_meta("sector_flow", served_from=t2.get("served"), trace=t2, data=second)
        self.assertEqual(meta["fetch_status"], "not_attempted")
        self.assertEqual(meta["rows"], 3)
        self.assertFalse(meta["is_mock"])

    def test_mock_file_with_newer_real_memory_not_rejected(self):
        """P1 r2：内存已有可信真实数据时，旧文件 Mock 不能反向屏蔽它。"""
        self.put_cache("sector_flow", mock_rows())
        self.put_trusted_memory("sector_flow", real_rows(), age=1)
        before = self.cache_bytes()
        before_mtime = os.stat(d._CACHE_FILE).st_mtime_ns
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()) as p:
            out, trace = self.call()
        self.assertEqual(len(out), 3)
        self.assertEqual(p.call_count, 0, "已验证内存命中不得打上游")
        self.assertEqual(trace.get("served"), "memory")
        self.assertTrue(trace.get("verified_memory"))
        self.assertEqual(self.cache_bytes(), before)
        self.assertEqual(os.stat(d._CACHE_FILE).st_mtime_ns, before_mtime)

    def test_successful_repair_writes_real_data_and_stops_calling(self):
        self.put_memory("sector_flow", mock_rows(), age=3600)
        self.put_cache("sector_flow", mock_rows())
        with mock.patch.object(d, "_sector_provider_result", return_value=success()) as p:
            out, trace = self.call()
            self.assertEqual(out, real_rows())
            self.assertEqual(p.call_count, 1)
            out2, trace2 = self.call()
        self.assertEqual(out2, real_rows())
        self.assertEqual(p.call_count, 1)      # 真实数据已写回，后续命中缓存
        self.assertFalse(trace2.get("mock_rejected"))


class SectorApiGuard(MockGuardTestBase):
    def setUp(self):
        super().setUp()
        self.app = Flask(__name__)
        self.app.register_blueprint(routes.bp)
        self.client = self.app.test_client()

    def test_sector_valuation_mock_rejected_headers_and_no_data(self):
        self.put_memory("sector_valuation", mock_rows())
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()) as p:
            r = self.client.get("/api/sector-valuation")
        body = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(body["code"], 500)
        self.assertNotIn("data", body)
        self.assertEqual(r.headers.get("X-Data-Fetch-Status"), "failed")
        self.assertEqual(r.headers.get("X-Data-Served-From"), "none")
        self.assertEqual(p.call_count, 1)

    def test_F7_rejected_trusted_mock_headers_no_complete_rows(self):
        self.put_trusted_mock_cache("sector_valuation")
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()) as p:
            r = self.client.get("/api/sector-valuation")
        body = r.get_json()
        self.assertEqual(p.call_count, 1)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(body["code"], 500)
        self.assertNotIn("data", body)
        self.assertEqual(r.headers.get("X-Data-Fetch-Status"), "failed")
        self.assertEqual(r.headers.get("X-Data-Rows"), "unknown")
        self.assertEqual(r.headers.get("X-Data-Total"), "unknown")
        self.assertEqual(r.headers.get("X-Data-Completeness"), "unknown")
        self.assertNotEqual(r.headers.get("X-Data-Freshness"), "fresh")
        self.assertEqual(r.headers.get("X-Data-Fetched-At"), "unknown")
        self.assertEqual(r.headers.get("X-Data-AsOf"), "unknown")


class ExpiredVerifiedMemory(MockGuardTestBase):
    """r3：已验证真实内存也必须遵守 TTL；过期后受控刷新/合并，不返回旧 Mock。"""

    def test_T1_fresh_verified_memory_with_mock_file_uses_memory(self):
        self.put_cache("sector_flow", mock_rows())
        self.put_trusted_memory("sector_flow", real_rows(), age=1)
        before = self.cache_bytes()
        before_mtime = os.stat(d._CACHE_FILE).st_mtime_ns
        with mock.patch.object(d, "_sector_provider_result", return_value=success()) as p:
            out, trace = self.call()
        self.assertEqual(len(out), 3)
        self.assertEqual(p.call_count, 0)
        self.assertEqual(trace.get("served"), "memory")
        self.assertFalse(trace.get("stale"))
        self.assertEqual(self.cache_bytes(), before)
        self.assertEqual(os.stat(d._CACHE_FILE).st_mtime_ns, before_mtime)

    def test_T2_expired_verified_memory_triggers_refresh(self):
        self.put_cache("sector_flow", mock_rows())
        self.put_trusted_memory("sector_flow", real_rows(), age=3600)
        with mock.patch.object(d, "_sector_provider_result", return_value=success()) as p:
            out, trace = self.call()
        self.assertEqual(p.call_count, 1, "过期后必须至少触发一次真实刷新")
        self.assertEqual(len(out), 3)
        self.assertEqual(trace.get("served"), "network")
        meta = d.data_meta("sector_flow", served_from=trace.get("served"),
                           trace=trace, data=out)
        self.assertEqual(meta["fetch_status"], "success")
        self.assertFalse(meta["is_mock"])

    def test_T3_expired_verified_memory_failure_falls_back_stale_not_mock(self):
        self.put_cache("sector_flow", mock_rows())
        self.put_trusted_memory("sector_flow", real_rows(), age=3600)
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()) as p:
            first, t1 = self.call()
            second, t2 = self.call()
            # 冷却不是永久熔断：冷却过期后允许重新尝试一次。
            d._MOCK_REPAIR_LAST["sector_flow"] -= d._MOCK_REPAIR_COOLDOWN + 1
            third, t3 = self.call()
        self.assertEqual(p.call_count, 2)
        self.assertEqual(len(first), 3)
        self.assertEqual(len(second), 3)
        self.assertEqual(len(third), 3)
        self.assertTrue(t3.get("stale"))
        m1 = d.data_meta("sector_flow", served_from=t1.get("served"), trace=t1, data=first)
        m2 = d.data_meta("sector_flow", served_from=t2.get("served"), trace=t2, data=second)
        self.assertEqual(m1["fetch_status"], "failed")
        self.assertEqual(m1["freshness"], "stale")
        self.assertEqual(m2["fetch_status"], "not_attempted")
        self.assertEqual(m2["freshness"], "stale")
        self.assertFalse(m1["is_mock"])
        self.assertFalse(m2["is_mock"])

    def test_F4_expired_real_memory_provider_empty_marks_empty_stale(self):
        self.put_cache("sector_flow", mock_rows())
        self.put_trusted_memory("sector_flow", real_rows(), age=3600)
        with mock.patch.object(d, "_sector_provider_result", return_value=empty()) as p:
            out, trace = self.call()
        self.assertEqual(p.call_count, 1)
        self.assertEqual(len(out), 3)
        self.assertTrue(trace.get("fetch_empty"))
        self.assertTrue(trace.get("stale"))
        meta = d.data_meta("sector_flow", served_from=trace.get("served"),
                           trace=trace, data=out)
        self.assertEqual(meta["fetch_status"], "empty")
        self.assertEqual(meta["freshness"], "stale")
        self.assertFalse(meta["is_mock"])

    def test_T4_expired_verified_memory_8_waiters_single_flight(self):
        self.put_cache("sector_flow", mock_rows())
        self.put_trusted_memory("sector_flow", real_rows(), age=3600)
        n = 8
        barrier = threading.Barrier(n)
        started = threading.Event()
        release = threading.Event()
        results, errors = [], []

        def provider(*args, **kwargs):
            started.set()
            release.wait(5)
            return success()

        def worker():
            try:
                barrier.wait(5)
                trace = {}
                out = d._sector_cached_get("sector_flow", "flow", 60, trace=trace)
                results.append((out, trace))
            except Exception as e:     # pragma: no cover
                errors.append(e)

        with mock.patch.object(d, "_sector_provider_result", side_effect=provider) as p:
            threads = [threading.Thread(target=worker) for _ in range(n)]
            for t in threads:
                t.start()
            self.assertTrue(started.wait(5))
            time.sleep(0.35)
            release.set()
            for t in threads:
                t.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), n)
        self.assertEqual(p.call_count, 1, "过期内存 8 并发只允许 1 次上游")
        self.assertTrue(all(out is not None and len(out) == 3 for out, _ in results))
        leaders = [(out, t) for out, t in results if t.get("served") == "network"]
        followers = [(out, t) for out, t in results if t.get("served") == "memory"]
        self.assertEqual(len(leaders), 1)
        self.assertEqual(len(followers), 7)
        for out, t in followers:
            self.assertTrue(t.get("fetch_not_attempted"))
            meta = d.data_meta("sector_flow", served_from=t.get("served"), trace=t, data=out)
            self.assertEqual(meta["fetch_status"], "not_attempted")
            self.assertFalse(meta["is_mock"])

    def test_T5_expired_after_write_failure_can_refresh_again(self):
        self.put_cache("sector_flow", mock_rows())
        self.put_trusted_memory("sector_flow", real_rows(), age=3600)
        before = self.cache_bytes()
        before_mtime = os.stat(d._CACHE_FILE).st_mtime_ns
        with mock.patch.object(d, "_sector_provider_result", return_value=success()) as p, \
                mock.patch.object(d, "_cache_update", return_value=False):
            first, _ = self.call()
            mem = d._IN_MEMORY_CACHE["sector_flow"]
            mem["time"] = time.time() - 3600       # 模拟 TTL 再次过期
            d._MOCK_REPAIR_LAST["sector_flow"] = 0  # 冷却已过，允许下一次刷新
            second, t2 = self.call()
        self.assertEqual(p.call_count, 2)
        self.assertEqual(len(first), 3)
        self.assertEqual(len(second), 3)
        self.assertEqual(t2.get("served"), "network")
        self.assertEqual(self.cache_bytes(), before)
        self.assertEqual(os.stat(d._CACHE_FILE).st_mtime_ns, before_mtime)

    def test_T6_closed_market_and_key_isolation(self):
        # 休市：过期真实内存 + 旧 Mock 文件，按定格快照返回真实内存，不刷新。
        d._market_status = lambda: ("休市", False)
        self.put_cache("sector_flow", mock_rows())
        self.put_trusted_memory("sector_flow", real_rows(), age=3600)
        with mock.patch.object(d, "_sector_provider_result", return_value=success()) as p:
            out, trace = self.call()
        self.assertEqual(p.call_count, 0)
        self.assertEqual(len(out), 3)
        self.assertTrue(trace.get("stale"))

        # 不同 key：flow 过期刷新失败的冷却不能影响 valuation 的新鲜真实内存。
        d._market_status = lambda: ("交易中", True)
        self.put_cache("sector_valuation", mock_rows())
        self.put_trusted_memory("sector_valuation", real_rows(), age=1)
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()) as p:
            flow_out, flow_trace = self.call("sector_flow", "flow")
            val_out, val_trace = self.call("sector_valuation", "valuation")
        self.assertEqual(len(flow_out), 3)
        self.assertEqual(len(val_out), 3)
        self.assertEqual(p.call_count, 1)       # 只有 flow 过期需要尝试
        self.assertEqual(val_trace.get("served"), "memory")
        self.assertFalse(val_trace.get("stale"))


class ConcurrencyGuard(MockGuardTestBase):
    def _run_workers(self, n, key="sector_flow", mode="flow", release_after=0.35):
        barrier = threading.Barrier(n)
        started = threading.Event()
        release = threading.Event()
        results = []
        errors = []

        def provider(*args, **kwargs):
            started.set()
            release.wait(5)
            return failed()

        def worker():
            try:
                barrier.wait(5)
                trace = {}
                out = d._sector_cached_get(key, mode, 60, trace=trace)
                results.append((out, trace))
            except Exception as e:     # pragma: no cover - 失败时把异常带回主线程
                errors.append(e)

        with mock.patch.object(d, "_sector_provider_result", side_effect=provider) as p:
            threads = [threading.Thread(target=worker) for _ in range(n)]
            for t in threads:
                t.start()
            self.assertTrue(started.wait(5), "leader 未进入上游")
            time.sleep(release_after)
            release.set()
            for t in threads:
                t.join(5)
            return p.call_count, results, errors

    def test_F6_file_mock_8_concurrent_failed_statuses(self):
        self.put_cache("sector_flow", mock_rows())
        count, results, errors = self._run_workers(8)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        self.assertEqual(count, 1)
        statuses = [d.data_meta("sector_flow", served_from=t.get("served"),
                                trace=t, data=None)["fetch_status"]
                    for _, t in results]
        self.assertEqual(statuses.count("failed"), 1)
        self.assertEqual(statuses.count("not_attempted"), 7)
        self.assertTrue(all(out is None for out, _ in results),
                        "文件 Mock 拒绝失败: %r file=%s exists=%s raw=%r" % (
                            [(out is not None, t) for out, t in results],
                            d._CACHE_FILE, os.path.exists(d._CACHE_FILE),
                            open(d._CACHE_FILE, encoding="utf-8").read()[:300]
                            if os.path.exists(d._CACHE_FILE) else None))

    def test_successful_repair_8_waiters_request_local_status(self):
        """P2 r2：成功恢复仍只 1 次 Provider；7 个 waiter 本次请求记 not_attempted。"""
        self.put_memory("sector_flow", mock_rows())
        n = 8
        barrier = threading.Barrier(n)
        started = threading.Event()
        release = threading.Event()
        results, errors = [], []

        def provider(*args, **kwargs):
            started.set()
            release.wait(5)
            return success()

        def worker():
            try:
                barrier.wait(5)
                trace = {}
                out = d._sector_cached_get("sector_flow", "flow", 60, trace=trace)
                results.append((out, trace))
            except Exception as e:     # pragma: no cover
                errors.append(e)

        with mock.patch.object(d, "_sector_provider_result", side_effect=provider) as p:
            threads = [threading.Thread(target=worker) for _ in range(n)]
            for t in threads:
                t.start()
            self.assertTrue(started.wait(5), "leader 未进入上游")
            time.sleep(0.35)
            release.set()
            for t in threads:
                t.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), n)
        self.assertEqual(p.call_count, 1, "8 并发成功恢复只允许 1 次 Provider")
        leaders = [(out, t) for out, t in results if t.get("served") == "network"]
        followers = [(out, t) for out, t in results if t.get("served") == "memory"]
        self.assertEqual(len(leaders), 1)
        self.assertEqual(len(followers), 7)
        for out, trace in followers:
            self.assertFalse(trace.get("fetch_failed"))
            self.assertTrue(trace.get("fetch_not_attempted"))
            meta = d.data_meta("sector_flow", served_from=trace.get("served"),
                               trace=trace, data=out)
            self.assertEqual(meta["fetch_status"], "not_attempted")
            self.assertEqual(meta["rows"], 3)
            self.assertFalse(meta["is_mock"])
        for out, trace in leaders:
            meta = d.data_meta("sector_flow", served_from=trace.get("served"),
                               trace=trace, data=out)
            self.assertEqual(meta["fetch_status"], "success")
            self.assertEqual(meta["rows"], 3)

    def test_8_same_key_mock_fallback_concurrent(self):
        self.put_memory("sector_flow", mock_rows())
        count, results, errors = self._run_workers(8)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        self.assertEqual(count, 1, "8 并发同 key 只允许 1 次同步上游")
        self.assertTrue(all(out is None for out, _ in results),
                        "Mock 降级时不应有请求拿到数据: %r file=%s exists=%s mem=%r" % (
                            [(out is not None, trace) for out, trace in results],
                            d._CACHE_FILE, os.path.exists(d._CACHE_FILE),
                            {k: (v.get("verified"), v.get("time")) for k, v in
                             list(d._IN_MEMORY_CACHE.items())}))
        leader = [t for _, t in results if t.get("fetch_failed")]
        waiters = [t for _, t in results if not t.get("fetch_failed")]
        self.assertEqual(len(leader), 1)
        self.assertEqual(len(waiters), 7)
        statuses = [d.data_meta("sector_flow", served_from=t.get("served"), trace=t,
                                data=None)["fetch_status"] for _, t in results]
        self.assertEqual(statuses.count("failed"), 1)
        self.assertEqual(statuses.count("not_attempted"), 7)
        for t in waiters:
            self.assertFalse(t.get("fetch_failed"))

    def test_8_same_key_mock_cache_closed_market(self):
        d._market_status = lambda: ("休市", False)
        self.put_memory("sector_flow", mock_rows())
        count, results, errors = self._run_workers(8)
        self.assertEqual(errors, [])
        self.assertEqual(count, 1)
        self.assertTrue(all(out is None for out, _ in results))

    def test_multi_wave_failed_refresh_throttled(self):
        self.put_memory("sector_flow", mock_rows())
        with mock.patch.object(d, "_sector_provider_result", return_value=failed()) as p:
            self.call()
            self.assertEqual(p.call_count, 1)
            # 冷却期内再打几波：不得重新触发
            for _ in range(5):
                out, trace = self.call()
                self.assertIsNone(out)
                self.assertTrue(trace.get("mock_rejected") or trace.get("fetch_not_attempted"))
            self.assertEqual(p.call_count, 1)
            # 冷却结束后才允许一次新的 leader
            d._MOCK_REPAIR_LAST["sector_flow"] -= d._MOCK_REPAIR_COOLDOWN + 1
            self.call()
            self.assertEqual(p.call_count, 2)
            self.call()
            self.assertEqual(p.call_count, 2)

    def test_leader_failed_waiter_not_attempted_and_no_shared_result(self):
        self.put_memory("sector_flow", mock_rows())
        count, results, errors = self._run_workers(8)
        self.assertEqual(errors, [])
        self.assertEqual(count, 1)
        for out, trace in results:
            self.assertIsNone(out)
            self.assertNotIn("res", trace)     # trace 只能有协调事实，不能塞 ProviderResult
        waiters = [t for _, t in results if not t.get("fetch_failed")]
        self.assertTrue(waiters)
        for t in waiters:
            meta = d.data_meta("sector_flow", served_from=t.get("served"), trace=t, data=None)
            self.assertEqual(meta["fetch_status"], "not_attempted")

    def test_different_keys_independent(self):
        self.put_memory("sector_flow", mock_rows())
        self.put_memory("sector_valuation", mock_rows())
        barrier = threading.Barrier(2)
        started = threading.Event()
        release = threading.Event()
        counts = {"flow": 0, "valuation": 0}
        lock = threading.Lock()

        def provider(mode=None, **kwargs):
            with lock:
                counts[mode] = counts.get(mode, 0) + 1
            started.set()
            release.wait(5)
            return failed()

        def worker(key, mode):
            barrier.wait(5)
            d._sector_cached_get(key, mode, 60, trace={})

        with mock.patch.object(d, "_sector_provider_result", side_effect=provider):
            ts = [threading.Thread(target=worker, args=("sector_flow", "flow")),
                  threading.Thread(target=worker, args=("sector_valuation", "valuation"))]
            for t in ts:
                t.start()
            self.assertTrue(started.wait(5))
            time.sleep(0.2)
            release.set()
            for t in ts:
                t.join(5)
        self.assertEqual(counts, {"flow": 1, "valuation": 1})


if __name__ == "__main__":
    unittest.main()


# ==============================================================
#  S3-7A r2 / P1-B：schema=1 元数据 is_mock=True、行数据没有 Mock 标记
#
#  r1 的 _sector_file_meta_mock() 已能识别“元数据声明 Mock”，但 _repair_mock()
#  只用 _has_mock_rows(out) 检查返回的行；旧 v1 行没有 is_mock，Provider failed
#  时 _cached_get 的 file_fallback 就把这份 Mock 文件当真实数据返回了。
#  r2：Mock 触发原因一路带到恢复函数；元数据 Mock 触发的恢复禁止文件回退。
# ==============================================================


class LegacyMetaMockTestBase(MockGuardTestBase):
    def seed_legacy(self, key="sector_flow", rows=None, meta_mock=True,
                    fetched_at=None):
        """写旧 v1 数据 + schema=1 镜像元数据（不经过 v2 写入路径）。"""
        rows = real_rows() if rows is None else rows
        ts = time.time() - 30 if fetched_at is None else fetched_at
        meta = {
            "schema": 1,
            "cache_key": key,
            "mode": "flow",
            "source": "eastmoney_sector",
            "fetch_status": "success",
            "completeness": "complete",
            "rows": len(rows) if isinstance(rows, list) else None,
            "total": len(rows) if isinstance(rows, list) else None,
            "missing_pages": [],
            "missing": [],
            "notes": [],
            "duplicates": 0,
            "fetched_at": ts,
            "asof": "2026-11-17",
            "asof_source": "provider",
            "is_mock": bool(meta_mock),
            "data_hash": d._fingerprint(rows),
            "written_at": ts,
        }
        with open(d._CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({key: {"__data": rows, "fetched_at": ts},
                       d._META_NAMESPACE: {key: meta}}, f, ensure_ascii=False)
        return rows, ts

    def file_identity(self):
        with open(d._CACHE_FILE, "rb") as f:
            blob = f.read()
        return hashlib.sha256(blob).hexdigest(), os.stat(d._CACHE_FILE).st_mtime_ns

    def emit_evidence(self, label, out, trace, calls, before):
        after = self.file_identity()
        meta = d.data_meta("sector_flow", served_from=trace.get("served"),
                           trace=trace, data=out)
        rec = {
            "case": label,
            "returned_rows": (len(out) if isinstance(out, (list, dict))
                              else (0 if out is None else 1)),
            "served_from": trace.get("served"),
            "fetch_status": meta["fetch_status"],
            "provider_calls": calls,
            "mock_rejected": bool(trace.get("mock_rejected")),
            "file_sha256_before": before[0],
            "file_sha256_after": after[0],
            "file_unchanged": before == after,
            "file_mtime_ns_before": before[1],
            "file_mtime_ns_after": after[1],
        }
        print("EVIDENCE " + json.dumps(rec, ensure_ascii=False, sort_keys=True))
        return rec


class LegacyMetaMockRecovery(LegacyMetaMockTestBase):
    def test_T25_meta_mock_rows_unmarked_provider_failed_returns_none(self):
        self.seed_legacy(meta_mock=True)
        before = self.file_identity()
        with mock.patch.object(d, "_sector_provider_result",
                               return_value=failed()) as p:
            out, trace = self.call()
        rec = self.emit_evidence("T25", out, trace, p.call_count, before)
        self.assertIsNone(out, "元数据声明 Mock 的旧文件不得在恢复失败后返回")
        self.assertEqual(p.call_count, 1)
        self.assertTrue(trace.get("mock_rejected"))
        self.assertEqual(rec["served_from"], "none")
        self.assertEqual(rec["fetch_status"], "failed")
        self.assertTrue(rec["file_unchanged"], "恢复失败不得改写旧 Mock 文件")

    def test_T26_meta_mock_rows_unmarked_provider_empty_returns_none(self):
        self.seed_legacy(meta_mock=True)
        before = self.file_identity()
        with mock.patch.object(d, "_sector_provider_result",
                               return_value=empty()) as p:
            out, trace = self.call()
        rec = self.emit_evidence("T26", out, trace, p.call_count, before)
        self.assertIsNone(out, "Provider empty 时同样不得返回元数据 Mock 的旧文件")
        self.assertEqual(p.call_count, 1)
        self.assertTrue(trace.get("mock_rejected"))
        self.assertEqual(rec["served_from"], "none")
        self.assertEqual(rec["fetch_status"], "empty")
        self.assertTrue(rec["file_unchanged"])

    def test_T28a_real_memory_within_ttl_wins_over_meta_mock_file(self):
        self.seed_legacy(meta_mock=True)
        real = real_rows()
        self.put_trusted_memory("sector_flow", real, age=1)
        before = self.file_identity()
        with mock.patch.object(d, "_sector_provider_result",
                               return_value=failed()) as p:
            out, trace = self.call()
        rec = self.emit_evidence("T28a", out, trace, p.call_count, before)
        self.assertEqual(out, real)
        self.assertEqual(p.call_count, 0)
        self.assertEqual(rec["served_from"], "memory")
        self.assertEqual(rec["fetch_status"], "not_attempted")
        self.assertTrue(rec["file_unchanged"])

    def test_T28b_expired_real_memory_stale_fallback_not_file_mock(self):
        self.seed_legacy(meta_mock=True)
        real = real_rows()
        self.put_trusted_memory("sector_flow", real, age=3600)
        before = self.file_identity()
        with mock.patch.object(d, "_sector_provider_result",
                               return_value=failed()) as p:
            out, trace = self.call()
        rec = self.emit_evidence("T28b", out, trace, p.call_count, before)
        self.assertEqual(out, real, "过期真实内存可以 stale 降级，但不得返回旧 Mock")
        self.assertEqual(p.call_count, 1)
        self.assertEqual(rec["served_from"], "memory")
        self.assertEqual(rec["fetch_status"], "failed")
        self.assertTrue(trace.get("stale"))
        self.assertTrue(rec["file_unchanged"])

    def test_T29_meta_not_mock_cannot_override_row_mock(self):
        self.seed_legacy(meta_mock=False, rows=mock_rows())
        before = self.file_identity()
        with mock.patch.object(d, "_sector_provider_result",
                               return_value=failed()) as p:
            out, trace = self.call()
        rec = self.emit_evidence("T29", out, trace, p.call_count, before)
        self.assertIsNone(out, "meta.is_mock=False 不得覆盖行内 is_mock=True")
        self.assertEqual(p.call_count, 1)
        self.assertTrue(trace.get("mock_rejected"))
        self.assertEqual(rec["served_from"], "none")
        self.assertTrue(rec["file_unchanged"])


class LegacyMetaMockConcurrency(LegacyMetaMockTestBase):
    def test_T27_meta_mock_eight_concurrent_single_provider(self):
        self.seed_legacy(meta_mock=True)
        before = self.file_identity()
        n = 8
        barrier = threading.Barrier(n)
        started = threading.Event()
        release = threading.Event()
        results, errors = [], []

        def provider(*args, **kwargs):
            started.set()
            release.wait(5)
            return failed()

        def worker():
            try:
                barrier.wait(5)
                trace = {}
                out = d._sector_cached_get("sector_flow", "flow", 60, trace=trace)
                results.append((out, trace))
            except Exception as e:     # pragma: no cover - 失败时把异常带回主线程
                errors.append(e)

        with mock.patch.object(d, "_sector_provider_result",
                               side_effect=provider) as p:
            threads = [threading.Thread(target=worker) for _ in range(n)]
            for t in threads:
                t.start()
            self.assertTrue(started.wait(5), "leader 未进入上游")
            time.sleep(0.35)
            release.set()
            for t in threads:
                t.join(5)
            count = p.call_count
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        self.assertEqual(count, 1, "8 并发只允许一个 leader 调用 Provider")
        self.assertTrue(all(out is None for out, _ in results),
                        "旧元数据 Mock 不得被任何 follower 返回")
        leaders = [t for _, t in results if t.get("fetch_failed")]
        self.assertEqual(len(leaders), 1)
        for _, trace in results:
            meta = d.data_meta("sector_flow", served_from=trace.get("served"),
                               trace=trace, data=None)
            if trace.get("fetch_failed"):
                self.assertEqual(meta["fetch_status"], "failed")
            else:
                self.assertTrue(trace.get("fetch_not_attempted"))
                self.assertEqual(meta["fetch_status"], "not_attempted")
        print("EVIDENCE " + json.dumps({
            "case": "T27", "provider_calls": count,
            "returned_rows": sum(1 for out, _ in results if out is not None),
            "leaders": len(leaders), "followers": len(results) - len(leaders),
            "file_unchanged": before == self.file_identity(),
        }, ensure_ascii=False, sort_keys=True))
        self.assertTrue(before == self.file_identity(),
                        "旧 Mock 文件在恢复失败后必须原样保留")

    def test_T30_memory_mock_plus_file_meta_mock_provider_failed(self):
        """r3：内存行级 Mock 不能掩盖文件层可信元数据 Mock。"""
        self.put_memory("sector_flow", mock_rows(), age=1)
        self.seed_legacy(meta_mock=True)
        before = self.file_identity()
        with mock.patch.object(d, "_sector_provider_result",
                               return_value=failed()) as p:
            out, trace = self.call()
        rec = self.emit_evidence("T30", out, trace, p.call_count, before)
        self.assertIsNone(out, "内存 Mock + 文件元数据 Mock 时不得返回旧文件")
        self.assertEqual(p.call_count, 1)
        self.assertTrue(trace.get("mock_rejected"))
        self.assertEqual(rec["served_from"], "none")
        self.assertEqual(rec["fetch_status"], "failed")
        self.assertFalse(trace.get("fetch_not_attempted"))
        self.assertTrue(rec["file_unchanged"])

    def test_T31_memory_mock_plus_file_meta_mock_provider_empty(self):
        self.put_memory("sector_flow", mock_rows(), age=1)
        self.seed_legacy(meta_mock=True)
        before = self.file_identity()
        with mock.patch.object(d, "_sector_provider_result",
                               return_value=empty()) as p:
            out, trace = self.call()
        rec = self.emit_evidence("T31", out, trace, p.call_count, before)
        self.assertIsNone(out)
        self.assertEqual(p.call_count, 1)
        self.assertTrue(trace.get("mock_rejected"))
        self.assertEqual(rec["served_from"], "none")
        self.assertEqual(rec["fetch_status"], "empty")
        self.assertTrue(rec["file_unchanged"])

    def test_T33_memory_mock_with_legitimate_file_still_falls_back(self):
        """r3 R3：只有内存 Mock 时，合法真实文件缓存仍可安全降级。"""
        real = real_rows()
        self.put_memory("sector_flow", mock_rows(), age=1)
        self.seed_legacy(meta_mock=False, rows=real)
        before = self.file_identity()
        with mock.patch.object(d, "_sector_provider_result",
                               return_value=failed()) as p:
            out, trace = self.call()
        rec = self.emit_evidence("T33", out, trace, p.call_count, before)
        self.assertEqual(out, real, "合法文件缓存不得因内存 Mock 被误拒")
        self.assertEqual(p.call_count, 1)
        self.assertFalse(trace.get("mock_rejected"))
        self.assertEqual(rec["served_from"], "file_fallback")
        self.assertEqual(rec["fetch_status"], "failed")
        self.assertTrue(rec["file_unchanged"])

    def test_T34_memory_and_file_mock_then_provider_recovers(self):
        self.put_memory("sector_flow", mock_rows(), age=1)
        self.seed_legacy(meta_mock=True)
        before = self.file_identity()
        with mock.patch.object(d, "_sector_provider_result",
                               return_value=success()) as p:
            first, t1 = self.call()
            second, t2 = self.call()
        rec = self.emit_evidence("T34", first, t1, p.call_count, before)
        self.assertEqual(first, real_rows())
        self.assertEqual(second, real_rows())
        self.assertEqual(p.call_count, 1, "成功恢复只允许一个 leader")
        self.assertEqual(rec["served_from"], "network")
        self.assertEqual(rec["fetch_status"], "success")
        self.assertEqual(t2.get("served"), "memory")
        self.assertFalse(t2.get("mock_rejected"))
        self.assertNotEqual(before, self.file_identity(),
                            "成功恢复必须写入新的真实 v2 数据")
        entry = None
        with open(d._CACHE_FILE, encoding="utf-8") as f:
            entry = json.load(f)["sector_flow"]
        self.assertEqual(entry["v"], 2)
        self.assertFalse(entry["meta"]["is_mock"])

    def test_T32_memory_and_file_meta_mock_eight_concurrent(self):
        self.put_memory("sector_flow", mock_rows(), age=1)
        self.seed_legacy(meta_mock=True)
        before = self.file_identity()
        n = 8
        barrier = threading.Barrier(n)
        started = threading.Event()
        release = threading.Event()
        results, errors = [], []

        def provider(*args, **kwargs):
            started.set()
            release.wait(5)
            return failed()

        def worker():
            try:
                barrier.wait(5)
                trace = {}
                out = d._sector_cached_get("sector_flow", "flow", 60, trace=trace)
                results.append((out, trace))
            except Exception as e:     # pragma: no cover
                errors.append(e)

        with mock.patch.object(d, "_sector_provider_result",
                               side_effect=provider) as p:
            threads = [threading.Thread(target=worker) for _ in range(n)]
            for t in threads:
                t.start()
            self.assertTrue(started.wait(5), "leader 未进入上游")
            time.sleep(0.35)
            release.set()
            for t in threads:
                t.join(5)
            count = p.call_count
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        self.assertEqual(count, 1, "8 并发只允许一个 leader 调用 Provider")
        self.assertTrue(all(out is None for out, _ in results),
                        "内存与文件同时 Mock 时不得有请求返回旧文件")
        leaders = [t for _, t in results if t.get("fetch_failed")]
        followers = [t for _, t in results if not t.get("fetch_failed")]
        self.assertEqual(len(leaders), 1)
        self.assertEqual(len(followers), 7)
        for t in followers:
            self.assertTrue(t.get("fetch_not_attempted"))
            self.assertFalse(t.get("fetch_failed"))
        for _, t in results:
            self.assertTrue(t.get("mock_rejected"))
        print("EVIDENCE " + json.dumps({
            "case": "T32", "provider_calls": count,
            "returned_rows": sum(1 for out, _ in results if out is not None),
            "leaders": len(leaders), "followers": len(followers),
            "file_unchanged": before == self.file_identity(),
        }, ensure_ascii=False, sort_keys=True))
        self.assertTrue(before == self.file_identity())
