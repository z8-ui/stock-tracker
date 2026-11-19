# -*- coding: utf-8 -*-
"""S3-5A 专项：东方财富行业 PE 三步链 Provider。

覆盖任务书 A–E 五组：
  A. S3-0 三份原始报文离线回放（不联网、不改 fixture）
  B. 600519（真实报文）/ 300750（确定性 Mock，明确标注）新旧实现数值对照
  C. 五类必测失败（step1 空 / step1 无 f127 / step2 无 BK / step3 空 diff / step3 PE<=0）
  D. 补充异常边界（HTTP 500、超时、坏 JSON、结构错、f9 类型、多 BK、代码不一致、非法代码、北交所）
  E. 缓存与业务回归（TTL 3600、refresh、静态降级、坏缓存淘汰、估值兼容）

原则：
  - 只调用生产代码（Provider / data_service.get_industry_pe），不复制解析逻辑来"自证"。
    唯一例外是 B 组用来做对照的 `legacy_chain()`：那是**迁移前实现**的逐行复刻，
    存在的意义正是与新实现比数值，不是被测对象。
  - fixture 只读；SHA256 现场核对。
  - 网络一律 Mock：本文件不产生任何真实请求。
"""

import hashlib
import json
import math
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import data_service as ds
from services.data.providers import eastmoney_industry_pe as pe_mod

FIX = os.path.join(ROOT, "tests", "fixtures", "s3_0")
STEP1 = "em_industry_pe_step1_stock"
STEP2 = "em_industry_pe_step2_suggest"
STEP3 = "em_industry_pe_step3_ulist"


# --------------------------------------------------------------------- 工具
def fixture_path(key):
    return os.path.join(FIX, f"{key}.raw")


def fixture_text(key):
    with open(fixture_path(key), encoding="utf-8") as f:
        return f.read()


def fixture_sha(key):
    return hashlib.sha256(open(fixture_path(key), "rb").read()).hexdigest()


def meta(key):
    with open(os.path.join(FIX, f"{key}.meta.json"), encoding="utf-8") as f:
        return json.load(f)


class _Resp:
    """最小 requests.Response 替身：只要 status_code / json()。"""

    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)

    def json(self):
        if isinstance(self._payload, str):
            return json.loads(self._payload)      # 非法 JSON 时自然 raise ValueError
        return self._payload


def boom(exc):
    return exc


def seq(*items):
    """按顺序返回 items（_Resp 或异常）；返回 (fake_get, calls)。"""
    queue = list(items)
    calls = []

    def fake_get(url, params=None, **kwargs):
        calls.append({"url": url, "params": dict(params or {}), "timeout": kwargs.get("timeout")})
        if not queue:
            raise AssertionError(f"意料之外的额外请求：{url}")
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return fake_get, calls


def replay_router(**overrides):
    """按 URL 关键字路由到 fixture 或给定报文；返回 (fake_get, calls)。"""
    mapping = {
        "stock/get": overrides.get("step1", _Resp(fixture_text(STEP1))),
        "suggest/get": overrides.get("step2", _Resp(fixture_text(STEP2))),
        "ulist.np/get": overrides.get("step3", _Resp(fixture_text(STEP3))),
    }
    calls = []

    def fake_get(url, params=None, **kwargs):
        calls.append({"url": url, "params": dict(params or {})})
        for key, resp in mapping.items():
            if key in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        raise AssertionError(f"未预期的 URL：{url}")

    return fake_get, calls


def payload_step1(industry="白酒Ⅱ", present=True, f57="600519"):
    data = {"f57": f57}
    if present:
        data["f127"] = industry
    return {"rc": 0, "data": data}


def payload_step2(codes=("BK1277",), names=None):
    rows = []
    for i, code in enumerate(codes):
        rows.append({"Code": code, "Name": (names or [None] * len(codes))[i] or f"板块{i}",
                     "Classify": "BK", "QuoteID": f"90.{code}"})
    return {"QuotationCodeTable": {"Data": rows, "Status": 0, "TotalCount": len(rows)}}


def payload_step3(f9=2274, bk="BK1277", f12=None, include_f9=True):
    rec = {"f12": f12 if f12 is not None else bk, "f14": "白酒Ⅱ"}
    if include_f9:
        rec["f9"] = f9
    return {"rc": 0, "data": {"total": 1, "diff": [rec]}}


def run_chain(step1=None, step2=None, step3=None, stock="600519"):
    """跑完整三步链，返回 ProviderResult。"""
    fake, calls = replay_router(
        step1=_Resp(payload_step1()) if step1 is None else step1,
        step2=_Resp(payload_step2()) if step2 is None else step2,
        step3=_Resp(payload_step3()) if step3 is None else step3,
    )
    with mock.patch.object(pe_mod.requests, "get", side_effect=fake):
        res = pe_mod.EastMoneyIndustryPEProvider().fetch(stock)
    return res, calls


def legacy_chain(raw1, raw2, raw3):
    """迁移前 `data_service.get_industry_pe.fetch()` 的逐行复刻（只用于数值对照）。

    刻意保留旧实现的写法，包括 `value or 0` 之外的 `if not pe or pe <= 0`。
    """
    d = (raw1 or {}).get("data") or {}
    ind_name = d.get("f127")
    if not ind_name:
        return None
    data = ((raw2 or {}).get("QuotationCodeTable") or {}).get("Data") or []
    bk = next((it.get("Code") for it in data
               if str(it.get("Code") or "").startswith("BK")), None)
    if not bk:
        return None
    diff = (raw3 or {}).get("data") or {}
    diff = diff.get("diff") or []
    if not diff:
        return None
    pe = diff[0].get("f9")
    if not pe or pe <= 0:
        return None
    return round(pe / 100, 2)


_TRUE_PROVIDER_CALL = ds._providers.call
_TRUE_CACHED_GET = ds._cached_get


def isolate_caches(testcase):
    """把 data_service 的缓存与交易时段状态隔离成本测试专用。

    另外把被别的用例漏下的 Mock 换回真实方法，并让后台 SWR 同步执行：
    测试进程里不留活线程，避免"下一个用例被上一轮的后台刷新打中"。
    """
    if isinstance(ds._providers.call, mock.Mock):
        ds._providers.call = _TRUE_PROVIDER_CALL
    if isinstance(ds._cached_get, mock.Mock):
        ds._cached_get = _TRUE_CACHED_GET

    def sync_spawn(cache_key, fetcher, validate_fn, meta_fn=None):
        value = fetcher()
        if value is not None and (validate_fn is None or validate_fn(value)):
            ts = ds.time.time()
            ds._IN_MEMORY_CACHE[cache_key] = {"data": value, "time": ts}
            ds._LAST_SUCCESS[cache_key] = ts
            ds._cache_update(cache_key, value, ts)

    testcase._patches = [
        mock.patch.object(ds, "_spawn_refresh", side_effect=sync_spawn),
        mock.patch.object(ds, "_load_cache", return_value={}),
        mock.patch.object(ds, "_load_cache_strict", return_value={}),
        mock.patch.object(ds, "_save_cache", return_value=True),
        mock.patch.object(ds, "_cache_update", return_value=True),
        mock.patch.object(ds, "_market_status", return_value=("交易中", True)),
    ]
    for p in testcase._patches:
        p.start()
    testcase.addCleanup(lambda: [p.stop() for p in testcase._patches])
    for key in list(ds._IN_MEMORY_CACHE):
        if key.startswith("industry_pe_"):
            ds._IN_MEMORY_CACHE.pop(key, None)
            ds._LAST_SUCCESS.pop(key, None)
    testcase.addCleanup(lambda: [ds._IN_MEMORY_CACHE.pop(k, None) for k in list(ds._IN_MEMORY_CACHE)
                                 if k.startswith("industry_pe_")])


# ============================================================ A. 原始报文回放
class TestA_FixtureReplay(unittest.TestCase):
    def test_a1_three_fixture_sha256_match_meta(self):
        for key in (STEP1, STEP2, STEP3):
            self.assertEqual(fixture_sha(key), meta(key)["sha256"],
                             f"{key} 的 SHA256 与 meta 不一致（fixture 被改动过）")

    def test_a2_replay_success_three_steps(self):
        res, calls = run_chain()
        self.assertEqual(res.status, "success")
        self.assertEqual(len(calls), 3, "三步链必须恰好三次请求")
        self.assertEqual(res.data["industry"], "白酒Ⅱ")
        self.assertEqual(res.data["bk_code"], "BK1277")
        self.assertEqual(res.data["pe_raw"], 2274)
        self.assertEqual(res.data["pe"], 22.74)
        self.assertEqual(res.data["f9_scale"], 100)
        self.assertEqual(res.data["selected_reason"], "only_bk")

    def test_a3_f9_divide_by_100_exactly_once(self):
        res, _ = run_chain()
        self.assertAlmostEqual(res.data["pe"] * 100, 2274, places=6)
        self.assertNotEqual(res.data["pe"], 2274)          # 漏除 100
        self.assertNotEqual(res.data["pe"], 0.2274)        # 多除 100
        self.assertEqual(res.data["f9_scale"], 100)

    def test_a4_request_order_and_params(self):
        _, calls = run_chain()
        self.assertIn("push2.eastmoney.com/api/qt/stock/get", calls[0]["url"])
        self.assertIn("searchapi.eastmoney.com/api/suggest/get", calls[1]["url"])
        self.assertIn("push2.eastmoney.com/api/qt/ulist.np/get", calls[2]["url"])
        self.assertEqual(calls[0]["params"], {"secid": "1.600519", "fields": "f57,f127"})
        self.assertEqual(calls[1]["params"], {"input": "白酒Ⅱ", "type": "14", "count": "5"})
        self.assertEqual(calls[2]["params"], {"secids": "90.BK1277", "fields": "f12,f14,f9"})

    def test_a5_asof_not_fabricated(self):
        res, _ = run_chain()
        self.assertEqual(res.asof, "", "接口不给行业 PE 时间，不得用当前时间顶替")

    def test_a6_steps_recorded_in_notes(self):
        res, _ = run_chain()
        joined = " | ".join(res.notes)
        self.assertIn("step1:白酒Ⅱ", joined)
        self.assertIn("step2:BK1277", joined)
        self.assertIn("f9_scale:100", joined)
        self.assertEqual(res.extra.get("steps_done"), 3)

    def test_a7_fixture_files_untouched_after_replay(self):
        before = {k: fixture_sha(k) for k in (STEP1, STEP2, STEP3)}
        run_chain()
        after = {k: fixture_sha(k) for k in (STEP1, STEP2, STEP3)}
        self.assertEqual(before, after)


# ========================================================== B. 两只股票对照
class TestB_TwoStocks(unittest.TestCase):
    def test_b1_600519_fixture_old_vs_new(self):
        raw1, raw2, raw3 = (json.loads(fixture_text(k)) for k in (STEP1, STEP2, STEP3))
        old = legacy_chain(raw1, raw2, raw3)
        res, _ = run_chain()
        new = res.data["pe"]
        print(f"\n[B1 真实报文] 600519 | 行业={res.data['industry']} | BK={res.data['bk_code']} "
              f"| 原始f9={res.data['pe_raw']} | 归一化={new} | 旧={old} | 新={new} | 差异={new - old:+.4f}")
        self.assertEqual(old, 22.74)
        self.assertEqual(new, old)

    def test_b2_300750_mock_old_vs_new(self):
        """300750 没有 S3-0 原始报文：用确定性 Mock（电池/BK1033/f9=1850），标记 MOCK。"""
        s1, s2, s3 = (payload_step1("电池", f57="300750"),
                      payload_step2(("BK1033",), ("电池",)),
                      payload_step3(1850, "BK1033"))
        old = legacy_chain(s1, s2, s3)
        res, calls = run_chain(_Resp(s1), _Resp(s2), _Resp(s3), stock="300750")
        new = res.data["pe"]
        print(f"\n[B2 MOCK，非真实报文] 300750 | 行业=电池 | BK=BK1033 | 原始f9=1850 "
              f"| 归一化={new} | 旧={old} | 新={new} | 差异={new - old:+.4f}"
              f" | secid={calls[0]['params']['secid']}")
        self.assertEqual(res.status, "success")
        self.assertEqual(new, old)
        self.assertEqual(new, 18.5)
        self.assertEqual(calls[0]["params"]["secid"], "0.300750")


# ======================================================= C. 五类必测失败
class TestC_FiveRequiredFailures(unittest.TestCase):
    def test_c1_step1_empty_result(self):
        res, calls = run_chain(_Resp({"rc": 0, "data": {}}))
        self.assertEqual(res.status, "empty")
        self.assertEqual(res.error["step"], 1)
        self.assertEqual(len(calls), 1, "第 1 步就没有行业，不能继续请求第 2、3 步")

    def test_c1b_step1_data_null(self):
        res, _ = run_chain(_Resp({"rc": 0, "data": None}))
        self.assertEqual(res.status, "empty")
        self.assertEqual(res.error["step"], 1)

    def test_c2_step1_no_f127_field(self):
        res, _ = run_chain(_Resp(payload_step1(present=False)))
        self.assertEqual(res.status, "empty")
        self.assertEqual(res.error["step"], 1)
        self.assertEqual(res.error["field"], "f127")
        self.assertIn("f127", res.error["message"])

    def test_c2b_step1_f127_empty_string(self):
        res, _ = run_chain(_Resp(payload_step1(industry="")))
        self.assertEqual(res.status, "empty")
        self.assertEqual(res.error["step"], 1)
        self.assertEqual(res.error["field"], "f127")

    def test_c3_step2_no_bk_candidate(self):
        res, _ = run_chain(step2=_Resp(payload_step2(("600519", "SH600519"))))
        self.assertEqual(res.status, "empty")
        self.assertEqual(res.error["step"], 2)
        self.assertIn("BK", res.error["message"])
        self.assertEqual(res.error.get("candidates"), 2, "必须记录候选数量")
        self.assertIn("600519", res.error.get("codes") or [])

    def test_c3b_step2_data_null(self):
        res, _ = run_chain(step2=_Resp({"QuotationCodeTable": {"Data": None}}))
        self.assertEqual(res.status, "empty")
        self.assertEqual(res.error["step"], 2)

    def test_c3c_step2_data_empty_list(self):
        res, _ = run_chain(step2=_Resp({"QuotationCodeTable": {"Data": []}}))
        self.assertEqual(res.status, "empty")
        self.assertEqual(res.error["step"], 2)

    def test_c4_step3_empty_diff(self):
        res, _ = run_chain(step3=_Resp({"rc": 0, "data": {"total": 0, "diff": []}}))
        self.assertEqual(res.status, "empty")
        self.assertEqual(res.error["step"], 3)
        self.assertIn("diff", res.error["message"])

    def test_c4b_step3_diff_null(self):
        res, _ = run_chain(step3=_Resp({"rc": 0, "data": {"diff": None}}))
        self.assertEqual(res.status, "empty")
        self.assertEqual(res.error["step"], 3)

    def test_c5_step3_pe_non_positive(self):
        for bad in (-5, 0):
            with self.subTest(f9=bad):
                res, _ = run_chain(step3=_Resp(payload_step3(bad)))
                self.assertEqual(res.status, "empty")
                self.assertEqual(res.error["step"], 3)
                self.assertEqual(res.error["field"], "f9")
                self.assertEqual(res.error["raw_f9"], bad)

    # ---- 业务降级：静态表命中 / 未命中 ----
    def test_c6_business_static_fallback_when_chain_empty(self):
        isolate_caches(self)
        fake, _ = replay_router(step1=_Resp({"rc": 0, "data": {}}))
        with mock.patch.object(pe_mod.requests, "get", side_effect=fake):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 35)
        self.assertTrue(out["is_static"])
        self.assertEqual(out["source"], "static_map")
        diag = ds.get_industry_pe_diagnostic()
        self.assertEqual(diag["status"], "empty")
        self.assertEqual(diag["error"]["step"], 1)

    def test_c7_business_no_static_no_value(self):
        isolate_caches(self)
        fake, _ = replay_router(step1=_Resp({"rc": 0, "data": {}}))
        with mock.patch.object(pe_mod.requests, "get", side_effect=fake):
            out = ds.get_industry_pe("600000")      # 不在 INDUSTRY_PE_MAP 里
        self.assertIsNone(out["pe"])
        self.assertFalse(out["is_static"])
        self.assertEqual(out["source"], "unavailable")
        self.assertTrue(out["reason"])
        self.assertIn("600000", ds.get_industry_pe_diagnostic()["stock_code"] or "")

    def test_c8_static_value_never_cached_as_dynamic(self):
        isolate_caches(self)
        fake, _ = replay_router(step1=_Resp({"rc": 0, "data": {}}))
        with mock.patch.object(pe_mod.requests, "get", side_effect=fake):
            ds.get_industry_pe("600519")
        self.assertNotIn("industry_pe_600519", ds._IN_MEMORY_CACHE,
                         "静态参考值不能被写进动态 PE 缓存")

    def test_c9_five_failures_each_has_step(self):
        """五类失败都要能答出"第几步 + 原因"，不允许吞成裸 None。"""
        cases = {
            "step1_empty": (_Resp({"rc": 0, "data": {}}), 1, "empty"),
            "step1_no_f127": (_Resp(payload_step1(present=False)), 1, "empty"),
            "step2_no_bk": (_Resp(payload_step2(("600519",))), 2, "empty"),
            "step3_empty": (_Resp({"rc": 0, "data": {"diff": []}}), 3, "empty"),
            "step3_pe0": (_Resp(payload_step3(-1)), 3, "empty"),
        }
        for name, (resp, step, status) in cases.items():
            with self.subTest(case=name):
                kw = {f"step{step}": resp}
                res, _ = run_chain(**kw)
                self.assertEqual(res.status, status)
                self.assertEqual(res.error["step"], step)
                self.assertTrue(res.error["message"])
                self.assertIsNone(res.data)


# ==================================================== D. 补充异常边界
class TestD_ExtraBoundaries(unittest.TestCase):
    def test_d1_http_500_each_step(self):
        for step in (1, 2, 3):
            with self.subTest(step=step):
                res, _ = run_chain(**{f"step{step}": _Resp({"x": 1}, status=500)})
                self.assertEqual(res.status, "failed")
                self.assertEqual(res.error["step"], step)
                self.assertEqual(res.error["http_status"], 500)
                self.assertIn("HTTP 500", res.error["message"])

    def test_d2_timeout_each_step(self):
        import requests as _rq
        for step in (1, 2, 3):
            with self.subTest(step=step):
                res, _ = run_chain(**{f"step{step}": _rq.Timeout("slow")})
                self.assertEqual(res.status, "failed")
                self.assertEqual(res.error["step"], step)
                self.assertIn(res.error["type"], ("ProviderTimeout",))
                self.assertIn("超时", res.error["message"])

    def test_d3_network_error_each_step(self):
        import requests as _rq
        for step in (1, 2, 3):
            with self.subTest(step=step):
                res, _ = run_chain(**{f"step{step}": _rq.ConnectionError("reset")})
                self.assertEqual(res.status, "failed")
                self.assertEqual(res.error["step"], step)
                self.assertEqual(res.error["type"], "ProviderNetworkError")

    def test_d4_invalid_json_each_step(self):
        for step in (1, 2, 3):
            with self.subTest(step=step):
                res, _ = run_chain(**{f"step{step}": _Resp("{not json")})
                self.assertEqual(res.status, "failed")
                self.assertEqual(res.error["step"], step)
                self.assertIn("JSON", res.error["message"])

    def test_d5_unexpected_structures(self):
        cases = [
            ("step1_data_list", {"step1": _Resp({"data": []})}, 1),
            ("step1_not_dict", {"step1": _Resp([1, 2])}, 1),
            ("step2_data_str", {"step2": _Resp({"QuotationCodeTable": {"Data": "abc"}})}, 2),
            ("step2_table_missing", {"step2": _Resp({"foo": 1})}, 2),
            ("step3_diff_dict", {"step3": _Resp({"data": {"diff": {"a": 1}}})}, 3),
            ("step3_rows_not_dict", {"step3": _Resp({"data": {"diff": ["x"]}})}, 3),
        ]
        for name, kw, step in cases:
            with self.subTest(case=name):
                res, _ = run_chain(**kw)
                self.assertEqual(res.status, "failed", f"{name} 结构错不能报 empty")
                self.assertEqual(res.error["step"], step)

    def test_d6_f9_string_numeric_accepted(self):
        res, _ = run_chain(step3=_Resp(payload_step3("2274")))
        self.assertEqual(res.status, "success")
        self.assertEqual(res.data["pe"], 22.74)

    def test_d7_f9_invalid_string_rejected(self):
        res, _ = run_chain(step3=_Resp(payload_step3("abc")))
        self.assertEqual(res.status, "failed")
        self.assertEqual(res.error["field"], "f9")
        self.assertIn("不是数值", res.error["message"])

    def test_d8_f9_non_finite_rejected(self):
        for bad in (float("nan"), float("inf"), float("-inf"), "1e309", "Infinity", "NaN"):
            with self.subTest(f9=bad):
                res, _ = run_chain(step3=_Resp(payload_step3(bad)))
                self.assertEqual(res.status, "failed")
                self.assertEqual(res.error["step"], 3)
                self.assertEqual(res.error["field"], "f9")
                self.assertIn("有限", res.error["message"])

    def test_d9_f9_missing_vs_null(self):
        res, _ = run_chain(step3=_Resp(payload_step3(include_f9=False)))
        self.assertEqual(res.status, "failed", "记录里没有 f9 键 = 结构缺失")
        self.assertEqual(res.error["field"], "f9")

        res2, _ = run_chain(step3=_Resp(payload_step3(None)))
        self.assertEqual(res2.status, "empty", "f9=null = 有记录但没有 PE 值")
        self.assertEqual(res2.error["field"], "f9")

    def test_d10_bk_code_mismatch_rejected(self):
        res, _ = run_chain(step3=_Resp(payload_step3(2274, bk="BK1277", f12="BK9999")))
        self.assertEqual(res.status, "failed")
        self.assertEqual(res.error["step"], 3)
        self.assertEqual(res.error["field"], "f12")
        self.assertEqual(res.error["expected"], "BK1277")
        self.assertIn("BK9999", res.error["actual"])

    def test_d11_multiple_bk_picks_first_and_records(self):
        res, _ = run_chain(step2=_Resp(payload_step2(("BK0001", "BK1277"))),
                           step3=_Resp(payload_step3(2274, bk="BK0001")))
        self.assertEqual(res.status, "success")
        self.assertEqual(res.data["bk_code"], "BK0001")
        self.assertEqual(res.data["selected_reason"], "first_bk")
        self.assertEqual(res.data["candidates"], 2)

    def test_d12_illegal_stock_code(self):
        fake, calls = replay_router()
        with mock.patch.object(pe_mod.requests, "get", side_effect=fake):
            res = pe_mod.EastMoneyIndustryPEProvider().fetch("ABC")
        self.assertEqual(res.status, "failed")
        self.assertIn("非法股票代码", res.error["message"])
        self.assertEqual(calls, [], "非法代码不该发出任何请求")

    def test_d13_beijing_stock_uses_normalizers(self):
        s1, s2, s3 = (payload_step1("电池", f57="920001"),
                      payload_step2(("BK1033",), ("电池",)),
                      payload_step3(1850, "BK1033"))
        fake, calls2 = replay_router(step1=_Resp(s1), step2=_Resp(s2), step3=_Resp(s3))
        with mock.patch.object(pe_mod.requests, "get", side_effect=fake):
            res2 = pe_mod.EastMoneyIndustryPEProvider().fetch("920001")
        self.assertEqual(res2.status, "success")
        self.assertEqual(calls2[0]["params"]["secid"], "0.920001",
                         "北交所必须由 normalizers 判定，不能 startswith(('6','9'))")

    def test_d14_error_payload_is_json_safe(self):
        res, _ = run_chain(step1=_Resp({"data": None}))
        json.dumps(res.error, ensure_ascii=False, allow_nan=False)   # 不能有 NaN/Inf
        self.assertEqual(res.error["provider"], "eastmoney_industry_pe")

    def test_d15_no_unbounded_retry(self):
        """每一步只请求一次：失败立刻停，不会重试或继续下一步。"""
        for step, n in ((1, 1), (2, 2), (3, 3)):
            with self.subTest(step=step):
                res, calls = run_chain(**{f"step{step}": _Resp({"x": 1}, status=500)})
                self.assertEqual(res.status, "failed")
                self.assertEqual(len(calls), n)


# ================================================ E. 缓存 / 业务回归
class TestE_CacheAndBusiness(unittest.TestCase):
    def setUp(self):
        isolate_caches(self)

    def _replay(self, **kw):
        fake, calls = replay_router(**kw)
        return mock.patch.object(pe_mod.requests, "get", side_effect=fake), calls

    def test_e1_network_success_then_cache_hit(self):
        ctx, calls = self._replay()
        with ctx:
            first = ds.get_industry_pe("600519")
            second = ds.get_industry_pe("600519")
        self.assertEqual(first["pe"], 22.74)
        self.assertEqual(second["pe"], 22.74)
        self.assertEqual(len(calls), 3, "第二次必须命中缓存，不得再打上游")

    def test_e2_ttl_and_force_mapping(self):
        ctx, _ = self._replay()
        with ctx, mock.patch.object(ds, "_cached_get", wraps=ds._cached_get) as spy:
            ds.get_industry_pe("600519")
            kwargs = spy.call_args.kwargs
            self.assertEqual(kwargs["ttl"], 3600)
            self.assertFalse(kwargs["force"])
            spy.reset_mock()
            ds.get_industry_pe("600519", refresh=True)
            self.assertTrue(spy.call_args.kwargs["force"], "refresh=True 必须映射到 force=True")

    def test_e3_refresh_bypasses_cache(self):
        ctx, calls = self._replay()
        with ctx:
            ds.get_industry_pe("600519")
            ds.get_industry_pe("600519", refresh=True)
        self.assertEqual(len(calls), 6, "refresh=True 必须重新走一遍三步链")

    def test_e4_cache_key_unchanged(self):
        ctx, _ = self._replay()
        with ctx:
            ds.get_industry_pe("600519")
        self.assertIn("industry_pe_600519", ds._IN_MEMORY_CACHE, "缓存键必须仍是 industry_pe_{code}")

    def test_e5_failed_chain_does_not_write_success_cache(self):
        ctx, _ = self._replay(step1=_Resp({"rc": 0, "data": {}}))
        with ctx:
            out = ds.get_industry_pe("600519")
        self.assertTrue(out["is_static"])
        self.assertNotIn("industry_pe_600519", ds._IN_MEMORY_CACHE)

    def test_e6_legacy_unnormalized_cache_is_rejected(self):
        """旧缓存里存了 2274（忘了除以 100）时必须淘汰重抓，而不是直接返回。"""
        ds._IN_MEMORY_CACHE["industry_pe_600519"] = {
            "data": {"pe": 2274, "industry": "白酒Ⅱ", "source": "eastmoney", "is_static": False},
            "time": ds.time.time(),
        }
        ctx, calls = self._replay()
        with ctx:
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 22.74, "坏缓存必须被淘汰后重抓")
        self.assertEqual(len(calls), 3)
        diag = ds.get_industry_pe_diagnostic()
        self.assertTrue(diag.get("cache_rejected"), "必须留下'坏缓存被拒'的事实")
        self.assertEqual(diag.get("bad_pe"), 2274)
        self.assertEqual(diag.get("status"), "success", "重抓成功后状态应为 success")

    def test_e7_legacy_non_finite_cache_is_rejected(self):
        for bad in (float("inf"), float("nan"), "22.74"):
            with self.subTest(bad=bad):
                ds._IN_MEMORY_CACHE["industry_pe_600519"] = {
                    "data": {"pe": bad, "industry": "白酒Ⅱ"}, "time": ds.time.time()}
                ctx, _ = self._replay()
                with ctx:
                    out = ds.get_industry_pe("600519")
                self.assertEqual(out["pe"], 22.74)
                ds._IN_MEMORY_CACHE.pop("industry_pe_600519", None)

    def test_e8_valuation_uses_dynamic_industry_pe(self):
        ctx, _ = self._replay()
        quote = {"pe": 30.0, "pb": 3.0, "price": 1000.0, "name": "贵州茅台"}
        with ctx, mock.patch.object(ds, "get_stock_quote", return_value=quote):
            val = ds.get_stock_valuation("600519")
        self.assertFalse(val["industry_pe_is_static"])
        self.assertAlmostEqual(val["industry_pe"], 22.74, places=2)
        self.assertAlmostEqual(val["deviation_pe"], round((30 - 22.74) / 22.74 * 100, 1), places=1)

    def test_e9_valuation_flags_static_industry_pe(self):
        ctx, _ = self._replay(step1=_Resp({"rc": 0, "data": {}}))
        quote = {"pe": 30.0, "pb": 3.0, "price": 1000.0, "name": "贵州茅台"}
        with ctx, mock.patch.object(ds, "get_stock_quote", return_value=quote):
            val = ds.get_stock_valuation("600519")
        self.assertTrue(val["industry_pe_is_static"])
        self.assertEqual(val["industry_pe"], 35)
        self.assertEqual(val["industry_name"], "未知")

    def test_e10_dashboard_compat_after_failure(self):
        ctx, _ = self._replay(step3=_Resp({"rc": 0, "data": {"diff": []}}))
        with ctx:
            out = ds.get_industry_pe("300750")
        self.assertTrue(out["is_static"])
        self.assertEqual(out["source"], "static_map")
        self.assertEqual(out["pe"], 40)
        self.assertIn("静态", out["source_label"])
        self.assertEqual(ds.get_industry_pe_diagnostic()["error"]["step"], 3)

    def test_e11_intrinsic_value_untouched(self):
        fin = {"report_date": "2026-09-30", "eps": 51.53, "bps": 216.949629787912,
               "revenue": 133283652508.95, "revenue_yoy": 1.817946648268,
               "net_profit": None, "profit_yoy": -0.2465, "roe": None,
               "notice_date": "2026-10-31", "report_name": "2026三季报"}
        quote = {"code": "600519", "pe": 25.0, "price": 1500.0}
        ind = {"pe": 25.0, "industry": "白酒Ⅱ", "source": "eastmoney",
               "source_label": "东方财富行业板块动态 PE（实时接口）", "is_static": False}
        with mock.patch.object(ds, "get_latest_financials", return_value=fin), \
             mock.patch.object(ds, "get_industry_pe", return_value=ind):
            out = ds.estimate_intrinsic_value(quote)
        self.assertAlmostEqual(out["intrinsic_value"], 1374.14, places=2,
                               msg="估值公式不得因行业 PE 迁移而变化")

    def test_e12_other_stocks_isolated(self):
        ctx, calls = self._replay()
        with ctx:
            a = ds.get_industry_pe("600519")
            calls.clear()
            b = ds.get_industry_pe("300750")
        self.assertEqual(a["pe"], 22.74)
        self.assertEqual(b["pe"], 22.74)      # fixture 回的也是 600519 的链路，但走的是另一把 key
        self.assertEqual(len(calls), 3, "不同股票各自独立缓存，不共享 industry_pe_600519")


if __name__ == "__main__":
    unittest.main(verbosity=2)


# ==================================================== F. 缓存交叉矩阵（r2）
class _CacheHarness:
    """真实 data_service.get_industry_pe + 受控的三层缓存环境。

    只替换 IO 与时钟，不替换业务函数：
      - _load_cache/_save_cache/_cache_update 用内存字典模拟 _data_cache.json；
      - _market_status 指定交易时段；
      - _spawn_refresh 同步执行并记录（用 Event 证明被调用，不靠 sleep）。
    """

    def __init__(self, case, memory=None, file=None, trading=True):
        self.case = case
        self.file = dict(file or {})
        self.refreshes = []
        self.refresh_barrier = __import__("threading").Event()
        self.saved = 0

        def load():
            return dict(self.file)

        def save(cache_dict):
            self.file.clear()
            self.file.update(cache_dict)
            self.saved += 1
            return True

        def update(key, value, fetched_at, meta=None, drop_meta=False):
            self.file[key] = {"__data": value, "fetched_at": fetched_at}
            self.saved += 1
            return True

        def spawn(cache_key, fetcher, validate_fn, meta_fn=None):
            self.refreshes.append(cache_key)
            value = fetcher()
            if value is not None and (validate_fn is None or validate_fn(value)):
                now = ds.time.time()
                ds._IN_MEMORY_CACHE[cache_key] = {"data": value, "time": now}
                ds._LAST_SUCCESS[cache_key] = now
                self.file[cache_key] = {"__data": value, "fetched_at": now}
            self.refresh_barrier.set()

        self._patches = [
            mock.patch.object(ds, "_load_cache", side_effect=load),
            mock.patch.object(ds, "_load_cache_strict", side_effect=load),
            mock.patch.object(ds, "_save_cache", side_effect=save),
            mock.patch.object(ds, "_cache_update", side_effect=update),
            mock.patch.object(ds, "_market_status",
                              return_value=(("交易中", True) if trading else ("已收盘", False))),
            mock.patch.object(ds, "_spawn_refresh", side_effect=spawn),
        ]
        for p in self._patches:
            p.start()
            case.addCleanup(p.stop)

        for k in list(ds._IN_MEMORY_CACHE):
            if k.startswith("industry_pe_"):
                ds._IN_MEMORY_CACHE.pop(k, None)
                ds._LAST_SUCCESS.pop(k, None)
        case.addCleanup(self.cleanup)
        if memory is not None:
            ds._IN_MEMORY_CACHE["industry_pe_600519"] = memory

    def cleanup(self):
        for k in list(ds._IN_MEMORY_CACHE):
            if k.startswith("industry_pe_"):
                ds._IN_MEMORY_CACHE.pop(k, None)
                ds._LAST_SUCCESS.pop(k, None)


def _good(pe=22.74, ts=None, **extra):
    d = {"pe": pe, "industry": "白酒Ⅱ", "source": "eastmoney",
         "source_label": "东方财富行业板块动态 PE（实时接口）", "is_static": False}
    d.update(extra)
    return d


def _file_entry(payload, fetched_at=None):
    return {"__data": payload, "fetched_at": fetched_at}


class TestF_CacheLayerMatrix(unittest.TestCase):
    """GPT 要求的 10 行缓存交叉矩阵 + 分层淘汰 + 有界请求。"""

    def _provider(self, counter, result=None, fail=False):
        """计数版 Provider：返回成功数据或 failed。"""
        def call(name, *args, **kwargs):
            counter["n"] += 1
            from services.data.base import ProviderResult
            if fail:
                return ProviderResult(None, "eastmoney_industry_pe", "failed", "", ds.time.time(),
                                      False, {"step": 3, "message": "mock failed"})
            data = dict(result or _good(pe_raw=2274, f9_scale=100, industry="白酒Ⅱ",
                                        bk_code="BK1277", pe=22.74))
            return ProviderResult(data, "eastmoney_industry_pe", "success", "", ds.time.time(), False, None)
        return mock.patch.object(ds._providers, "call", side_effect=call)

    # 1) 坏内存 + 好文件 + 交易中 + failed
    def test_f1_bad_memory_good_file_trading_failed(self):
        old_ts = ds.time.time() - 7200
        h = _CacheHarness(self, memory={"data": _good(float("inf")), "time": ds.time.time()},
                          file={"industry_pe_600519": _file_entry(_good(22.74), old_ts)},
                          trading=True)
        counter = {"n": 0}
        with self._provider(counter, fail=True):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 22.74, "合法文件必须被使用")
        self.assertFalse(out["is_static"])
        self.assertEqual(counter["n"], 1, "只允许一次 Provider 调用")
        self.assertNotIn("industry_pe_600519", ds._IN_MEMORY_CACHE, "非法内存应被淘汰")
        self.assertIn("industry_pe_600519", h.file, "合法文件不得被误删")
        self.assertFalse(out.get("_fallback") == "network")
        self.assertAlmostEqual(out["_asof"], old_ts, places=3, msg="必须保留文件原始抓取时间")
        self.assertTrue(out["_stale"])

    # 2) 好内存 + 坏文件 + 休市 + failed
    def test_f2_good_memory_bad_file_closed_failed(self):
        mem_ts = ds.time.time() - 3600 * 5
        h = _CacheHarness(self, memory={"data": _good(22.74), "time": mem_ts},
                          file={"industry_pe_600519": _file_entry(_good(float("inf")), ds.time.time())},
                          trading=False)
        counter = {"n": 0}
        with self._provider(counter, fail=True):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 22.74, "合法内存必须能安全回退，而不是掉到静态 35")
        self.assertFalse(out["is_static"])
        self.assertEqual(out.get("_fallback"), "memory")
        self.assertTrue(out["_stale"])
        self.assertAlmostEqual(out["_asof"], mem_ts, places=3)
        self.assertIn("industry_pe_600519", ds._IN_MEMORY_CACHE, "合法内存不得被误删")
        self.assertNotIn("industry_pe_600519", h.file, "非法文件应被淘汰")
        self.assertEqual(counter["n"], 0, "休市已有合法内存时不应再打上游")

    # 3) 两层都坏 + 交易中 + failed
    def test_f3_both_bad_static(self):
        h = _CacheHarness(self, memory={"data": _good(float("nan")), "time": ds.time.time()},
                          file={"industry_pe_600519": _file_entry(_good(float("inf")), ds.time.time())},
                          trading=True)
        counter = {"n": 0}
        with self._provider(counter, fail=True):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 35)
        self.assertTrue(out["is_static"])
        self.assertEqual(counter["n"], 1, "坏内存被摘除后只应有一次同步重抓")
        self.assertNotIn("industry_pe_600519", ds._IN_MEMORY_CACHE)
        self.assertNotIn("industry_pe_600519", h.file)
        json.dumps(out, ensure_ascii=False, allow_nan=False)

    # 4) 两层都好 + 休市 + 不请求
    def test_f4_both_good_closed_file_priority(self):
        mem_ts, file_ts = ds.time.time() - 60, ds.time.time() - 300
        h = _CacheHarness(self, memory={"data": _good(20.0), "time": mem_ts},
                          file={"industry_pe_600519": _file_entry(_good(21.5), file_ts)},
                          trading=False)
        counter = {"n": 0}
        with self._provider(counter, fail=True):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 21.5, "休市仍以文件快照为优先（行为不变）")
        self.assertAlmostEqual(out["_asof"], file_ts, places=3)
        self.assertEqual(counter["n"], 0)

    # 5) 好且过期内存 + 好文件 + 交易中 + success → 正常 SWR
    def test_f5_expired_good_memory_normal_swr(self):
        old_ts = ds.time.time() - 3600 * 2
        h = _CacheHarness(self, memory={"data": _good(20.0), "time": old_ts},
                          file={"industry_pe_600519": _file_entry(_good(21.5), old_ts)},
                          trading=True)
        counter = {"n": 0}
        with self._provider(counter):
            out = ds.get_industry_pe("600519")
            self.assertTrue(h.refresh_barrier.wait(2), "过期合法内存必须触发后台 SWR")
            again = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 20.0, "SWR 先返回旧值")
        self.assertEqual(counter["n"], 1, "后台刷新只允许一次 Provider 调用")
        self.assertEqual(h.refreshes, ["industry_pe_600519"])
        self.assertEqual(again["pe"], 22.74, "刷新后的新值应可供下一次请求使用")
        self.assertEqual(counter["n"], 1, "第二次请求命中刷新后的缓存，不再打上游")

    # 6) 坏且过期内存 + 无文件 + 交易中 + failed → 不得双请求
    def test_f6_expired_bad_memory_no_double_fetch(self):
        old_ts = ds.time.time() - 3600 * 2
        h = _CacheHarness(self, memory={"data": _good(float("inf")), "time": old_ts},
                          file={}, trading=True)
        counter = {"n": 0}
        with self._provider(counter, fail=True):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 35)
        self.assertEqual(counter["n"], 1, "过期坏内存不得既 SWR 又同步重抓")
        self.assertEqual(h.refreshes, [], "坏内存不允许作为 SWR 旧值")

    # 7) 坏内存 + 好文件 + 上游 success
    def test_f7_recover_real_value(self):
        _CacheHarness(self, memory={"data": _good(float("inf")), "time": ds.time.time()},
                      file={"industry_pe_600519": _file_entry(_good(22.74), ds.time.time() - 30)},
                      trading=True)
        counter = {"n": 0}
        with self._provider(counter, result=_good(23.5, pe_raw=2350, f9_scale=100)):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 23.5, "恢复时应返回真实动态 PE，而不是静态值")
        self.assertFalse(out["is_static"])
        self.assertTrue(ds.get_industry_pe_diagnostic().get("cache_rejected"))

    # 8) 好内存 + 坏文件 + success
    def test_f8_good_memory_bad_file_success_no_misdelete(self):
        _CacheHarness(self, memory={"data": _good(20.0), "time": ds.time.time() - 60},
                      file={"industry_pe_600519": _file_entry(_good("22.74"), ds.time.time())},
                      trading=True)
        counter = {"n": 0}
        with self._provider(counter):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 20.0, "交易时段有效内存直接命中，行为不变")
        self.assertEqual(counter["n"], 0, "内存命中不增加上游请求")
        self.assertIn("industry_pe_600519", ds._IN_MEMORY_CACHE)

    # 9) 好内存 + 坏文件 + refresh=True + failed
    def test_f9_refresh_failed_memory_fallback(self):
        mem_ts = ds.time.time() - 600
        _CacheHarness(self, memory={"data": _good(22.74), "time": mem_ts},
                      file={"industry_pe_600519": _file_entry(_good(float("inf")), ds.time.time())},
                      trading=True)
        counter = {"n": 0}
        with self._provider(counter, fail=True):
            out = ds.get_industry_pe("600519", refresh=True)
        self.assertEqual(out["pe"], 22.74, "refresh 失败不能掉到静态 35")
        self.assertEqual(out.get("_fallback"), "memory")
        self.assertAlmostEqual(out["_asof"], mem_ts, places=3)
        self.assertEqual(counter["n"], 1, "refresh 已抓过一次，不得再二次抓")

    # 10) 无缓存 + failed
    def test_f10_no_cache(self):
        _CacheHarness(self, memory=None, file={}, trading=True)
        counter = {"n": 0}
        with self._provider(counter, fail=True):
            hit = ds.get_industry_pe("600519")
            miss = ds.get_industry_pe("600000")
        self.assertEqual(hit["pe"], 35)
        self.assertTrue(hit["is_static"])
        self.assertIsNone(miss["pe"])
        self.assertEqual(miss["source"], "unavailable")
        self.assertEqual(counter["n"], 2)

    # 11) 不影响其它 key
    def test_f11_other_keys_untouched(self):
        h = _CacheHarness(self, memory={"data": _good(float("inf")), "time": ds.time.time()},
                          file={"industry_pe_600519": _file_entry(_good(float("inf")), ds.time.time()),
                                "fin_600519": _file_entry({"eps": 51.53}, 123),
                                "sector_flow": _file_entry({"dates": ["x"]}, 456),
                                "__data_meta__": _file_entry({"k": "v"}, 789)},
                          trading=True)
        counter = {"n": 0}
        with self._provider(counter, fail=True):
            ds.get_industry_pe("600519")
        for key in ("fin_600519", "sector_flow", "__data_meta__"):
            self.assertIn(key, h.file, f"{key} 不应被行业 PE 的清理波及")

    # 12) 静态值不入动态缓存
    def test_f12_static_never_cached(self):
        h = _CacheHarness(self, memory=None, file={}, trading=True)
        counter = {"n": 0}
        with self._provider(counter, fail=True):
            ds.get_industry_pe("600519")
        self.assertNotIn("industry_pe_600519", ds._IN_MEMORY_CACHE)
        self.assertNotIn("industry_pe_600519", h.file)


# ======================================== G. 高 PE 与来源可证明性（r2）
class TestG_HighPeAndProvenance(unittest.TestCase):
    def setUp(self):
        isolate_caches(self)

    def _provider(self, counter, f9, fail=False):
        def call(name, *args, **kwargs):
            counter["n"] += 1
            from services.data.base import ProviderResult
            if fail:
                return ProviderResult(None, "eastmoney_industry_pe", "failed", "",
                                      ds.time.time(), False, {"step": 3})
            data = {"pe": round(f9 / 100, 2), "pe_raw": f9, "f9_scale": 100,
                    "industry": "白酒Ⅱ", "bk_code": "BK1277",
                    "source": "eastmoney",
                    "source_label": "东方财富行业板块动态 PE（实时接口）",
                    "is_static": False}
            return ProviderResult(data, "eastmoney_industry_pe", "success", "",
                                  ds.time.time(), False, None)
        return mock.patch.object(ds._providers, "call", side_effect=call)

    def test_g1_provider_2274(self):
        res, _ = run_chain()
        self.assertEqual(res.data["pe"], 22.74)
        self.assertEqual(res.data["pe"], res.data["pe_raw"] / 100)

    def test_g2_provider_55001_is_legal(self):
        res, _ = run_chain(step3=_Resp(payload_step3(55001)))
        self.assertEqual(res.status, "success", "550.01 必须解析成功")
        self.assertEqual(res.data["pe"], 550.01)

    def test_g3_high_pe_not_replaced_by_static(self):
        counter = {"n": 0}
        with self._provider(counter, 55001):
            out = ds.get_industry_pe("600519")       # 600519 有静态 35
        self.assertEqual(out["pe"], 550.01, "合法高 PE 不得被静态参考替换")
        self.assertFalse(out["is_static"])
        self.assertEqual(out["source"], "eastmoney")

    def test_g4_high_pe_no_static_stock(self):
        counter = {"n": 0}
        with self._provider(counter, 55001):
            out = ds.get_industry_pe("600000")       # 无静态表
        self.assertEqual(out["pe"], 550.01)
        self.assertFalse(out["is_static"])

    def test_g5_legacy_2274_suspicious_refetch(self):
        ds._IN_MEMORY_CACHE["industry_pe_600519"] = {
            "data": _good(2274), "time": ds.time.time()}
        counter = {"n": 0}
        with self._provider(counter, 2222):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 22.22, "可疑旧值应重抓，而不是直接用 2274")
        self.assertEqual(counter["n"], 1)
        diag = ds.get_industry_pe_diagnostic()
        self.assertEqual(diag.get("problem"), "legacy_unscaled_suspicious")
        self.assertEqual(diag.get("bad_pe"), 2274)

    def test_g6_legacy_2274_upstream_failed_not_returned(self):
        ds._IN_MEMORY_CACHE["industry_pe_600519"] = {
            "data": _good(2274), "time": ds.time.time()}
        counter = {"n": 0}
        with self._provider(counter, 0, fail=True):
            out = ds.get_industry_pe("600519")
        self.assertNotEqual(out["pe"], 2274, "可疑旧值绝不能当动态 PE 返回")
        self.assertTrue(out["is_static"])
        self.assertEqual(out["pe"], 35)
        self.assertEqual(counter["n"], 1)

    def test_g7_legacy_22_74_still_readable(self):
        ds._IN_MEMORY_CACHE["industry_pe_600519"] = {
            "data": _good(22.74), "time": ds.time.time() - 60}
        counter = {"n": 0}
        with self._provider(counter, 0):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 22.74)
        self.assertEqual(counter["n"], 0, "旧格式合法值不应触发重抓")

    def test_g8_new_format_high_pe_cache_ok(self):
        ds._IN_MEMORY_CACHE["industry_pe_600519"] = {
            "data": _good(550.01, pe_raw=55001, f9_scale=100), "time": ds.time.time() - 60}
        counter = {"n": 0}
        with self._provider(counter, 0):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 550.01)
        self.assertEqual(counter["n"], 0, "能自证口径的高 PE 缓存不需要重抓")

    def test_g9_consistent_large_value_accepted(self):
        ds._IN_MEMORY_CACHE["industry_pe_600519"] = {
            "data": _good(2274.0, pe_raw=227400, f9_scale=100), "time": ds.time.time() - 60}
        counter = {"n": 0}
        with self._provider(counter, 0):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 2274.0, "pe_raw/scale 自证一致就应接受，不按经验阈值拒绝")

    def test_g10_unit_mismatch_cache_rejected(self):
        ds._IN_MEMORY_CACHE["industry_pe_600519"] = {
            "data": _good(2274.0, pe_raw=2274, f9_scale=100), "time": ds.time.time() - 60}
        counter = {"n": 0}
        with self._provider(counter, 2222):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 22.22)
        self.assertEqual(counter["n"], 1)
        self.assertEqual(ds.get_industry_pe_diagnostic().get("problem"), "unit_mismatch")

    def test_g11_dynamic_equals_raw_over_100(self):
        for f9 in (2274, 55001, 1):
            with self.subTest(f9=f9):
                counter = {"n": 0}
                ds._IN_MEMORY_CACHE.pop("industry_pe_600519", None)
                with self._provider(counter, f9):
                    out = ds.get_industry_pe("600519")
                self.assertAlmostEqual(out["pe"], round(f9 / 100, 2), places=2)


# ================================ H. 来源字段必须证明 f9/100（r3）
class TestH_ProvenanceScale(unittest.TestCase):
    """f9_scale 必须等于接口口径 100；不完整/自造 scale 都不算自证。"""

    def setUp(self):
        isolate_caches(self)

    def test_h1_2274_scale100_ok(self):
        self.assertTrue(ds._industry_pe_provenance_ok({"pe": 22.74, "pe_raw": 2274, "f9_scale": 100}))
        self.assertTrue(ds._industry_pe_cache_ok({"pe": 22.74, "pe_raw": 2274, "f9_scale": 100}))

    def test_h2_55001_scale100_ok(self):
        self.assertTrue(ds._industry_pe_provenance_ok({"pe": 550.01, "pe_raw": 55001, "f9_scale": 100}))

    def test_h3_227400_scale100_ok(self):
        self.assertTrue(ds._industry_pe_provenance_ok({"pe": 2274.0, "pe_raw": 227400, "f9_scale": 100}))

    def test_h4_scale1_rejected(self):
        bad = {"pe": 2274, "pe_raw": 2274, "f9_scale": 1}
        self.assertFalse(ds._industry_pe_provenance_ok(bad))
        self.assertFalse(ds._industry_pe_cache_ok(bad))

    def test_h5_scale10_rejected(self):
        self.assertFalse(ds._industry_pe_provenance_ok({"pe": 227.4, "pe_raw": 2274, "f9_scale": 10}))

    def test_h6_scale1000_rejected(self):
        self.assertFalse(ds._industry_pe_provenance_ok({"pe": 2.274, "pe_raw": 2274, "f9_scale": 1000}))

    def test_h7_bool_scale_rejected(self):
        self.assertFalse(ds._industry_pe_provenance_ok({"pe": 22.74, "pe_raw": 2274, "f9_scale": True}))

    def test_h8_non_finite_scale_rejected(self):
        for bad in (float("inf"), float("-inf"), float("nan"), "Infinity", "NaN"):
            with self.subTest(scale=bad):
                self.assertFalse(ds._industry_pe_provenance_ok(
                    {"pe": 22.74, "pe_raw": 2274, "f9_scale": bad}))

    def test_h9_partial_provenance_not_proof(self):
        self.assertFalse(ds._industry_pe_provenance_ok({"pe": 22.74, "pe_raw": 2274}))
        self.assertFalse(ds._industry_pe_provenance_ok({"pe": 22.74, "f9_scale": 100}))
        self.assertFalse(ds._industry_pe_cache_ok({"pe": 22.74, "pe_raw": 2274}))

    def test_h10_legacy_no_fields_compatible(self):
        # 两个来源字段都缺失 = 旧格式，继续按 pe<=500 可读
        self.assertIsNone(ds._industry_pe_provenance_ok({"pe": 22.74}))
        self.assertTrue(ds._industry_pe_cache_ok({"pe": 22.74}))
        self.assertEqual(ds._industry_pe_cache_problem({"pe": 2274}),
                         "legacy_unscaled_suspicious")

    def test_h11_scale1_cache_rejected_with_real_call(self):
        """GPT 复现场景：pe=2274/raw=2274/scale=1 不得被当成合法动态 PE。"""
        ds._IN_MEMORY_CACHE["industry_pe_600519"] = {
            "data": {"pe": 2274, "pe_raw": 2274, "f9_scale": 1,
                     "industry": "白酒Ⅱ", "source": "eastmoney", "is_static": False},
            "time": ds.time.time() - 60,
        }
        counter = {"n": 0}

        def call(name, *a, **k):
            counter["n"] += 1
            from services.data.base import ProviderResult
            return ProviderResult({"pe": 22.22, "pe_raw": 2222, "f9_scale": 100,
                                   "industry": "白酒Ⅱ", "source": "eastmoney",
                                   "is_static": False},
                                  "eastmoney_industry_pe", "success", "", ds.time.time(), False, None)

        with mock.patch.object(ds._providers, "call", side_effect=call):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 22.22, "错误 scale 的缓存必须被拒绝并重抓")
        self.assertEqual(counter["n"], 1)
        self.assertEqual(ds.get_industry_pe_diagnostic().get("problem"), "unit_mismatch")
        ds._IN_MEMORY_CACHE.pop("industry_pe_600519", None)

    def test_h12_scale1_upstream_failed_not_used(self):
        ds._IN_MEMORY_CACHE["industry_pe_600519"] = {
            "data": {"pe": 2274, "pe_raw": 2274, "f9_scale": 1, "is_static": False},
            "time": ds.time.time() - 60,
        }
        counter = {"n": 0}

        def call(name, *a, **k):
            counter["n"] += 1
            from services.data.base import ProviderResult
            return ProviderResult(None, "eastmoney_industry_pe", "failed", "", ds.time.time(),
                                  False, {"step": 3})

        with mock.patch.object(ds._providers, "call", side_effect=call):
            out = ds.get_industry_pe("600519")
        self.assertNotEqual(out["pe"], 2274)
        self.assertTrue(out["is_static"])
        self.assertEqual(counter["n"], 1)
        ds._IN_MEMORY_CACHE.pop("industry_pe_600519", None)


# ====================== I. 极大整数 / 溢出不得逃逸（r3）
class TestI_OverflowSafe(unittest.TestCase):

    def setUp(self):
        isolate_caches(self)
    def test_i1_cache_pe_10_400_rejected(self):
        self.assertFalse(ds._industry_pe_value_ok({"pe": 10 ** 400}))
        self.assertFalse(ds._industry_pe_cache_ok({"pe": 10 ** 400}))

    def test_i2_provider_f9_10_400_failed_step3(self):
        res, _ = run_chain(step3=_Resp(payload_step3(10 ** 400)))
        self.assertEqual(res.status, "failed")
        self.assertEqual(res.error["step"], 3)
        self.assertEqual(res.error["field"], "f9")
        self.assertIn("浮点", res.error["message"])
        self.assertEqual(res.data, None)

    def test_i3_provider_f9_1e9999_failed_step3(self):
        res, _ = run_chain(step3=_Resp(payload_step3("1e9999")))
        self.assertEqual(res.status, "failed")
        self.assertEqual(res.error["step"], 3)
        self.assertEqual(res.error["field"], "f9")

    def test_i4_provider_f9_infinity_failed_step3(self):
        res, _ = run_chain(step3=_Resp(payload_step3(float("inf"))))
        self.assertEqual(res.status, "failed")
        self.assertEqual(res.error["step"], 3)
        self.assertEqual(res.error["field"], "f9")

    def test_i5_provider_normal_values_ok(self):
        for f9, pe in ((2274, 22.74), (55001, 550.01)):
            with self.subTest(f9=f9):
                res, _ = run_chain(step3=_Resp(payload_step3(f9)))
                self.assertEqual(res.status, "success")
                self.assertEqual(res.data["pe"], pe)

    def test_i6_memory_huge_upstream_failed(self):
        ds._IN_MEMORY_CACHE["industry_pe_600519"] = {
            "data": {"pe": 10 ** 400, "is_static": False}, "time": ds.time.time()}
        counter = {"n": 0}

        def call(name, *a, **k):
            counter["n"] += 1
            from services.data.base import ProviderResult
            return ProviderResult(None, "eastmoney_industry_pe", "failed", "", ds.time.time(),
                                  False, {"step": 3})

        with mock.patch.object(ds._providers, "call", side_effect=call):
            out = ds.get_industry_pe("600519")     # 不得抛 OverflowError
        self.assertEqual(out["pe"], 35)
        self.assertTrue(out["is_static"])
        json.dumps(out, ensure_ascii=False, allow_nan=False)
        self.assertEqual(counter["n"], 1)
        ds._IN_MEMORY_CACHE.pop("industry_pe_600519", None)

    def test_i7_file_huge_upstream_failed(self):
        h = _CacheHarness(self, memory=None,
                          file={"industry_pe_600519": _file_entry({"pe": 10 ** 400}, ds.time.time())},
                          trading=True)
        counter = {"n": 0}

        def call(name, *a, **k):
            counter["n"] += 1
            from services.data.base import ProviderResult
            return ProviderResult(None, "eastmoney_industry_pe", "failed", "", ds.time.time(),
                                  False, {"step": 3})

        with mock.patch.object(ds._providers, "call", side_effect=call):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 35)
        self.assertTrue(out["is_static"])
        json.dumps(out, ensure_ascii=False, allow_nan=False)
        self.assertNotIn("industry_pe_600519", h.file, "坏文件应按分层策略淘汰")

    def test_i8_huge_memory_good_file_not_misdeleted(self):
        old_ts = ds.time.time() - 7200
        h = _CacheHarness(self,
                          memory={"data": {"pe": 10 ** 400, "is_static": False}, "time": ds.time.time()},
                          file={"industry_pe_600519": _file_entry(
                              {"pe": 22.74, "pe_raw": 2274, "f9_scale": 100,
                               "is_static": False, "industry": "白酒Ⅱ"}, old_ts)},
                          trading=True)
        counter = {"n": 0}

        def call(name, *a, **k):
            counter["n"] += 1
            from services.data.base import ProviderResult
            return ProviderResult(None, "eastmoney_industry_pe", "failed", "", ds.time.time(),
                                  False, {"step": 3})

        with mock.patch.object(ds._providers, "call", side_effect=call):
            out = ds.get_industry_pe("600519")
        self.assertEqual(out["pe"], 22.74, "合法文件必须保留并可用")
        self.assertIn("industry_pe_600519", h.file)
        self.assertNotIn("industry_pe_600519", ds._IN_MEMORY_CACHE)
        self.assertAlmostEqual(out["_asof"], old_ts, places=3)
        self.assertEqual(counter["n"], 1)

    def test_i9_business_result_strict_json(self):
        ds._IN_MEMORY_CACHE["industry_pe_600519"] = {
            "data": {"pe": 10 ** 400}, "time": ds.time.time()}
        counter = {"n": 0}

        def call(name, *a, **k):
            counter["n"] += 1
            from services.data.base import ProviderResult
            return ProviderResult(None, "eastmoney_industry_pe", "empty", "", ds.time.time(),
                                  False, {"step": 1})

        with mock.patch.object(ds._providers, "call", side_effect=call):
            out = ds.get_industry_pe("600000")
        json.dumps(out, ensure_ascii=False, allow_nan=False)
        self.assertIsNone(out["pe"])
        ds._IN_MEMORY_CACHE.pop("industry_pe_600519", None)
