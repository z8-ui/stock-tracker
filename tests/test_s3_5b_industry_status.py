# -*- coding: utf-8 -*-
"""S3-5B：行业 PE 请求级状态、双接口透传、并发隔离。

只调用生产函数（data_service.get_industry_pe / get_stock_valuation /
estimate_intrinsic_value / routes 的 Flask 蓝图），不复制业务算法。
Provider 用真实 EastMoneyIndustryPEProvider + 受控 requests.get，
这样 step 1/2/3 的归因是生产代码自己算出来的，不是测试编的。
"""

import json
import os
import threading
import time
import unittest
from unittest import mock

import data_service as ds
import services.data.providers.eastmoney_industry_pe as pe_mod
from services.data.base import ProviderResult

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "s3_0")
STEP1, STEP2, STEP3 = ("em_industry_pe_step1_stock", "em_industry_pe_step2_suggest",
                       "em_industry_pe_step3_ulist")


def fixture_text(key):
    with open(os.path.join(FIX, key + ".raw"), encoding="utf-8") as f:
        return f.read()


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)

    def json(self):
        if isinstance(self._payload, str):
            return json.loads(self._payload)
        return self._payload


def payload_step1(industry="白酒Ⅱ", present=True):
    data = {"f57": "600519"}
    if present:
        data["f127"] = industry
    return {"rc": 0, "data": data}


def payload_step2(codes=("BK1277",)):
    rows = [{"Code": c, "Name": "板块", "Classify": "BK", "QuoteID": "90." + c} for c in codes]
    return {"QuotationCodeTable": {"Data": rows, "Status": 0, "TotalCount": len(rows)}}


def payload_step3(f9=2274, bk="BK1277", include_f9=True):
    rec = {"f12": bk, "f14": "白酒Ⅱ"}
    if include_f9:
        rec["f9"] = f9
    return {"rc": 0, "data": {"total": 1, "diff": [rec]}}


def router(step1=None, step2=None, step3=None):
    mapping = {
        "stock/get": step1 if step1 is not None else _Resp(payload_step1()),
        "suggest/get": step2 if step2 is not None else _Resp(payload_step2()),
        "ulist.np/get": step3 if step3 is not None else _Resp(payload_step3()),
    }
    calls = []

    def fake_get(url, params=None, **kwargs):
        calls.append(url)
        for key, resp in mapping.items():
            if key in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        raise AssertionError("未预期 URL：" + url)

    return fake_get, calls


def _good(pe=22.74, **extra):
    finite = isinstance(pe, (int, float)) and pe == pe and abs(pe) != float("inf")
    d = {"pe": pe, "industry": "白酒Ⅱ", "source": "eastmoney",
         "source_label": "东方财富行业板块动态 PE（实时接口）", "is_static": False,
         "bk_code": "BK1277"}
    if finite:
        d["pe_raw"] = round(pe * 100)
        d["f9_scale"] = 100
    d.update(extra)
    return d


_TRUE_PROVIDER_CALL = ds._providers.call
_TRUE_CACHED_GET = ds._cached_get


def heal_module_globals():
    """把被别的用例漏下的 Mock 换回真实方法。

    这类泄漏不是生产 bug，但一旦发生，后面所有用例都会拿到假 Provider，
    报出来的错（静态 35、缓存不写入）和真正的问题完全无关，排查成本极高。
    """
    if isinstance(ds._providers.call, mock.Mock):
        ds._providers.call = _TRUE_PROVIDER_CALL
    if isinstance(ds._cached_get, mock.Mock):
        ds._cached_get = _TRUE_CACHED_GET


class Base(unittest.TestCase):
    """隔离 _data_cache.json、交易时段与内存缓存。"""

    def setUp(self):
        heal_module_globals()
        self.file_cache = {}
        self.saved = 0

        def load():
            return dict(self.file_cache)

        def save(cache_dict):
            self.file_cache.clear()
            self.file_cache.update(cache_dict)
            self.saved += 1
            return True

        def update(key, value, fetched_at, meta=None, drop_meta=False):
            self.file_cache[key] = {"__data": value, "fetched_at": fetched_at}
            self.saved += 1
            return True

        self._patches = [
            mock.patch.object(ds, "_load_cache", side_effect=load),
            mock.patch.object(ds, "_load_cache_strict", side_effect=load),
            mock.patch.object(ds, "_save_cache", side_effect=save),
            mock.patch.object(ds, "_cache_update", side_effect=update),
            mock.patch.object(ds, "_market_status", return_value=("交易中", True)),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        self.clear_mem()
        self.addCleanup(self.clear_mem)
        self.sync_swr()          # 必须晚于 Base 的缓存 patch，早于用例自己的 controlled_swr

    def clear_mem(self):
        # 单飞标记与内存缓存一样是进程级状态：测试之间必须清干净，否则
        # 上一个用例的 in-flight 会让下一个用例静默跳过 SWR/抓取
        if hasattr(ds, "_IN_FLIGHT"):
            ds._IN_FLIGHT.clear()
        for k in list(ds._IN_MEMORY_CACHE):
            if k.startswith("industry_pe_"):
                ds._IN_MEMORY_CACHE.pop(k, None)
                ds._LAST_SUCCESS.pop(k, None)

    def closed(self):
        """把时段切成休市：文件缓存优先（生产逻辑，不 mock 业务分支）。

        S5-A：原来停的是 `_patches[3]`（_cache_update），却把 [3] 换成
        market_status 补丁 —— 时段并没有真正切换，而且内层 market_status
        补丁先于外层 stop，退出后 `d._market_status` 会残留成返回
        ("交易中", True) 的 Mock，污染后续用例（S5-A C18 因此拿到假状态）。
        """
        self._patches[4].stop()
        p = mock.patch.object(ds, "_market_status", return_value=("已收盘", False))
        p.start()
        self._patches[4] = p
        self.addCleanup(p.stop)

    def sync_swr(self):
        """默认把所有后台 SWR 变成同步执行：测试进程里不留活线程。"""
        def spawn(cache_key, fetcher, validate_fn, meta_fn=None):
            value = fetcher()
            if value is not None and (validate_fn is None or validate_fn(value)):
                ts = time.time()
                ds._IN_MEMORY_CACHE[cache_key] = {"data": value, "time": ts}
                ds._LAST_SUCCESS[cache_key] = ts
                ds._cache_update(cache_key, value, ts)
        patcher = mock.patch.object(ds, "_spawn_refresh", side_effect=spawn)
        patcher.start()
        self.addCleanup(patcher.stop)

    def controlled_swr(self):
        """把 _spawn_refresh 换成"我们持有线程"的版本：可 join，不靠 sleep 碰运气。

        行为与生产同构：成功后写内存 + 文件（_cache_update）。
        """
        swr = {"threads": [], "calls": 0}

        def spawn(cache_key, fetcher, validate_fn, meta_fn=None):
            def run():
                swr["calls"] += 1
                value = fetcher()
                if value is not None and (validate_fn is None or validate_fn(value)):
                    ts = time.time()
                    ds._IN_MEMORY_CACHE[cache_key] = {"data": value, "time": ts}
                    ds._LAST_SUCCESS[cache_key] = ts
                    ds._cache_update(cache_key, value, ts)
            th = threading.Thread(target=run, daemon=True)
            swr["threads"].append(th)
            th.start()

        patcher = mock.patch.object(ds, "_spawn_refresh", side_effect=spawn)
        patcher.start()
        self.addCleanup(patcher.stop)
        return swr

    @staticmethod
    def join_swr(swr, timeout=5):
        for th in swr["threads"]:
            th.join(timeout)

    def set_memory(self, entry, code="600519"):
        ds._IN_MEMORY_CACHE["industry_pe_" + code] = entry

    def set_file(self, entry, code="600519"):
        self.file_cache["industry_pe_" + code] = entry

    def provider(self, **kw):
        fake, calls = router(**kw)
        return mock.patch.object(pe_mod.requests, "get", side_effect=fake), calls

    def status_keys(self):
        return {"stock_code", "fetch_status", "failed_step", "field", "http_status",
                "error_type", "served_from", "freshness", "fetched_at", "is_static",
                "cache_rejected", "reason", "bk_code", "industry", "pe"}


# ==================================================== A. 请求级状态矩阵（20）
class TestA_StatusMatrix(Base):
    def test_a01_success_network(self):
        tr = {}
        p, _ = self.provider()
        with p:
            out = ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(out["pe"], 22.74)
        self.assertEqual(tr["fetch_status"], "success")
        self.assertEqual(tr["served_from"], "network")
        self.assertEqual(tr["freshness"], "fresh")
        self.assertFalse(tr["is_static"])
        self.assertIsNotNone(tr["fetched_at"])
        self.assertIsNone(tr["failed_step"])
        self.assertEqual(tr["reason"], "本次取得东方财富行业 PE")
        self.assertEqual(tr["bk_code"], "BK1277")
        self.assertTrue(self.status_keys() <= set(tr))

    def test_a02_step1_empty(self):
        tr = {}
        p, _ = self.provider(step1=_Resp(payload_step1(present=False)))
        with p:
            out = ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(tr["fetch_status"], "empty")
        self.assertEqual(tr["failed_step"], 1)
        self.assertEqual(tr["field"], "f127")
        self.assertEqual(tr["served_from"], "static_map")
        self.assertTrue(tr["is_static"])
        self.assertEqual(out["pe"], 35)
        self.assertIsNone(tr["fetched_at"])

    def test_a03_step1_failed(self):
        tr = {}
        p, _ = self.provider(step1=_Resp({"rc": 0}, status=500))
        with p:
            ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(tr["fetch_status"], "failed")
        self.assertEqual(tr["failed_step"], 1)
        self.assertEqual(tr["http_status"], 500)
        self.assertEqual(tr["served_from"], "static_map")

    def test_a04_step2_empty(self):
        tr = {}
        p, _ = self.provider(step2=_Resp(payload_step2(codes=())))
        with p:
            ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(tr["fetch_status"], "empty")
        self.assertEqual(tr["failed_step"], 2)
        self.assertEqual(tr["served_from"], "static_map")

    def test_a05_step2_failed(self):
        tr = {}
        p, _ = self.provider(step2=_Resp({"QuotationCodeTable": None}, status=503))
        with p:
            ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(tr["fetch_status"], "failed")
        self.assertEqual(tr["failed_step"], 2)
        self.assertEqual(tr["http_status"], 503)

    def test_a06_step3_empty(self):
        tr = {}
        p, _ = self.provider(step3=_Resp({"rc": 0, "data": {"total": 0, "diff": []}}))
        with p:
            ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(tr["fetch_status"], "empty")
        self.assertEqual(tr["failed_step"], 3)

    def test_a07_step3_failed(self):
        tr = {}
        p, _ = self.provider(step3=_Resp(payload_step3(include_f9=False)))
        with p:
            ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(tr["fetch_status"], "failed")
        self.assertEqual(tr["failed_step"], 3)
        self.assertEqual(tr["field"], "f9")

    def test_a08_memory_hit(self):
        ts = time.time() - 60
        self.set_memory({"data": _good(), "time": ts})
        tr = {}
        p, calls = self.provider()
        with p:
            out = ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(out["pe"], 22.74)
        self.assertEqual(tr["fetch_status"], "not_attempted", "纯缓存命中不能记成 success")
        self.assertEqual(tr["served_from"], "memory")
        self.assertEqual(tr["freshness"], "fresh")
        self.assertAlmostEqual(tr["fetched_at"], ts, delta=0.01)
        self.assertIsNone(tr["failed_step"])
        self.assertEqual(calls, [], "缓存命中不得请求上游")

    def test_a09_file_hit(self):
        self.closed()          # 休市才会优先读文件缓存（生产规则，不改代码）
        ts = time.time() - 120
        self.set_file({"__data": _good(), "fetched_at": ts})
        tr = {}
        p, calls = self.provider()
        with p:
            ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(tr["fetch_status"], "not_attempted")
        self.assertEqual(tr["served_from"], "file")
        self.assertAlmostEqual(tr["fetched_at"], ts, delta=0.01)
        self.assertEqual(calls, [])

    def test_a10_refresh_failed_memory_fallback(self):
        ts = time.time() - 100
        self.set_memory({"data": _good(), "time": ts})
        tr = {}
        p, _ = self.provider(step3=_Resp({}, status=500))
        with p:
            out = ds.get_industry_pe("600519", refresh=True, trace=tr)
        self.assertEqual(out["pe"], 22.74)
        self.assertEqual(tr["fetch_status"], "failed")
        self.assertEqual(tr["served_from"], "memory_fallback")
        self.assertEqual(tr["freshness"], "stale")
        self.assertEqual(tr["reason"],
                         "本次刷新失败，当前展示旧行业 PE（行业 PE 获取失败（第 3 步））")
        self.assertAlmostEqual(tr["fetched_at"], ts, delta=0.01)

    def test_a11_refresh_failed_file_fallback(self):
        ts = time.time() - 200
        self.set_file({"__data": _good(), "fetched_at": ts})
        tr = {}
        p, _ = self.provider(step1=_Resp({}, status=502))
        with p:
            out = ds.get_industry_pe("600519", refresh=True, trace=tr)
        self.assertEqual(out["pe"], 22.74)
        self.assertEqual(tr["served_from"], "file_fallback")
        self.assertEqual(tr["freshness"], "stale")

    def test_a12_upstream_empty_cache_fallback(self):
        ts = time.time() - 300
        self.set_memory({"data": _good(), "time": ts})
        tr = {}
        p, _ = self.provider(step3=_Resp({"rc": 0, "data": {"total": 0, "diff": []}}))
        with p:
            ds.get_industry_pe("600519", refresh=True, trace=tr)
        self.assertEqual(tr["fetch_status"], "empty", "empty 不能变成 failed")
        self.assertEqual(tr["served_from"], "memory_fallback")
        self.assertEqual(tr["reason"],
                         "本次未返回行业 PE，当前展示旧缓存（上游未返回行业 PE 数据（第 3 步））")
        self.assertEqual(tr["failed_step"], 3)

    def test_a13_failed_static_hit(self):
        tr = {}
        p, _ = self.provider(step2=_Resp({}, status=500))
        with p:
            out = ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(out["pe"], 35)
        self.assertTrue(out["is_static"])
        self.assertEqual(tr["fetch_status"], "failed", "失败与静态降级可以同时成立")
        self.assertEqual(tr["served_from"], "static_map")
        self.assertTrue(tr["is_static"])
        self.assertIsNone(tr["fetched_at"], "静态值不得有抓取时间")
        self.assertIn("第 2 步", tr["reason"])

    def test_a14_failed_no_static(self):
        tr = {}
        p, _ = self.provider(step1=_Resp({}, status=500))
        with p:
            out = ds.get_industry_pe("600000", trace=tr)
        self.assertIsNone(out["pe"])
        self.assertEqual(out["source"], "unavailable")
        self.assertEqual(tr["served_from"], "none")
        self.assertEqual(tr["fetch_status"], "failed")
        json.dumps(tr, allow_nan=False)

    def test_a15_invalid_cache_then_success(self):
        self.set_memory({"data": _good(float("inf")), "time": time.time()})
        tr = {}
        p, calls = self.provider()
        with p:
            out = ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(out["pe"], 22.74)
        self.assertEqual(tr["fetch_status"], "success")
        self.assertEqual(tr["served_from"], "network")
        self.assertTrue(tr["cache_rejected"])
        self.assertEqual(len(calls), 3, "非法缓存被拒后走完整三步链（3 个 HTTP 请求）")

    def test_a16_invalid_cache_then_failed(self):
        self.set_memory({"data": _good(float("inf")), "time": time.time()})
        tr = {}
        p, _ = self.provider(step1=_Resp({}, status=500))
        with p:
            out = ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(out["pe"], 35)
        self.assertEqual(tr["fetch_status"], "failed")
        self.assertEqual(tr["served_from"], "static_map")
        self.assertTrue(tr["cache_rejected"])

    def test_a17_unknown_fetched_at(self):
        self.closed()
        self.set_file({"__data": _good()})          # 旧格式：没有 fetched_at
        tr = {}
        p, _ = self.provider(step1=_Resp({}, status=500))
        with p:
            ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(tr["served_from"], "file_fallback")
        self.assertIsNone(tr["fetched_at"], "不知道就说不知道，不能拿 now 顶替")
        self.assertEqual(tr["fetch_status"], "failed")

    def test_a18_legal_high_pe(self):
        tr = {}
        p, _ = self.provider(step3=_Resp(payload_step3(f9=55001)))
        with p:
            out = ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(out["pe"], 550.01)
        self.assertFalse(tr["is_static"])
        self.assertEqual(tr["fetch_status"], "success")

    def test_a19_pe_null(self):
        tr = {}
        p, _ = self.provider(step3=_Resp(payload_step3(include_f9=False)))
        with p:
            out = ds.get_industry_pe("600000", trace=tr)
        self.assertIsNone(out["pe"])
        self.assertIsNone(tr["pe"])
        self.assertEqual(tr["served_from"], "none")

    def test_a20_static_vs_dynamic_source(self):
        tr_dyn = {}
        p, _ = self.provider()
        with p:
            dyn = ds.get_industry_pe("600519", trace=tr_dyn)
        self.assertEqual(dyn["source"], "eastmoney")
        self.assertFalse(dyn["is_static"])
        self.assertFalse(tr_dyn["is_static"])

        tr_st = {}
        p, _ = self.provider(step1=_Resp({}, status=500))
        with p:
            st = ds.get_industry_pe("300750", trace=tr_st)
        self.assertEqual(st["source"], "static_map")
        self.assertTrue(st["is_static"])
        self.assertTrue(tr_st["is_static"])
        self.assertEqual(st["asof"], None)


# ============================================ B. 并发 / SWR 隔离（8）
class TestB_Concurrency(Base):
    def test_b01_different_stocks_isolated(self):
        results = {}

        def fake(name, code, **kw):
            return ProviderResult(dict(_good(pe=20.0 if code == "600519" else 40.0),
                                       bk_code="BK1" if code == "600519" else "BK2"),
                                  "eastmoney_industry_pe", "success", "", time.time(), False, None)

        barrier = threading.Barrier(2)

        def worker(code):
            tr = {}
            barrier.wait()
            out = ds.get_industry_pe(code, trace=tr)
            results[code] = (out, tr)

        # patch 只能有一个 owner：两个线程同时 with patch 同一属性，
        # 退出顺序会互相覆盖，最后把 mock 永久留在模块上（后续用例就会静默走假数据）
        ts = [threading.Thread(target=worker, args=(c,)) for c in ("600519", "300750")]
        with mock.patch.object(ds._providers, "call", side_effect=fake):
            [t.start() for t in ts]
            [t.join(5) for t in ts]
        self.assertEqual(results["600519"][0]["pe"], 20.0)
        self.assertEqual(results["300750"][0]["pe"], 40.0)
        self.assertEqual(results["600519"][1]["bk_code"], "BK1")
        self.assertEqual(results["300750"][1]["stock_code"], "300750")
        self.assertEqual(results["600519"][1]["served_from"], "network")

    def test_b02_same_stock_concurrent(self):
        """同一只股票并发：允许一个走网络、另一个命中刚写入的缓存，但两者数值必须一致。"""
        results = []
        lock = threading.Lock()
        gate = threading.Event()

        def fake(name, code, **kw):
            gate.wait(2)
            return ProviderResult(dict(_good()), "eastmoney_industry_pe",
                                  "success", "", time.time(), False, None)

        def worker():
            tr = {}
            out = ds.get_industry_pe("600519", trace=tr)
            with lock:
                results.append((out["pe"], tr))

        ts = [threading.Thread(target=worker) for _ in range(2)]
        with mock.patch.object(ds._providers, "call", side_effect=fake):
            [t.start() for t in ts]
            gate.set()
            [t.join(5) for t in ts]
        self.assertEqual(len(results), 2)
        for pe, tr in results:
            self.assertEqual(pe, 22.74)
            self.assertEqual(tr["stock_code"], "600519")
            self.assertIn(tr["fetch_status"], ("success", "not_attempted"))
            self.assertIn(tr["served_from"], ("network", "memory"))
            self.assertEqual(tr["pe"], 22.74)

    def test_b03_background_finishes_first_does_not_touch_trace(self):
        """过期合法缓存 → 前台拿到旧值 + 后台刷新；后台先完成也不能改写前台 trace。"""
        ts = time.time() - 7200
        self.set_memory({"data": _good(), "time": ts})
        self.set_file({"__data": _good(), "fetched_at": ts})
        started, release = threading.Event(), threading.Event()

        def fake_get(url, params=None, **kwargs):
            started.set()
            release.wait(5)
            if "stock/get" in url:
                return _Resp(payload_step1())
            if "suggest/get" in url:
                return _Resp(payload_step2())
            return _Resp(payload_step3(f9=3333))

        swr = self.controlled_swr()
        tr = {}
        with mock.patch.object(pe_mod.requests, "get", side_effect=fake_get):
            out = ds.get_industry_pe("600519", trace=tr)
            snapshot = dict(tr)
            self.assertEqual(swr["calls"], 1, "过期合法缓存应触发一次后台 SWR")
            self.assertTrue(started.wait(2), "后台 SWR 应该已经启动")
            release.set()
            self.join_swr(swr)

        self.assertEqual(out["pe"], 22.74)
        self.assertEqual(snapshot["fetch_status"], "not_attempted")
        self.assertEqual(snapshot["served_from"], "memory")
        self.assertEqual(tr, snapshot, "后台刷新不得修改前台已确定的 trace")
        self.assertEqual(ds._IN_MEMORY_CACHE["industry_pe_600519"]["data"]["pe"], 33.33,
                         "后台刷新本身应正常更新缓存")

    def test_b04_foreground_sync_refresh(self):
        self.set_memory({"data": _good(), "time": time.time() - 60})
        tr = {}
        p, calls = self.provider(step3=_Resp(payload_step3(f9=3333)))
        with p:
            out = ds.get_industry_pe("600519", refresh=True, trace=tr)
        self.assertEqual(out["pe"], 33.33)
        self.assertEqual(tr["served_from"], "network")
        self.assertEqual(tr["fetch_status"], "success")
        self.assertEqual(len(calls), 3, "同步 refresh 只允许一组三步链")
        self.assertEqual(ds._IN_MEMORY_CACHE["industry_pe_600519"]["data"]["pe"], 33.33)

    def test_b05_background_failure_keeps_old_pe(self):
        ts = time.time() - 7200
        self.set_memory({"data": _good(), "time": ts})
        self.set_file({"__data": _good(), "fetched_at": ts})
        started, release = threading.Event(), threading.Event()

        def fake(name, code, **kw):
            started.set()
            release.wait(5)
            return ProviderResult(None, "eastmoney_industry_pe", "failed", "",
                                  time.time(), False, {"step": 3, "message": "boom"})

        swr = self.controlled_swr()
        with mock.patch.object(ds._providers, "call", side_effect=fake):
            out = ds.get_industry_pe("600519")
            self.assertTrue(started.wait(2))
            release.set()
            self.join_swr(swr)
        self.assertEqual(out["pe"], 22.74)
        self.assertEqual(ds._IN_MEMORY_CACHE["industry_pe_600519"]["data"]["pe"], 22.74,
                         "后台失败不得删除合法旧 PE")

    def test_b06_cache_hit_does_not_inherit_previous_failure(self):
        ds._INDUSTRY_PE_LAST_DIAG = {"status": "failed", "error": {"step": 2}, "stock_code": "600519"}
        self.set_memory({"data": _good(), "time": time.time() - 30})
        tr = {}
        p, _ = self.provider(step1=_Resp({}, status=500))
        with p:
            ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(tr["fetch_status"], "not_attempted")
        self.assertIsNone(tr["failed_step"])
        self.assertIsNone(tr["error_type"])
        self.assertEqual(tr["reason"], "行业 PE 来自本地缓存")

    def test_b07_upstream_empty_stays_empty(self):
        tr = {}
        p, _ = self.provider(step3=_Resp({"rc": 0, "data": {"total": 0, "diff": []}}))
        with p:
            ds.get_industry_pe("600519", refresh=True, trace=tr)
        self.assertEqual(tr["fetch_status"], "empty")
        self.assertNotEqual(tr["fetch_status"], "failed")

    def test_b08_status_matches_returned_data(self):
        ts = time.time() - 45
        self.set_memory({"data": _good(), "time": ts})
        tr = {}
        p, _ = self.provider()
        with p:
            out = ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(tr["pe"], out["pe"])
        self.assertEqual(tr["industry"], out["industry"])
        self.assertEqual(tr["is_static"], out["is_static"])
        self.assertEqual(tr["fetched_at"], out["_asof"])


try:
    from flask import Flask
    import routes as routes_mod
    HAS_FLASK = True
except Exception:                                   # pragma: no cover
    HAS_FLASK = False

QUOTE = {"code": "600519", "name": "贵州茅台", "price": 1500.0, "pe": 30.0, "pb": 8.0}


# ================================================ C. 两个接口透传 / 复用
@unittest.skipUnless(HAS_FLASK, "没有 Flask")
class TestC_ApiPassThrough(Base):
    def setUp(self):
        super().setUp()
        self.app = Flask(__name__)
        self.app.register_blueprint(routes_mod.bp)
        self.client = self.app.test_client()
        self.addCleanup(mock.patch.stopall)
        for p in (mock.patch.object(ds, "get_stock_quote", return_value=dict(QUOTE)),
                  mock.patch.object(routes_mod, "get_stock_quote", return_value=dict(QUOTE))):
            p.start()

    def _get(self, path):
        resp = self.client.get(path)
        return resp.status_code, resp.get_json()

    def test_c01_valuation_has_status_and_old_fields(self):
        p, _ = self.provider()
        with p:
            code, body = self._get("/api/valuation?code=600519")
        self.assertEqual(code, 200)
        chart = body["data"]
        for key in ("pe", "industry_pe", "industry_name", "industry_pe_source",
                    "industry_pe_source_label", "industry_pe_is_static", "deviation_pe",
                    "level", "financials", "financials_status"):
            self.assertIn(key, chart)
        st = chart["industry_pe_status"]
        self.assertTrue(self.status_keys() <= set(st))
        self.assertEqual(st["fetch_status"], "success")
        self.assertEqual(st["served_from"], "network")
        self.assertEqual(st["pe"], chart["industry_pe"])

    def test_c02_valuation_refresh_single_chain(self):
        """refresh=1 只能调一次行业 PE Provider（一组三步链），不能图表+偏离度各来一组。

        直接数 Provider 调用：数 HTTP URL 会把 F10 的 push2 请求也算进来，
        也会被别的用例遗留的后台线程干扰，不是这条断言的语义。
        """
        counter = {"industry": 0}
        original = ds._providers.call

        def counting(name, *args, **kwargs):
            if name == "eastmoney_industry_pe":
                counter["industry"] += 1
            return original(name, *args, **kwargs)

        p, calls = self.provider()
        with p, mock.patch.object(ds._providers, "call", side_effect=counting):
            code, body = self._get("/api/valuation?code=600519&refresh=1")
        self.assertEqual(code, 200)
        self.assertEqual(counter["industry"], 1,
                         "refresh=1 只能执行一组行业 PE 三步链；2 表示图表和偏离度各抓了一次")
        # 只做"至少走了三步"的弱断言：同一域名下还有别的 Provider（行情/板块）的请求，
        # 精确数 URL 会被它们干扰；真正的"只有一组三步链"由上面的 Provider 调用次数证明。
        ind_http = [u for u in calls if "push2.eastmoney.com" in u or "searchapi.eastmoney.com" in u]
        self.assertGreaterEqual(len(ind_http), 3, "一组三步链至少要发 3 个请求")
        st = body["data"]["industry_pe_status"]
        self.assertEqual(st["served_from"], "network")
        self.assertEqual(body["data"]["industry_pe"], 22.74)

    def test_c03_valuation_chart_and_deviation_share_snapshot(self):
        p, _ = self.provider()
        with p:
            _, body = self._get("/api/valuation?code=600519")
        chart = body["data"]
        self.assertEqual(chart["industry_pe"], chart["industry_pe_status"]["pe"])
        # 偏离度按同一份行业 PE 算：(30 - 22.74)/22.74
        self.assertAlmostEqual(chart["deviation_pe"], round((30 - 22.74) / 22.74 * 100, 1), 1)

    def test_c04_valuation_empty_still_200(self):
        p, _ = self.provider(step3=_Resp({"rc": 0, "data": {"total": 0, "diff": []}}))
        with p:
            code, body = self._get("/api/valuation?code=600519")
        self.assertEqual(code, 200)
        st = body["data"]["industry_pe_status"]
        self.assertEqual(st["fetch_status"], "empty")
        self.assertEqual(st["served_from"], "static_map")

    def test_c05_intrinsic_has_status(self):
        p, _ = self.provider()
        with p:
            code, body = self._get("/api/intrinsic-value?code=600519")
        self.assertEqual(code, 200)
        iv = body["data"]
        st = iv["industry_pe_status"]
        self.assertEqual(st["fetch_status"], "success")
        self.assertEqual(st["served_from"], "network")
        self.assertEqual(iv["industry_pe"], 22.74)
        for key in ("intrinsic_value", "gap", "model_params", "financials", "financials_status"):
            self.assertIn(key, iv)

    def test_c06_intrinsic_unchanged_formula(self):
        """同一份输入，公式结果必须等于 eps × industry_pe × margin。"""
        p, _ = self.provider()
        with p:
            _, body = self._get("/api/intrinsic-value?code=600519")
        iv = body["data"]
        mp = iv["model_params"]
        if iv["intrinsic_value"] is not None:
            self.assertAlmostEqual(iv["intrinsic_value"],
                                   round(iv["eps"] * iv["industry_pe"] * mp["safety_margin"], 2), 2)

    def test_c07_strict_json(self):
        p, _ = self.provider(step1=_Resp({}, status=500))
        with p:
            code, body = self._get("/api/valuation?code=600000")
        self.assertEqual(code, 200)
        json.dumps(body, allow_nan=False)


if __name__ == "__main__":
    unittest.main()


# ==================================== D. cache_rejected 必须请求局部化（r3）
class TestD_CacheRejectedIsolation(Base):
    """GPT 复现：600519 拿 success 却继承了 300750 的 cache_rejected。"""

    def test_d01_two_stocks_concurrent(self):
        """A 正常网络成功、B 拒绝坏缓存：两只股票的标志必须各归各的。"""
        gated = threading.Event()
        a_started = threading.Event()
        results = {}

        def fake(name, code, **kw):
            if code == "600519":
                a_started.set()
                gated.wait(5)
                return ProviderResult(dict(_good()), name, "success", "", time.time(), False, None, {})
            return ProviderResult(None, name, "failed", "", time.time(), False,
                                  {"step": 1, "field": "f127", "http_status": 500,
                                   "type": "ProviderStepError"}, {})

        # 300750 的坏内存缓存（pe=Infinity）——只有它应该被判 cache_rejected
        self.set_memory({"data": _good(float("inf")), "time": time.time()}, code="300750")

        def worker(code):
            tr = {}
            out = ds.get_industry_pe(code, trace=tr)
            results[code] = (out, tr)

        t1 = threading.Thread(target=worker, args=("600519",))
        with mock.patch.object(ds._providers, "call", side_effect=fake):
            t1.start()
            self.assertTrue(a_started.wait(2), "600519 的 Provider 应已开始")
            t2 = threading.Thread(target=worker, args=("300750",))
            t2.start()
            t2.join(5)
            gated.set()
            t1.join(5)

        a_out, a_tr = results["600519"]
        b_out, b_tr = results["300750"]
        self.assertEqual(a_out["pe"], 22.74)
        self.assertEqual(a_tr["served_from"], "network")
        self.assertFalse(a_tr["cache_rejected"], "600519 本次没拒绝任何缓存，不能继承别人的标记")
        self.assertEqual(b_out["pe"], 40, "300750 应静态降级到 40")
        self.assertTrue(b_tr["cache_rejected"], "300750 本次确实拒绝了坏内存")
        self.assertIsNot(a_tr, b_tr)

    def test_d02_same_stock_does_not_inherit_previous(self):
        """同一只股票：上一次拒绝过缓存，下一次纯命中必须是 False。"""
        self.set_memory({"data": _good(float("inf")), "time": time.time()})
        tr1 = {}
        p, _ = self.provider()
        with p:
            out1 = ds.get_industry_pe("600519", trace=tr1)
        self.assertEqual(out1["pe"], 22.74)
        self.assertTrue(tr1["cache_rejected"])

        tr2 = {}
        p, _ = self.provider()
        with p:
            ds.get_industry_pe("600519", trace=tr2)
        self.assertFalse(tr2["cache_rejected"], "第二次是纯缓存命中，不能借上一次的拒绝事件")
        self.assertEqual(tr2["fetch_status"], "not_attempted")
        self.assertIsNot(tr1, tr2)
        tr2["cache_rejected"] = True
        self.assertTrue(tr1["cache_rejected"])
        self.assertIsNot(tr1.get("reason"), tr2.get("reason"))

    def test_d03_bad_memory_then_network_success(self):
        self.set_memory({"data": _good(float("inf")), "time": time.time()})
        tr = {}
        p, _ = self.provider()
        with p:
            out = ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(out["pe"], 22.74)
        self.assertTrue(tr["cache_rejected"])
        self.assertEqual(tr["served_from"], "network")

    def test_d04_bad_file_then_memory_fallback(self):
        self.closed()                       # 休市才会先读文件
        self.set_memory({"data": _good(), "time": time.time() - 60})
        self.set_file({"__data": _good(float("inf")), "fetched_at": time.time() - 60})
        tr = {}
        p, _ = self.provider(step1=_Resp({}, status=500))
        with p:
            out = ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(out["pe"], 22.74)
        self.assertEqual(tr["served_from"], "memory_fallback")
        self.assertTrue(tr["cache_rejected"], "坏文件被拒绝必须记下来")

    def test_d05_pure_valid_cache_hit(self):
        self.set_memory({"data": _good(), "time": time.time() - 30})
        tr = {}
        p, _ = self.provider()
        with p:
            ds.get_industry_pe("600519", trace=tr)
        self.assertFalse(tr["cache_rejected"])
        self.assertEqual(tr["fetch_status"], "not_attempted")

    def test_d06_background_swr_does_not_touch_flag(self):
        ts = time.time() - 7200
        self.set_memory({"data": _good(), "time": ts})
        self.set_file({"__data": _good(), "fetched_at": ts})
        started, release = threading.Event(), threading.Event()

        def fake_get(url, params=None, **kwargs):
            started.set()
            release.wait(5)
            if "stock/get" in url:
                return _Resp(payload_step1())
            if "suggest/get" in url:
                return _Resp(payload_step2())
            return _Resp(payload_step3(f9=3333))

        swr = self.controlled_swr()
        tr = {}
        with mock.patch.object(pe_mod.requests, "get", side_effect=fake_get):
            ds.get_industry_pe("600519", trace=tr)
            snapshot = dict(tr)
            self.assertTrue(started.wait(2))
            release.set()
            self.join_swr(swr)
        self.assertFalse(tr["cache_rejected"])
        self.assertEqual(tr, snapshot, "后台刷新不得改写前台 cache_rejected 或其它字段")


# ============================ E. empty / failed 的 reason 文案必须分开（r3）
class TestE_ReasonMatrix(Base):
    """同一 step，empty 只能说"未返回"，failed 才能说"失败"；三种来源分别校验。"""

    def _run(self, status, step, served):
        """served: static_map / fallback / none，全部走生产 get_industry_pe。"""
        # 每次子场景都从空缓存开始：否则上一轮的静态/回退结果会被下一轮当成缓存命中
        self.clear_mem()
        self.file_cache.clear()
        err = {"step": step, "field": {1: "f127", 2: "Code", 3: "f9"}[step],
               "http_status": 500 if status == "failed" else None,
               "type": "ProviderStepError" if status == "failed" else None}

        def fake(name, code, **kw):
            return ProviderResult(None, name, status, "", time.time(), False, dict(err), {})

        tr = {}
        ctx = mock.patch.object(ds._providers, "call", side_effect=fake)
        if served == "fallback":
            self.set_memory({"data": _good(), "time": time.time() - 100})
        with ctx:
            out = ds.get_industry_pe("600000" if served == "none" else "600519",
                                    refresh=(served == "fallback"), trace=tr)
        return out, tr

    def test_e01_empty_reasons_never_say_failed(self):
        for step in (1, 2, 3):
            for served in ("static_map", "fallback", "none"):
                with self.subTest(step=step, served=served):
                    out, tr = self._run("empty", step, served)
                    self.assertEqual(tr["fetch_status"], "empty")
                    self.assertEqual(tr["failed_step"], step)
                    self.assertNotIn("失败", tr["reason"],
                                     f"empty 不能写成失败：{tr['reason']}")
                    self.assertNotIn("查询失败", tr["reason"])
                    self.assertIn("上游未", tr["reason"], tr["reason"])
                    json.dumps(tr, allow_nan=False)

    def test_e02_failed_reasons_say_failed(self):
        for step in (1, 2, 3):
            for served in ("static_map", "fallback", "none"):
                with self.subTest(step=step, served=served):
                    out, tr = self._run("failed", step, served)
                    self.assertEqual(tr["fetch_status"], "failed")
                    self.assertEqual(tr["failed_step"], step)
                    self.assertIn("失败", tr["reason"])
                    self.assertEqual(tr["http_status"], 500)
                    json.dumps(tr, allow_nan=False)

    def test_e03_static_reference_wording(self):
        out, tr = self._run("failed", 2, "static_map")
        self.assertEqual(out["pe"], 35)
        self.assertTrue(tr["is_static"])
        self.assertIn("人工静态参考", tr["reason"])
        self.assertIn("非实时", tr["reason"])

        out, tr = self._run("empty", 2, "static_map")
        self.assertTrue(tr["is_static"])
        self.assertIn("人工静态参考", tr["reason"])
        self.assertNotIn("失败", tr["reason"])

    def test_e04_fallback_wording_and_original_time(self):
        out, tr = self._run("failed", 3, "fallback")
        self.assertEqual(tr["served_from"], "memory_fallback")
        self.assertIn("本次刷新失败", tr["reason"])
        self.assertIsNotNone(tr["fetched_at"])

        out, tr = self._run("empty", 3, "fallback")
        self.assertEqual(tr["served_from"], "memory_fallback")
        self.assertIn("本次未返回行业 PE", tr["reason"])
        self.assertNotIn("刷新失败", tr["reason"])
        self.assertIsNotNone(tr["fetched_at"])

    def test_e05_none_wording(self):
        out, tr = self._run("empty", 1, "none")
        self.assertIsNone(out["pe"])
        self.assertEqual(tr["served_from"], "none")
        self.assertIn("没有静态参考值", tr["reason"])
        self.assertNotIn("失败", tr["reason"])

        out, tr = self._run("failed", 1, "none")
        self.assertIn("失败", tr["reason"])

    def test_e06_empty_does_not_show_http_status(self):
        _, tr = self._run("empty", 1, "static_map")
        self.assertIsNone(tr["http_status"], "empty 是正常响应，不能挂 HTTP 错误码")


# ================ F. 同股并发等待者 not_attempted 不得被写成"本次刷新失败"（r4）
class _TwoThreadHarness:
    """Event 门控的双线程夹具：A 抢到 single-flight 构建，B 等同一份共享构建。

    A 停在 Provider 第一步，直到主线程确认 B 已进入 _inflight_acquire 等待；
    之后放行 A。全程不用 sleep 猜时序。
    """

    def _two_threads(self, code, step1=None, step3=None, file_entry=None):
        # 必须从"无内存缓存"开始，否则会命中 memory/SWR 路径，压根进不了 single-flight
        self.clear_mem()
        calls = {}
        lock = threading.Lock()
        real_call = ds._providers.call

        def counting_call(name, *a, **kw):
            with lock:
                tid = threading.get_ident()
                calls[tid] = calls.get(tid, 0) + 1
            return real_call(name, *a, **kw)

        # 观测"有人正等同一个 key"：只有等待者才会拿到 (None, other)
        waiter = threading.Event()
        real_acquire = ds._inflight_acquire

        def spy_acquire(cache_key):
            evt, other = real_acquire(cache_key)
            if evt is None:
                waiter.set()
            return evt, other

        a_inside = threading.Event()
        release = threading.Event()
        out = {}

        def fake_get(url, params=None, **kw):
            if "stock/get" in url:
                a_inside.set()
                release.wait(5)      # A 停在第一步，等主线程确认 B 已在等
                return step1 if step1 is not None else _Resp(payload_step1())
            if "suggest/get" in url:
                return _Resp(payload_step2())
            return step3 if step3 is not None else _Resp(payload_step3())

        def worker(tag):
            tr = {}
            holder = {"trace": tr, "tid": threading.get_ident()}
            out[tag] = holder
            holder["payload"] = ds.get_industry_pe(code, trace=tr)

        if file_entry is not None:
            self.set_file(file_entry, code=code)

        with mock.patch.object(ds._providers, "call", side_effect=counting_call), \
                mock.patch.object(ds, "_inflight_acquire", side_effect=spy_acquire), \
                mock.patch.object(pe_mod.requests, "get", side_effect=fake_get):
            ta = threading.Thread(target=worker, args=("A",), daemon=True)
            ta.start()
            self.assertTrue(a_inside.wait(5), "A 未进入 Provider")
            tb = threading.Thread(target=worker, args=("B",), daemon=True)
            tb.start()
            self.assertTrue(waiter.wait(5), "B 未进入共享构建等待")
            release.set()
            ta.join(5)
            tb.join(5)
        self.assertFalse(ta.is_alive(), "A 线程未结束")
        self.assertFalse(tb.is_alive(), "B 线程未结束")
        for tag in ("A", "B"):
            out[tag]["calls"] = calls.get(out[tag]["tid"], 0)
        return out["A"], out["B"]


class TestF_NotAttemptedFallback(_TwoThreadHarness, Base):
    """A 真的打了上游并失败；B 一次都没打 —— 两者文案不得混用。"""

    def test_f01_waiter_not_attempted_file_fallback(self):
        ts = time.time() - 300
        a, b = self._two_threads("600519", step3=_Resp({}, status=500),
                                 file_entry={"__data": _good(), "fetched_at": ts})

        # A：真的打了上游并失败 → 可以说"本次刷新失败"
        self.assertGreaterEqual(a["calls"], 1, "A 必须真的调用 Provider")
        self.assertEqual(a["trace"]["fetch_status"], "failed")
        self.assertEqual(a["trace"]["served_from"], "file_fallback")
        self.assertIn("本次刷新失败", a["trace"]["reason"])

        # B：一次 Provider 都没打 → not_attempted，不能说"刷新失败"或"未返回"
        self.assertEqual(b["calls"], 0, "等待者不得额外请求上游")
        tr = b["trace"]
        self.assertEqual(tr["fetch_status"], "not_attempted")
        self.assertEqual(tr["served_from"], "file_fallback")
        self.assertEqual(tr["freshness"], "stale")
        self.assertEqual(tr["reason"], "本次未单独请求上游，当前展示已有旧行业 PE")
        self.assertNotIn("本次刷新失败", tr["reason"], "等待者没有被授权说'刷新失败'")
        self.assertNotIn("本次未返回", tr["reason"], "等待者没有请求过上游，不能说'未返回'")
        self.assertNotIn("失败", tr["reason"])
        self.assertIsNone(tr["failed_step"])
        self.assertIsNone(tr["http_status"])
        self.assertFalse(tr["cache_rejected"], "B 本次没有拒绝过缓存")
        self.assertAlmostEqual(tr["fetched_at"], ts, delta=0.01, msg="必须保留旧缓存原始抓取时间")
        self.assertEqual(b["payload"]["pe"], 22.74)
        self.assertIsNot(a["trace"], b["trace"])
        json.dumps(tr, allow_nan=False)

    def test_f02_waiter_not_attempted_memory_fallback_is_absent(self):
        """not_attempted + memory_fallback 目前无法由生产路径触发，这里只锁定不变量：

        一旦将来出现该组合，文案也不能退回"本次刷新失败"（前端纯函数另有断言）。
        """
        # 有合法内存缓存时命中 memory（not_attempted + memory），不是 fallback
        ts = time.time() - 60
        self.set_memory({"data": _good(), "time": ts})
        tr = {}
        p, calls = self.provider()
        with p:
            ds.get_industry_pe("600519", trace=tr)
        self.assertEqual(tr["fetch_status"], "not_attempted")
        self.assertEqual(tr["served_from"], "memory")
        self.assertEqual(calls, [])
        self.assertNotIn("失败", tr["reason"])

    def test_f03_empty_waiter_is_not_attempted_too(self):
        """A 上游正常但空（empty），B 等待者一样是 not_attempted，两者文案不得互换。"""
        ts = time.time() - 400
        empty3 = _Resp({"rc": 0, "data": {"total": 0, "diff": []}})
        a, b = self._two_threads("600519", step3=empty3,
                                 file_entry={"__data": _good(), "fetched_at": ts})
        self.assertEqual(a["trace"]["fetch_status"], "empty")
        self.assertIn("本次未返回行业 PE", a["trace"]["reason"])
        self.assertNotIn("刷新失败", a["trace"]["reason"])

        self.assertEqual(b["calls"], 0)
        self.assertEqual(b["trace"]["fetch_status"], "not_attempted")
        self.assertEqual(b["trace"]["reason"], "本次未单独请求上游，当前展示已有旧行业 PE")
        self.assertNotIn("本次未返回", b["trace"]["reason"])
        self.assertNotIn("刷新失败", b["trace"]["reason"])

    def test_f04_three_way_reason_matrix(self):
        """failed / empty / not_attempted 三种回退文案两两不同（生产函数实测）。"""
        ts = time.time() - 500
        self.clear_mem()
        self.file_cache.clear()
        self.set_memory({"data": _good(), "time": ts})
        tr = {}
        p, _ = self.provider(step3=_Resp({}, status=500))
        with p:
            ds.get_industry_pe("600519", refresh=True, trace=tr)
        failed_text = tr["reason"]

        self.clear_mem()
        self.set_memory({"data": _good(), "time": ts})
        tr = {}
        p, _ = self.provider(step3=_Resp({"rc": 0, "data": {"total": 0, "diff": []}}))
        with p:
            ds.get_industry_pe("600519", refresh=True, trace=tr)
        empty_text = tr["reason"]

        _, b = self._two_threads("600519", step3=_Resp({}, status=500),
                                 file_entry={"__data": _good(), "fetched_at": ts})
        not_attempted_text = b["trace"]["reason"]

        self.assertIn("本次刷新失败", failed_text)
        self.assertIn("本次未返回行业 PE", empty_text)
        self.assertIn("本次未单独请求上游", not_attempted_text)
        self.assertEqual(len({failed_text, empty_text, not_attempted_text}), 3)


# ==================== G. 无值时的旧业务 source_label 必须与真实状态一致（r4）
class TestG_UnavailableSourceLabel(_TwoThreadHarness, Base):
    """source_label 字段名/类型/存在性/对象结构不变，只修与真实状态冲突的文案。"""

    PAYLOAD_KEYS = {"pe", "industry", "source", "source_label", "is_static",
                    "asof", "reason"}

    def _single(self, code, step1=None, step3=None):
        tr = {}
        p, _ = self.provider(step1=step1, step3=step3)
        with p:
            out = ds.get_industry_pe(code, trace=tr)
        return out, tr

    def _assert_shape(self, out):
        self.assertEqual(set(out), self.PAYLOAD_KEYS)
        self.assertEqual(out["source"], "unavailable")
        self.assertIsNone(out["pe"])
        self.assertFalse(out["is_static"])
        self.assertIsInstance(out["source_label"], str)
        self.assertTrue(out["source_label"])

    def test_g01_empty_none_label_is_not_failure(self):
        out, tr = self._single("600000", step1=_Resp(payload_step1(present=False)))
        self._assert_shape(out)
        self.assertEqual(tr["fetch_status"], "empty")
        self.assertEqual(tr["served_from"], "none")
        self.assertNotIn("失败", out["source_label"],
                         f"正常空返回被写成故障：{out['source_label']}")
        self.assertIn("未返回", out["source_label"])

    def test_g02_failed_none_label_still_says_failed(self):
        out, tr = self._single("600000", step1=_Resp({}, status=500))
        self._assert_shape(out)
        self.assertEqual(tr["fetch_status"], "failed")
        self.assertIn("失败", out["source_label"])

    def test_g03_not_attempted_none_label_says_not_requested(self):
        a, b = self._two_threads("600000", step3=_Resp({}, status=500))
        self.assertEqual(a["trace"]["fetch_status"], "failed")
        self.assertEqual(b["calls"], 0)
        self.assertEqual(b["trace"]["fetch_status"], "not_attempted")
        self._assert_shape(b["payload"])
        label = b["payload"]["source_label"]
        self.assertNotIn("失败", label, f"等待者没有请求上游：{label}")
        self.assertIn("未单独请求", label)

    def test_g04_static_map_untouched(self):
        """静态参考值不在本轮范围：数值、is_static、文案都不能变。"""
        out, tr = self._single("600519", step3=_Resp({}, status=500))
        self.assertEqual(out["pe"], 35)
        self.assertTrue(out["is_static"])
        self.assertEqual(out["source"], "static_map")
        self.assertIn("内置静态行业 PE", out["source_label"])
        self.assertEqual(tr["served_from"], "static_map")
