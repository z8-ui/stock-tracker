#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S3-7B S2 r1 → r2 复现脚本（P1-A 非有限金额 / P1-B asof 来源）。

用法（在目标代码树根目录）：
    python3 scripts/repro_s2_r2.py

它只使用受控报文，不访问网络。输出为 JSON 行，便于 r1/r2 两份日志逐项对照。
"""

import json
import math
import os
import sys
import tempfile
from unittest import mock

import requests

import data_service as d
from services.data.providers import eastmoney_flow as ef

IDX = ({"name": "上证指数", "code": "000001"},
       {"name": "深证成指", "code": "399001"})


class Resp:
    def __init__(self, text):
        self.text = text
        self.status_code = 200
        self.encoding = None


def snap(code, name, **over):
    row = {"f12": code, "f14": name, "f62": 5.0e8, "f66": 2.0e8,
           "f72": 3.0e8, "f78": 1.5e8, "f84": -6.5e8}
    row.update(over)
    return row


def flow_text(rows):
    return json.dumps({"data": {"diff": rows}})


def quote_text(when="20200102150000"):
    parts = [""] * 88
    parts[0], parts[1], parts[2], parts[3] = "1", "上证指数", "000001", "3649.18"
    parts[30], parts[32] = when, "-1.10"
    return "~".join(parts)


def finite(v):
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v))


def emit(**kw):
    print(json.dumps(kw, ensure_ascii=False, default=str, allow_nan=True))


def fresh_cache():
    d._CACHE_FILE = os.path.join(tempfile.mkdtemp(), "_data_cache.json")
    d._IN_MEMORY_CACHE.clear()
    d._IN_FLIGHT.clear()
    d._LAST_SUCCESS.clear()
    d._LEGACY_MIGRATION_AT.clear()
    d._market_status = lambda: ("交易中", True)


def provider_case(label, rows):
    p = ef.EastMoneyFlowProvider()
    with mock.patch.object(ef.requests, "get", return_value=Resp(flow_text(rows))):
        res = p.fetch(mode="market_snapshot", indices=IDX)
    total = (res.data or {}).get("total") if isinstance(res.data, dict) else None
    emit(case=label, layer="provider", status=res.status,
         completeness=(res.extra or {}).get("completeness"),
         main_force=(total or {}).get("main_force"),
         main_finite=finite((total or {}).get("main_force")),
         missing=(res.extra or {}).get("missing"))


def service_case(label, rows, when="20200102150000"):
    fresh_cache()

    def fake(url, params=None, **kw):
        if "gtimg" in url:
            return Resp(quote_text(when))
        return Resp(flow_text(rows))

    with mock.patch.object(d.requests, "get", side_effect=fake):
        trace = {}
        out = d.get_market_flow(trace=trace)
    cache = d._load_cache() if os.path.exists(d._CACHE_FILE) else {}
    entry = cache.get("market_flow") or {}
    meta = entry.get("meta") or {}
    emit(case=label, layer="service", served=trace.get("served"),
         flow_status=((trace.get("providers") or {}).get("flow") or {}).get("status"),
         main_force=(out or {}).get("main_force"),
         main_finite=finite((out or {}).get("main_force")) if out else None,
         date=(out or {}).get("date"),
         flow_asof=(out or {}).get("flow_asof", "<absent>"),
         meta_asof=meta.get("asof"),
         meta_asof_source=meta.get("asof_source"),
         cache_has_entry=bool(entry))


def main():
    bad_nan = [snap("000001", "上证指数"),
               snap("399001", "深证成指", f62="NaN")]
    provider_case("P1A_NaN", bad_nan)
    service_case("P1A_NaN", bad_nan)

    bad_inf = [snap("000001", "上证指数"),
               snap("399001", "深证成指", f62="Infinity")]
    provider_case("P1A_Inf", bad_inf)

    bad_bool = [snap("000001", "上证指数"),
                snap("399001", "深证成指", f62=True)]
    provider_case("P1A_Bool", bad_bool)

    good = [snap("000001", "上证指数"), snap("399001", "深证成指")]
    service_case("P1B_Asof", good, when="20200102150000")

    return 0


if __name__ == "__main__":
    sys.exit(main())
