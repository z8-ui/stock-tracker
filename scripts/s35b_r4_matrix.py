#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S3-5B r4 反例复现矩阵（P1 同股并发 not_attempted / P2 source_label）

只用来"照镜子"：不做断言，打印生产 `get_industry_pe()` 的实际输出，
所以同一份脚本可以分别在修复前 / 修复后的代码上跑，直接对照。

用法：
    python3 scripts/s35b_r4_matrix.py            # 打印 JSON
    python3 scripts/s35b_r4_matrix.py --with-node # 额外用 Node 真实执行前端 view()

场景：
  p1_failed_file   同股并发：无内存 + 有合法旧文件缓存；A 的三步链第 3 步 500
  p1_failed_none   同股并发：无内存 + 无文件缓存；A 失败
  p1_empty_file    同股并发：A 的第 3 步"正常但空"（empty）
  p2_empty_none    empty + 无静态参考值（600000 不在静态表）
  p2_failed_none   failed + 无静态参考值

并发门控全部用 threading.Event：A 已进入 Provider 才放 B，B 已在
_inflight_acquire 等待才放 A，不靠 sleep 猜时序。
"""

import argparse
import json
import os
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import data_service as ds                                   # noqa: E402
import services.data.providers.eastmoney_industry_pe as pe_mod  # noqa: E402

OLD_TS = 1762900000.0          # 2026-11-11 左右的"旧缓存抓取时间"
GOOD_PE = 22.74
CODE_STATIC = "600519"         # 在 INDUSTRY_PE_MAP 内（静态 35）
CODE_PLAIN = "600000"          # 不在静态表内


class Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)

    def json(self):
        if isinstance(self._payload, str):
            return json.loads(self._payload)
        return self._payload


def payload_step1(industry: str | None = "白酒Ⅱ"):
    data: dict = {"f57": "x"}
    if industry is not None:
        data["f127"] = industry
    return {"rc": 0, "data": data}


def payload_step2():
    return {"QuotationCodeTable": {
        "Data": [{"Code": "BK1277", "Name": "板块", "Classify": "BK",
                  "QuoteID": "90.BK1277"}],
        "Status": 0, "TotalCount": 1}}


def payload_step3(f9=2274):
    rec: dict = {"f12": "BK1277", "f14": "白酒Ⅱ"}
    if f9 is not None:
        rec["f9"] = f9
    return {"rc": 0, "data": {"total": 1, "diff": [rec]}}


EMPTY_STEP3 = {"rc": 0, "data": {"total": 0, "diff": []}}


def good_payload():
    return {"pe": GOOD_PE, "industry": "白酒Ⅱ", "source": "eastmoney",
            "source_label": "东方财富行业板块动态 PE（实时接口）",
            "is_static": False, "bk_code": "BK1277",
            "pe_raw": int(round(GOOD_PE * 100)), "f9_scale": 100}


class Harness:
    """把文件缓存、交易时段、Provider 全部换成测试友好版本（不动生产分支）。"""

    def __init__(self):
        self.file_cache = {}
        self.calls_by_thread = {}
        self._lock = threading.Lock()
        self._patches = []
        self._real_call = ds._providers.call

    def __enter__(self):
        def load():
            return dict(self.file_cache)

        def save(cache_dict):
            self.file_cache.clear()
            self.file_cache.update(cache_dict)
            return True

        def update(key, value, fetched_at, meta=None, drop_meta=False):
            self.file_cache[key] = {"__data": value, "fetched_at": fetched_at}
            return True

        from unittest import mock
        self._patches = [
            mock.patch.object(ds, "_load_cache", side_effect=load),
            mock.patch.object(ds, "_save_cache", side_effect=save),
            mock.patch.object(ds, "_cache_update", side_effect=update),
            mock.patch.object(ds, "_market_status", return_value=("交易中", True)),
            mock.patch.object(ds._providers, "call", side_effect=self._counting_call),
            mock.patch.object(ds, "_inflight_acquire", side_effect=self._spy_acquire),
        ]
        for p in self._patches:
            p.start()
        self.clear_mem()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        self.clear_mem()
        self._real_call = ds._providers.call

    def clear_mem(self):
        ds._IN_FLIGHT.clear()
        for k in list(ds._IN_MEMORY_CACHE):
            if k.startswith("industry_pe_"):
                ds._IN_MEMORY_CACHE.pop(k, None)
                ds._LAST_SUCCESS.pop(k, None)

    # --- Provider 调用计数（按线程） ---
    def _counting_call(self, name, *a, **kw):
        tid = threading.get_ident()
        with self._lock:
            self.calls_by_thread[tid] = self.calls_by_thread.get(tid, 0) + 1
        return self._real_call(name, *a, **kw)

    # --- 观测"有人在等同一个 key" ---
    waiter_seen = None

    def _spy_acquire(self, cache_key):
        real = self._real_acquire
        evt, other = real(cache_key)
        if evt is None and self.waiter_seen is not None:
            self.waiter_seen.set()
        return evt, other

    _real_acquire = staticmethod(ds._inflight_acquire)


def _run_two_threads(harness, code, step1=None, step3=None, file_entry=None,
                     refresh=False):
    """A 先构建、B 等着共享构建；A 的结果由 step1/step3 决定。"""
    harness.clear_mem()
    harness.file_cache.clear()
    if file_entry is not None:
        harness.file_cache["industry_pe_" + code] = file_entry
    harness.waiter_seen = threading.Event()
    a_inside = threading.Event()
    release = threading.Event()
    out = {}

    def fake_get(url, params=None, **kwargs):
        if "stock/get" in url:
            a_inside.set()
            # A 卡在第一步，直到主线程确认 B 已在等同一个 key
            release.wait(5)
            return step1 if step1 is not None else Resp(payload_step1())
        if "suggest/get" in url:
            return Resp(payload_step2())
        return step3 if step3 is not None else Resp(payload_step3())

    def worker(tag, holder):
        tr = {}
        try:
            holder[tag] = {"payload": ds.get_industry_pe(code, refresh=refresh, trace=tr),
                           "trace": tr, "tid": threading.get_ident()}
        except Exception as e:               # 不能把异常吞成"看起来正常"
            holder[tag] = {"error": f"{type(e).__name__}: {e}", "trace": tr,
                           "tid": threading.get_ident()}

    from unittest import mock
    with mock.patch.object(pe_mod.requests, "get", side_effect=fake_get):
        th_a = threading.Thread(target=worker, args=("A", out), daemon=True)
        th_a.start()
        assert a_inside.wait(5), "A 未能进入 Provider"
        th_b = threading.Thread(target=worker, args=("B", out), daemon=True)
        th_b.start()
        assert harness.waiter_seen.wait(5), "B 未能进入 single-flight 等待"
        release.set()
        th_a.join(5)
        th_b.join(5)

    for tag in ("A", "B"):
        r = out.get(tag) or {"error": "线程未返回"}
        tid = r.get("tid")
        r["provider_calls"] = harness.calls_by_thread.get(tid, 0)
        r["skip_note"] = "empty 场景下第 3 步只打 1 次" if step3 is EMPTY_STEP3 else ""
    return out


def _single(harness, code, step1=None, refresh=False):
    from unittest import mock
    harness.clear_mem()
    harness.file_cache.clear()

    def fake_get(url, params=None, **kwargs):
        if "stock/get" in url:
            return step1 if step1 is not None else Resp(payload_step1())
        if "suggest/get" in url:
            return Resp(payload_step2())
        return Resp(payload_step3())

    tr = {}
    with mock.patch.object(pe_mod.requests, "get", side_effect=fake_get):
        payload = ds.get_industry_pe(code, refresh=refresh, trace=tr)
    return {"payload": payload, "trace": tr,
            "provider_calls": harness.calls_by_thread.get(threading.get_ident(), 0)}


def _view(**trace):
    """Node 真实执行 static/js/industry_pe_status.js 的 view()。"""
    js = ("const fs=require('fs');const p=%s;"
          "const sandbox={window:{}};"
          "new Function('window', fs.readFileSync(p,'utf8'))(sandbox.window);"
          "console.log(JSON.stringify(sandbox.window.industryPeStatus.view(%s)));")
    path = os.path.join(ROOT, "static", "js", "industry_pe_status.js")
    code = js % (json.dumps(path), json.dumps(trace, ensure_ascii=False))
    try:
        out = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=30)
        if out.returncode != 0:
            return {"error": out.stderr.strip()[:200]}
        return json.loads(out.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return {"error": str(e)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--with-node", action="store_true", help="额外执行前端 view()")
    ap.add_argument("--out", help="同时把 JSON 写到文件")
    args = ap.parse_args()

    old_entry = {"__data": good_payload(), "fetched_at": OLD_TS}
    report = {"old_ts": OLD_TS, "scenarios": {}}

    with Harness() as h:
        report["scenarios"]["p1_failed_file"] = _run_two_threads(
            h, CODE_STATIC, step3=Resp({}, status=500), file_entry=old_entry)

    with Harness() as h:
        report["scenarios"]["p1_failed_none"] = _run_two_threads(
            h, CODE_PLAIN, step3=Resp({}, status=500))

    with Harness() as h:
        report["scenarios"]["p1_empty_file"] = _run_two_threads(
            h, CODE_STATIC, step3=Resp(EMPTY_STEP3), file_entry=old_entry)

    with Harness() as h:
        report["scenarios"]["p2_empty_none"] = _single(
            h, CODE_PLAIN, step1=Resp(payload_step1(industry=None)))

    with Harness() as h:
        report["scenarios"]["p2_failed_none"] = _single(
            h, CODE_PLAIN, step1=Resp({}, status=500))

    if args.with_node:
        for name, sc in report["scenarios"].items():
            for tag in ("A", "B"):
                if tag in sc:
                    sc[tag]["frontend"] = _view(**sc[tag]["trace"])
            if "trace" in sc:
                sc["frontend"] = _view(**sc["trace"])

    text = json.dumps(report, ensure_ascii=False, indent=2, default=str)
    print(text)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
