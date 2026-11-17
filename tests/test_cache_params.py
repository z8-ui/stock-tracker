"""S3-7A Commit B：参数化缓存键与全路径隔离（X1/X2/X3/X20，离线）。

X1  旧未 scoped 资金流键：参数未知 → 不误用，miss + 刷新，旧键保留
X2  同股票 5/20 交替请求：内存/文件均不串，各自 scoped key
X3  同键不同参数：params 不匹配按 miss，等待者只拿到自己参数版本
X20 不同参数并发 + 真实文件写入：无跨参数污染、无 lost update
"""

import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import data_service as d
from services.data import cache_envelope as ce
from services.data import cache_keys as ck
from services.data.base import ProviderResult

CODE = "600519"


def flow_payload(days, marker=1.0):
    dates = ["2026-11-%02d" % (i + 1) for i in range(days)]
    return {
        "dates": dates,
        "flows": {
            "super_large": [marker + i for i in range(days)],
            "large": [marker + i + 0.1 for i in range(days)],
            "middle": [marker + i + 0.2 for i in range(days)],
            "small": [marker + i + 0.3 for i in range(days)],
        },
        "unit": "亿元",
        "is_mock": False,
    }


def result_for(days, marker=1.0, status="success", asof="2026-11-20"):
    return ProviderResult(data=flow_payload(days, marker), source="eastmoney_flow",
                          status=status, asof=asof)


class KeysUnit(unittest.TestCase):
    def test_scoped_key_and_params(self):
        key = ck.stockflow_hist_key(CODE, 5)
        self.assertEqual(key, "stockflow_hist_600519_d5")
        self.assertEqual(ck.params_for_key(key), {"code": CODE, "days": 5})
        self.assertEqual(ck.params_for_key("stockflow_hist_600519_d20"),
                         {"code": CODE, "days": 20})
        self.assertEqual(ck.family_of(key), "stockflow_hist_scoped")

    def test_legacy_key_has_unknown_params(self):
        self.assertTrue(ck.is_legacy_unscoped_stockflow("stockflow_hist_600519"))
        self.assertIsNone(ck.params_for_key("stockflow_hist_600519"),
                          "旧键参数未知：不能猜 5/20")
        self.assertFalse(ck.is_legacy_unscoped_stockflow("stockflow_hist_600519_d5"))

    def test_other_families(self):
        self.assertEqual(ck.params_for_key("market_flow"), {})
        self.assertEqual(ck.params_for_key("sector_flow"), {"mode": "flow"})
        self.assertEqual(ck.params_for_key("sector_valuation"), {"mode": "valuation"})
        self.assertEqual(ck.params_for_key("quote_600519"), {"code": "600519"})
        self.assertEqual(ck.params_for_key("fin_600519"), {"code": "600519"})
        self.assertEqual(ck.params_for_key("industry_pe_600519"), {"code": "600519"})

    def test_days_validation(self):
        for bad in (0, -1, 251, True, "x", None):
            with self.assertRaises(ValueError):
                ck.stockflow_hist_key(CODE, bad)

    def test_params_equal_is_type_strict(self):
        self.assertTrue(ck.params_equal({"days": 5}, {"days": 5}))
        self.assertFalse(ck.params_equal({"days": 5}, {"days": 5.0}))
        self.assertFalse(ck.params_equal({"days": 5}, {"days": True}))


class CacheTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_file = d._CACHE_FILE
        d._CACHE_FILE = os.path.join(self.tmp.name, "_data_cache.json")
        self._old_status = d._market_status
        d._market_status = lambda: ("交易中", True)
        self._clear()

    def tearDown(self):
        d._CACHE_FILE = self._old_file
        d._market_status = self._old_status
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

    def write_cache(self, cache):
        with open(d._CACHE_FILE, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, ensure_ascii=False)

    def seed_legacy(self, key, payload, fetched_at):
        self.write_cache({key: {"__data": payload, "fetched_at": fetched_at}})


class TestX1LegacyUnscoped(CacheTestBase):
    def test_legacy_key_is_not_reused_for_5_or_20(self):
        old_payload = flow_payload(20, marker=9.0)
        self.seed_legacy("stockflow_hist_600519", old_payload, time.time() - 30)
        calls = []

        def fake_call(name, **kwargs):
            calls.append(dict(kwargs))
            return result_for(kwargs["days"], marker=1.0)

        with mock.patch.object(d._providers, "call", side_effect=fake_call):
            out = d.get_stock_money_flow(CODE, days=5)

        self.assertEqual([c["days"] for c in calls], [5], "旧键参数未知，必须走一次真实抓取")
        self.assertEqual(len(out["dates"]), 5)
        cache = self.read_cache()
        self.assertEqual(cache["stockflow_hist_600519"]["__data"], old_payload,
                         "旧未 scoped 键必须原样保留")
        new_key = "stockflow_hist_600519_d5"
        self.assertIn(new_key, cache)
        entry = cache[new_key]
        self.assertEqual(entry["v"], 2)
        self.assertEqual(entry["params"], {"code": CODE, "days": 5})
        self.assertEqual(ce.read_entry(entry, new_key, {"code": CODE, "days": 5}).status,
                         ce.READ_OK_V2)
        self.assertNotIn("stockflow_hist_600519_d20", cache)

    def test_v2_for_legacy_unscoped_key_is_refused(self):
        d._cache_update("stockflow_hist_600519", flow_payload(20), time.time(),
                        meta={"source": "x", "completeness": "complete"})
        self.assertNotIn("stockflow_hist_600519", self.read_cache())
        self.assertGreaterEqual(d.cache_write_stats()["failed"], 1)


class TestX2AlternatingParams(CacheTestBase):
    def test_5_and_20_never_cross_in_memory_or_file(self):
        calls = []

        def fake_call(name, **kwargs):
            calls.append(kwargs["days"])
            return result_for(kwargs["days"], marker=1.0)

        with mock.patch.object(d._providers, "call", side_effect=fake_call):
            five_a = d.get_stock_money_flow(CODE, days=5)
            twenty = d.get_stock_money_flow(CODE, days=20)
            five_b = d.get_stock_money_flow(CODE, days=5)
            twenty_b = d.get_stock_money_flow(CODE, days=20)

        self.assertEqual(calls, [5, 20], "同参数在 TTL 内应命中各自内存条目")
        self.assertEqual(len(five_a["dates"]), 5)
        self.assertEqual(len(twenty["dates"]), 20)
        self.assertEqual(five_a["dates"], five_b["dates"])
        self.assertEqual(twenty["dates"], twenty_b["dates"])
        self.assertEqual(five_a["dates"][-1], "2026-11-05")
        self.assertEqual(twenty["dates"][-1], "2026-11-20")

        cache = self.read_cache()
        for days, key in ((5, "stockflow_hist_600519_d5"),
                          (20, "stockflow_hist_600519_d20")):
            entry = cache[key]
            self.assertEqual(entry["params"], {"code": CODE, "days": days})
            self.assertEqual(len(entry["__data"]["dates"]), days)

        # 内存层也按参数分开
        self.assertEqual(len(d._IN_MEMORY_CACHE["stockflow_hist_600519_d5"]["data"]["dates"]), 5)
        self.assertEqual(len(d._IN_MEMORY_CACHE["stockflow_hist_600519_d20"]["data"]["dates"]), 20)

    def test_memory_entry_with_wrong_params_is_dropped(self):
        key5 = "stockflow_hist_600519_d5"
        key20 = "stockflow_hist_600519_d20"
        # 模拟“手工拼键/旧进程”把 20 天结果塞进 d5 的内存条目
        d._IN_MEMORY_CACHE[key5] = d._memory_entry(
            flow_payload(20), time.time(),
            params=ck.params_for_key(key20))
        with mock.patch.object(d._providers, "call", side_effect=lambda n, **k: result_for(k["days"])):
            out = d.get_stock_money_flow(CODE, days=5)
        self.assertEqual(len(out["dates"]), 5, "参数不符的内存条目不得被 5 天请求命中")
        self.assertEqual(d._IN_MEMORY_CACHE[key5]["params"], {"code": CODE, "days": 5})
        self.assertEqual(len(d._IN_MEMORY_CACHE[key5]["data"]["dates"]), 5)

    def test_file_entry_with_mismatched_params_is_miss(self):
        key5 = "stockflow_hist_600519_d5"
        key20 = "stockflow_hist_600519_d20"
        wrong = ce.build_entry(key20, flow_payload(20), time.time(),
                               source="eastmoney_flow",
                               params={"code": CODE, "days": 20})
        self.write_cache({key5: wrong})            # 20 天信封被错误地放在 d5 键下
        calls = []
        with mock.patch.object(d._providers, "call",
                               side_effect=lambda n, **k: calls.append(k["days"]) or result_for(k["days"])):
            out = d.get_stock_money_flow(CODE, days=5)
        self.assertEqual(calls, [5], "params 不符必须 miss 并刷新")
        self.assertEqual(len(out["dates"]), 5)


class TestX3ConcurrentDifferentParams(CacheTestBase):
    def test_waiters_only_receive_their_own_params(self):
        """同键并发：等待者只接收自己 key 的 leader 结果（Event 同步，不用 sleep）。"""
        barrier = threading.Barrier(2)
        started = {5: threading.Event(), 20: threading.Event()}
        results = {}

        def fake_call(name, **kwargs):
            days = kwargs["days"]
            started[days].set()
            barrier.wait(2)          # 两个不同参数的 leader 必须能同时进上游
            return result_for(days, marker=float(days))

        def worker(days):
            results[days] = d.get_stock_money_flow(CODE, days=days)

        with mock.patch.object(d._providers, "call", side_effect=fake_call):
            threads = [threading.Thread(target=worker, args=(days,)) for days in (5, 20)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)

        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(len(results[5]["dates"]), 5)
        self.assertEqual(len(results[20]["dates"]), 20)
        self.assertEqual(results[5]["flows"]["large"][0], 5.1)
        self.assertEqual(results[20]["flows"]["large"][0], 20.1)

    def test_second_request_follows_leader_of_same_key(self):
        """同一 scoped key 的两个并发请求：只打一次上游，follower 拿到同一版本。"""
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def fake_call(name, **kwargs):
            calls.append(kwargs["days"])
            entered.set()
            release.wait(5)
            return result_for(kwargs["days"], marker=2.0)

        results = []

        def worker():
            results.append(d.get_stock_money_flow(CODE, days=5))

        with mock.patch.object(d._providers, "call", side_effect=fake_call):
            first = threading.Thread(target=worker)
            first.start()
            self.assertTrue(entered.wait(5))
            second = threading.Thread(target=worker)
            second.start()
            time.sleep(0.05)
            release.set()
            first.join(10)
            second.join(10)

        self.assertEqual(calls, [5], "同 key 并发不得触发请求风暴")
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["dates"], results[1]["dates"])


class TestX20ConcurrentFileWrites(CacheTestBase):
    def test_different_params_concurrent_writes_no_lost_update(self):
        barrier = threading.Barrier(2)
        results = {}

        def fake_call(name, **kwargs):
            days = kwargs["days"]
            barrier.wait(2)
            return result_for(days, marker=float(days) / 10.0)

        def worker(days):
            results[days] = d.get_stock_money_flow(CODE, days=days)

        for _round in range(3):
            d._IN_MEMORY_CACHE.clear()
            d._IN_FLIGHT.clear()
            with mock.patch.object(d._providers, "call", side_effect=fake_call):
                threads = [threading.Thread(target=worker, args=(days,)) for days in (5, 20)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(10)
            cache = self.read_cache()
            for days, key in ((5, "stockflow_hist_600519_d5"),
                              (20, "stockflow_hist_600519_d20")):
                self.assertIn(key, cache, "并发写丢了 key（lost update）")
                self.assertEqual(cache[key]["params"]["days"], days)
                self.assertEqual(len(cache[key]["__data"]["dates"]), days)
                self.assertEqual(cache[key]["meta"]["cache_key"], key)
            self.assertEqual(len(results[5]["dates"]), 5)
            self.assertEqual(len(results[20]["dates"]), 20)


if __name__ == "__main__":
    unittest.main()
