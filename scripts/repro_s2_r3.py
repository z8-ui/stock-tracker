#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S3-7B S2 r3 复现：旧 v1 market_flow 缓存的深层非有限数值。

用法（在目标代码树根目录）：
    python3 scripts/repro_s2_r3.py

受控报文，不访问网络。输出 JSON 行，便于 r2/r3 日志对照。
"""

import hashlib
import json
import os
import sys
import tempfile
import time
from unittest import mock

import requests

import chart_builder
import data_service as d

IDX = ({"name": "上证指数", "code": "000001"},
       {"name": "深证成指", "code": "399001"})


class Resp:
    def __init__(self, text):
        self.text = text
        self.status_code = 200
        self.encoding = None


def quote_text():
    parts = [""] * 88
    parts[0], parts[1], parts[2], parts[3] = "1", "上证指数", "000001", "3649.18"
    parts[30], parts[32] = "20261106150000", "-1.10"
    return "~".join(parts)


def base_cache(mutate):
    row = {"code": "000001", "name": "上证指数",
           "main_force": 5.0, "super_large": 2.0, "large_order": 3.0,
           "middle_order": 1.5, "small_order": -6.5, "partial": False}
    data = {
        "_flow_fields_v": 2, "_flow_available": True, "_flow_partial": False,
        "main_force": 5.0, "super_large": 2.0, "large_order": 3.0,
        "middle_order": 1.5, "small_order": -6.5,
        "date": "20261106", "flow_asof": "unknown",
        "index_name": "上证指数", "index_price": 3649.18,
        "index_change": -1.1,
        "configured_indices": ["000001", "399001"],
        "configured_names": ["上证指数", "深证成指"],
        "configured_index_coverage": "partial",
        "full_market_coverage": "unknown",
        "missing_indices": ["399001"], "missing_amount_indices": [],
        "duplicates": 0, "unexpected_indices": [],
        "indices": [row],
    }
    mutate(data)
    return data


def emit(**kw):
    print(json.dumps(kw, ensure_ascii=False, default=str, allow_nan=True))


def sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def run_case(label, mutate):
    tmp = tempfile.mkdtemp()
    d._CACHE_FILE = os.path.join(tmp, "_data_cache.json")
    d._IN_MEMORY_CACHE.clear()
    d._IN_FLIGHT.clear()
    d._LAST_SUCCESS.clear()
    d._LEGACY_MIGRATION_AT.clear()
    d._market_status = lambda: ("交易中", True)
    data = base_cache(mutate)
    with open(d._CACHE_FILE, "w", encoding="utf-8") as fh:
        json.dump({"market_flow": {"__data": data,
                                   "fetched_at": time.time() - 60}}, fh)
    before = sha(d._CACHE_FILE)
    calls = {"quote": 0, "flow": 0}

    def fake(url, params=None, **kw):
        if "gtimg" in url:
            calls["quote"] += 1
            return Resp(quote_text())
        calls["flow"] += 1
        raise requests.Timeout("flow down")

    trace = {}
    with mock.patch.object(d.requests, "get", side_effect=fake):
        out = d.get_market_flow(trace=trace)
    chart = chart_builder.build_market_flow_chart(out) if out else None
    try:
        json.dumps(out, allow_nan=False)
        strict_json = True
    except (TypeError, ValueError):
        strict_json = False
    nested = None
    if isinstance(out, dict):
        rows = out.get("indices") or []
        if rows and isinstance(rows[0], dict):
            nested = rows[0].get("main_force")
    emit(case=label, out_none=out is None,
         served=trace.get("served"),
         flow_status=((trace.get("providers") or {}).get("flow") or {}).get("status"),
         cache_rejected=trace.get("cache_rejected"),
         provider_calls=calls,
         nested_main=nested,
         index_price=((out or {}).get("index_price") if isinstance(out, dict) else None),
         chart_index_price=(chart or {}).get("index_price"),
         strict_json=strict_json,
         file_unchanged=(sha(d._CACHE_FILE) == before))


def main():
    def n9(data):
        data["indices"][0]["main_force"] = float("nan")

    def n11(data):
        data["index_price"] = float("nan")

    run_case("N9_indices_main_nan", n9)
    run_case("N11_index_price_nan", n11)
    return 0


if __name__ == "__main__":
    sys.exit(main())
