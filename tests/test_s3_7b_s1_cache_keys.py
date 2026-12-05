# -*- coding: utf-8 -*-
"""S3-7B S1：缓存键注册表、版本与 days 透传（离线）。

覆盖：
  K1 注册表构造/解析/版本
  K2 参数严格校验（多传/少传/非法 days/code）
  K3 schema=2 不落 key_version，注入后 7A 读取必须 fail closed（Z12）
  K4 生产代码路径统一走 build()，无遗留手拼键
  K5 旧接口语义不变（family_of / params_for_key / split / legacy）
  K6 /api/stock-flow days 默认 20、1–250、非法 400 且不调用 Provider
  X2/X3 同股票 5/20 在内存、文件、SWR、并发下不串
"""

import json
import os
import re
import tempfile
import threading
import time
import unittest
from unittest import mock

from flask import Flask

import data_service as d
import routes
from services.data import cache_envelope as ce
from services.data import cache_keys as ck
from services.data.base import ProviderResult

CODE = "600519"


def flow_payload(days, marker=1.0):
    return {
        "dates": ["2026-11-%02d" % (i + 1) for i in range(days)],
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


class RegistryContract(unittest.TestCase):
    """K1/K2/K3/K5：注册表是唯一身份来源，且不改变旧语义。"""

    def test_k1_all_specs_roundtrip_and_version_one(self):
        names = {spec.name for spec in ck.all_specs()}
        self.assertEqual(names, {
            "market_flow", "sector_flow", "sector_valuation",
            "stockflow_hist", "quote", "fin", "industry_pe",
            "stockflow_hist_legacy",
        })
        for spec in ck.all_specs():
            self.assertEqual(spec.version, ck.KEY_VERSION)
            self.assertEqual(spec.version, 1)

        cases = {
            "market_flow": ({}, "market_flow"),
            "sector_flow": ({}, "sector_flow"),
            "sector_valuation": ({}, "sector_valuation"),
            "quote": ({"code": CODE}, "quote_600519"),
            "fin": ({"code": CODE}, "fin_600519"),
            "industry_pe": ({"code": CODE}, "industry_pe_600519"),
            "stockflow_hist": ({"code": CODE, "days": 5},
                               "stockflow_hist_600519_d5"),
        }
        for name, (params, key) in cases.items():
            self.assertEqual(ck.build(name, **params), key)
            parsed = ck.parse(key)
            self.assertIsNotNone(parsed, key)
            self.assertEqual(parsed.name, name)
            self.assertEqual(parsed.version, 1)
            self.assertEqual(ck.key_version(key), 1)

        self.assertEqual(ck.parse("stockflow_hist_600519_d20").params,
                         {"code": CODE, "days": 20})
        self.assertEqual(ck.parse("sector_flow").params, {"mode": "flow"})
        self.assertEqual(ck.parse("sector_valuation").params,
                         {"mode": "valuation"})

    def test_k2_build_is_strict(self):
        with self.assertRaises(ValueError):
            ck.build("unknown_family")
        with self.assertRaises(ValueError):
            ck.build("stockflow_hist_legacy", code=CODE)
        with self.assertRaises(ValueError):
            ck.build("market_flow", code=CODE)
        with self.assertRaises(ValueError):
            ck.build("quote")                      # 少 code
        with self.assertRaises(ValueError):
            ck.build("quote", code=CODE, days=5)   # 多 days
        with self.assertRaises(ValueError):
            ck.build("stockflow_hist", code=CODE)  # 少 days
        with self.assertRaises(ValueError):
            ck.build("stockflow_hist", code=CODE, days=5, extra=1)

        for bad in (0, -1, 251, True, 5.0, "5.0", "+5", " 5", "5 ", "", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ck.build("stockflow_hist", code=CODE, days=bad)
        for bad_code in ("", None, "600 519", "600-519", "600/519"):
            with self.assertRaises(ValueError, msg=repr(bad_code)):
                ck.build("quote", code=bad_code)

        self.assertEqual(ck.build("stockflow_hist", code=CODE, days=1),
                         "stockflow_hist_600519_d1")
        self.assertEqual(ck.build("stockflow_hist", code=CODE, days=250),
                         "stockflow_hist_600519_d250")
        self.assertEqual(ck.build("stockflow_hist", code=CODE, days="5"),
                         "stockflow_hist_600519_d5")

    def test_k3_z12_schema2_has_no_key_version_and_injection_fails_closed(self):
        key = ck.build("stockflow_hist", code=CODE, days=5)
        params = {"code": CODE, "days": 5}
        entry = ce.build_entry(key, flow_payload(5), time.time(),
                               source="eastmoney_flow", params=params)
        self.assertEqual(entry["v"], 2)
        self.assertEqual(entry["meta"]["schema"], 2)
        self.assertNotIn("key_version", entry["meta"],
                         "S1 不得把 key_version 写进 schema=2 信封")
        self.assertEqual(ck.key_version(key), 1)

        ok = ce.read_entry(entry, key, params)
        self.assertEqual(ok.status, ce.READ_OK_V2)

        # 7A 的 meta additionalProperties=false：直接注入会被判 corrupt，
        # 这正是“schema=2 不写 key_version”的原因。
        injected = json.loads(json.dumps(entry))
        injected["meta"]["key_version"] = 1
        rejected = ce.read_entry(injected, key, params)
        self.assertEqual(rejected.status, ce.READ_CORRUPT_SHAPE)

    def test_k4_production_has_no_hand_built_keys(self):
        src = open(d.__file__, encoding="utf-8").read()
        for pattern in (r'f"quote_\{', r'f"fin_\{', r'f"industry_pe_\{'):
            self.assertIsNone(re.search(pattern, src),
                              "data_service 仍有手拼键：%s" % pattern)
        for expected in ('build("market_flow")', 'build("sector_flow")',
                         'build("sector_valuation")', 'build("quote"',
                         'build("fin"', 'build("industry_pe"',
                         'build("stockflow_hist"'):
            self.assertIn(expected, src)

    def test_k5_legacy_semantics_unchanged(self):
        self.assertEqual(ck.stockflow_hist_key(CODE, 5),
                         ck.build("stockflow_hist", code=CODE, days=5))
        self.assertTrue(ck.is_legacy_unscoped_stockflow("stockflow_hist_600519"))
        self.assertFalse(ck.is_legacy_unscoped_stockflow("stockflow_hist_600519_d5"))
        self.assertIsNone(ck.params_for_key("stockflow_hist_600519"))
        self.assertEqual(ck.params_for_key("market_flow"), {})
        self.assertEqual(ck.params_for_key("sector_flow"), {"mode": "flow"})
        self.assertEqual(ck.params_for_key("sector_valuation"),
                         {"mode": "valuation"})
        self.assertEqual(ck.params_for_key("quote_600519"), {"code": CODE})
        self.assertEqual(ck.params_for_key("nonsense"), {})
        self.assertEqual(ck.family_of("stockflow_hist_600519_d5"),
                         "stockflow_hist_scoped")
        self.assertEqual(ck.family_of("stockflow_hist_600519"),
                         "stockflow_hist_legacy")
        self.assertEqual(ck.family_of("unknown"), "")
        self.assertEqual(ck.split_stockflow_key("stockflow_hist_600519_d5"),
                         (CODE, 5, False))
        self.assertEqual(ck.split_stockflow_key("stockflow_hist_600519"),
                         (CODE, None, True))
        self.assertIsNone(ck.split_stockflow_key("quote_600519"))
        self.assertIsNone(ck.parse("stockflow_hist_600519_d"))
        self.assertIsNone(ck.parse("stockflow_hist_600519_d0x"))
        self.assertIsNone(ck.parse(""))
        self.assertIsNone(ck.parse(None))
        self.assertIsNone(ck.spec("nope"))
        self.assertEqual(ck.spec("stockflow_hist_600519_d5").name,
                         "stockflow_hist")
        self.assertFalse(ck.spec("stockflow_hist_legacy").buildable)
        self.assertTrue(ck.params_equal({"days": 5}, {"days": 5}))
        self.assertFalse(ck.params_equal({"days": 5}, {"days": 5.0}))
        self.assertFalse(ck.params_equal({"days": 5}, {"days": True}))


class ServiceHarness(unittest.TestCase):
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
        d._INDUSTRY_PE_LAST_DIAG = {}

    def read_cache(self):
        if not os.path.exists(d._CACHE_FILE):
            return {}
        with open(d._CACHE_FILE, encoding="utf-8") as fh:
            return json.load(fh)


class DaysRouteContract(ServiceHarness):
    """K6：HTTP 层 days 解析；非法值绝不进入 Provider。"""

    def _get(self, query):
        return self.client.get("/api/stock-flow?" + query)

    def test_k6_default_is_20(self):
        seen = {}

        def fake(code, days=20):
            seen.update(code=code, days=days)
            return flow_payload(days)

        with mock.patch.object(routes, "get_stock_money_flow", side_effect=fake):
            r = self._get("code=600519")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(seen, {"code": "600519", "days": 20})

    def test_k6_explicit_days_and_boundaries(self):
        seen = []

        def fake(code, days=20):
            seen.append(days)
            return flow_payload(days)

        with mock.patch.object(routes, "get_stock_money_flow", side_effect=fake):
            for days in ("5", "20", "1", "250"):
                r = self._get("code=600519&days=" + days)
                self.assertEqual(r.status_code, 200, days)
                self.assertEqual(r.get_json()["data"]["dates"].__len__(), int(days))
        self.assertEqual(seen, [5, 20, 1, 250])

    def test_k6_invalid_days_400_and_provider_not_called(self):
        bad = ("0", "251", "", "abc", "1.5", "true", "-5", "+5",
               "%205", "5%20", "0x5", "%EF%BC%95", "1e2", "NaN")
        for raw in bad:
            called = []

            def fake(code, days=20):
                called.append(days)
                return flow_payload(days)

            with mock.patch.object(routes, "get_stock_money_flow", side_effect=fake):
                r = self._get("code=600519&days=" + raw)
            self.assertEqual(r.status_code, 400, raw)
            body = r.get_json()
            self.assertEqual(body["code"], 400)
            self.assertIn("1-250", body["msg"])
            self.assertEqual(called, [], "非法 days 不得调用业务/Provider: %r" % raw)

    def test_k6_invalid_days_never_touches_provider_or_cache(self):
        with mock.patch.object(d._providers, "call") as call:
            r = self._get("code=600519&days=251")
        self.assertEqual(r.status_code, 400)
        call.assert_not_called()
        self.assertFalse(os.path.exists(d._CACHE_FILE), "非法参数不得写缓存")


class ProductionDaysPath(ServiceHarness):
    """走真实 get_stock_money_flow，只替换 Provider。"""

    def test_route_5_days_writes_only_d5(self):
        calls = []

        def fake_call(name, **kwargs):
            calls.append(kwargs)
            return result_for(kwargs["days"], marker=float(kwargs["days"]))

        with mock.patch.object(d._providers, "call", side_effect=fake_call):
            r = self.client.get("/api/stock-flow?code=600519&days=5")

        self.assertEqual(r.status_code, 200)
        self.assertEqual([c["days"] for c in calls], [5])
        cache = self.read_cache()
        self.assertIn("stockflow_hist_600519_d5", cache)
        self.assertNotIn("stockflow_hist_600519_d20", cache)
        self.assertNotIn("stockflow_hist_600519", cache)
        entry = cache["stockflow_hist_600519_d5"]
        self.assertEqual(entry["v"], 2)
        self.assertEqual(entry["params"], {"code": CODE, "days": 5})
        self.assertNotIn("key_version", entry["meta"])
        self.assertEqual(len(entry["__data"]["dates"]), 5)

    def test_default_and_explicit_days_are_distinct_identities(self):
        calls = []

        def fake_call(name, **kwargs):
            calls.append(kwargs["days"])
            return result_for(kwargs["days"], marker=float(kwargs["days"]))

        with mock.patch.object(d._providers, "call", side_effect=fake_call):
            a = d.get_stock_money_flow(CODE)            # 默认 20
            b = d.get_stock_money_flow(CODE, days=5)
            c = d.get_stock_money_flow(CODE, days="20")  # 同身份，应命内存

        self.assertEqual(calls, [20, 5])
        self.assertEqual(len(a["dates"]), 20)
        self.assertEqual(len(b["dates"]), 5)
        self.assertEqual(len(c["dates"]), 20)
        self.assertIn("stockflow_hist_600519_d20", d._IN_MEMORY_CACHE)
        self.assertIn("stockflow_hist_600519_d5", d._IN_MEMORY_CACHE)
        self.assertEqual(d._IN_MEMORY_CACHE["stockflow_hist_600519_d20"]
                         ["params"], {"code": CODE, "days": 20})
        self.assertEqual(d._IN_MEMORY_CACHE["stockflow_hist_600519_d5"]
                         ["params"], {"code": CODE, "days": 5})

        cache = self.read_cache()
        self.assertEqual(cache["stockflow_hist_600519_d5"]["params"]["days"], 5)
        self.assertEqual(cache["stockflow_hist_600519_d20"]["params"]["days"], 20)
        self.assertEqual(len(cache["stockflow_hist_600519_d5"]["__data"]["dates"]), 5)
        self.assertEqual(len(cache["stockflow_hist_600519_d20"]["__data"]["dates"]), 20)

    def test_service_rejects_invalid_days_before_provider(self):
        for bad in (0, 251, True, 5.0, "5.0", "", None):
            with mock.patch.object(d._providers, "call") as call:
                with self.assertRaises(ValueError, msg=repr(bad)):
                    d.get_stock_money_flow(CODE, days=bad)
            call.assert_not_called()
        self.assertFalse(os.path.exists(d._CACHE_FILE))

    def test_swr_refresh_does_not_fill_other_days(self):
        calls = []

        def fake_call(name, **kwargs):
            calls.append(kwargs["days"])
            return result_for(kwargs["days"], marker=1.0)

        with mock.patch.object(d._providers, "call", side_effect=fake_call):
            d.get_stock_money_flow(CODE, days=5)
            d.get_stock_money_flow(CODE, days=20)

        # 让两条内存都过期（stockflow ttl=300s）→ 下次请求走 SWR，只应刷新自己那条
        for key in ("stockflow_hist_600519_d5", "stockflow_hist_600519_d20"):
            d._IN_MEMORY_CACHE[key]["time"] = time.time() - 400
        calls.clear()

        with mock.patch.object(d._providers, "call", side_effect=fake_call):
            out5 = d.get_stock_money_flow(CODE, days=5)
            d.wait_background(2.0)

        self.assertEqual(len(out5["dates"]), 5)
        self.assertIn(5, calls)
        self.assertNotIn(20, calls, "5 天刷新不得写 20 天条目")
        self.assertEqual(len(d._IN_MEMORY_CACHE["stockflow_hist_600519_d20"]
                             ["data"]["dates"]), 20)
        self.assertEqual(d._IN_MEMORY_CACHE["stockflow_hist_600519_d20"]
                         ["params"], {"code": CODE, "days": 20})

    def test_concurrent_5_and_20_have_separate_inflight(self):
        barrier = threading.Barrier(2)
        calls = []
        results = {}

        def fake_call(name, **kwargs):
            days = kwargs["days"]
            calls.append(days)
            barrier.wait(5)
            return result_for(days, marker=float(days))

        def worker(days):
            results[days] = d.get_stock_money_flow(CODE, days=days)

        with mock.patch.object(d._providers, "call", side_effect=fake_call):
            threads = [threading.Thread(target=worker, args=(days,))
                       for days in (5, 20)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)

        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(sorted(calls), [5, 20])
        self.assertEqual(len(results[5]["dates"]), 5)
        self.assertEqual(len(results[20]["dates"]), 20)
        self.assertNotEqual(results[5]["dates"], results[20]["dates"])
        cache = self.read_cache()
        self.assertEqual(cache["stockflow_hist_600519_d5"]["params"]["days"], 5)
        self.assertEqual(cache["stockflow_hist_600519_d20"]["params"]["days"], 20)
        self.assertNotIn("stockflow_hist_600519", cache)

    def test_legacy_cache_is_kept_and_not_read(self):
        legacy = {"__data": flow_payload(20, marker=9.0),
                  "fetched_at": time.time() - 30}
        with open(d._CACHE_FILE, "w", encoding="utf-8") as fh:
            json.dump({"stockflow_hist_600519": legacy}, fh)

        calls = []

        def fake_call(name, **kwargs):
            calls.append(kwargs["days"])
            return result_for(kwargs["days"], marker=1.0)

        with mock.patch.object(d._providers, "call", side_effect=fake_call):
            out = d.get_stock_money_flow(CODE, days=5)

        self.assertEqual(calls, [5])
        self.assertEqual(len(out["dates"]), 5)
        cache = self.read_cache()
        self.assertIn("stockflow_hist_600519", cache)
        self.assertEqual(cache["stockflow_hist_600519"]["__data"],
                         legacy["__data"])


if __name__ == "__main__":
    unittest.main()
