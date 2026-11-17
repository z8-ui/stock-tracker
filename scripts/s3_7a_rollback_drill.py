#!/usr/bin/env python3
"""S3-7A 回滚演练：用 S3-6 基线代码真实读取新代码写出的 v2 缓存。

流程（与 docs/V2.1_S3_7A_IMPLEMENTATION.md §回滚 对应）：

1. 当前（S3-7A）代码写出 v2 缓存 + schema=1 镜像，记录文件 SHA256；
2. 备份为 `_data_cache.json.bak-<UTC>`，校验备份 SHA256 与原件一致；
3. 以独立模块名加载 `tests/fixtures/s3_6_data_service_8d0cdfb.py`
   （= `git show 8d0cdfb:data_service.py`，SHA256 固定）；
4. 旧代码读 `_cache_payload` / `_meta_record` / `_meta_trust` / `data_meta` /
   `_cached_get`，比对业务值与元数据；
5. 输出 JSON 结论；任一断言失败 exit 1。

不删除任何缓存，不修改工作区缓存文件。
"""

import hashlib
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import data_service as d                                    # noqa: E402
from services.data import cache_envelope as ce              # noqa: E402

FIXTURE = os.path.join(ROOT, "tests", "fixtures", "s3_6_data_service_8d0cdfb.py")
BASELINE_SHA256 = "5080d52e7bcc1f1b4464ee40217e162cad82abfe35bb341b20588b7f16e264c5"

SECTOR = [{"code": "BK%04d" % i, "name": "板块%d" % i, "change": 1.0 + i,
           "flow": 2.0 + i} for i in range(6)]
FLOW = {"dates": ["2026-11-14", "2026-11-17"],
        "flows": {"super_large": [1.0, 2.0], "large": [0.5, 0.6],
                  "middle": [0.1, 0.2], "small": [-0.3, -0.4]},
        "unit": "亿元", "is_mock": False}


def sha256_file(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def load_old(path=FIXTURE):
    spec = importlib.util.spec_from_file_location("s36_rollback_ref", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    report = {"steps": [], "ok": False}
    tmp = tempfile.mkdtemp(prefix="s3_7a_rollback_")
    cache_file = os.path.join(tmp, "_data_cache.json")
    old_file = d._CACHE_FILE
    try:
        d._CACHE_FILE = cache_file
        d._IN_MEMORY_CACHE.clear()
        d._LAST_SUCCESS.clear()
        ts = time.time() - 60

        # 1) 新代码写 v2（两个 family：list + dict + scoped key）
        ok1 = d._cache_update(
            "sector_flow", SECTOR, ts,
            meta={"source": "eastmoney_sector", "completeness": "complete",
                  "rows": len(SECTOR), "total": len(SECTOR),
                  "asof": "2026-11-17", "asof_source": "provider"})
        ok2 = d._cache_update(
            "stockflow_hist_600519_d20", FLOW, ts,
            meta={"source": "eastmoney_flow", "completeness": "complete",
                  "rows": 2, "total": 2,
                  "asof": "2026-11-17", "asof_source": "provider"})
        raw = json.load(open(cache_file, encoding="utf-8"))
        report["steps"].append({
            "step": "new_code_wrote_v2", "ok": bool(ok1 and ok2),
            "keys": sorted(k for k in raw if k != "__data_meta__"),
            "sector_v": raw["sector_flow"]["v"],
            "flow_v": raw["stockflow_hist_600519_d20"]["v"],
            "mirror_keys": sorted(raw.get("__data_meta__", {})),
        })

        # 2) 备份 + SHA256
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        backup = cache_file + ".bak-" + stamp
        shutil.copy2(cache_file, backup)
        report["steps"].append({
            "step": "backup", "ok": sha256_file(cache_file) == sha256_file(backup),
            "backup": os.path.basename(backup),
            "sha256": sha256_file(cache_file)})

        # 3) 加载旧代码
        old = load_old()
        old_sha = sha256_file(FIXTURE)
        report["steps"].append({
            "step": "load_s36_baseline", "ok": old_sha == BASELINE_SHA256,
            "sha256": old_sha,
            "source": "git show 8d0cdfb:data_service.py"})
        old._CACHE_FILE = cache_file
        old._IN_MEMORY_CACHE.clear()
        old._IN_FLIGHT.clear()

        # 4) 旧代码读取
        payload, fetched_at = old._cache_payload("sector_flow")
        record = old._meta_record("sector_flow")
        trust = old._meta_trust(record, payload, fetched_at)
        meta = old.data_meta("sector_flow", served_from="file",
                             trace={"version": fetched_at}, data=payload)
        old._market_status = lambda: ("周末休市", False)
        value = old._cached_get("sector_flow",
                                lambda: (_ for _ in ()).throw(RuntimeError("no upstream")),
                                source="eastmoney_sector", ttl=60, trace={})
        flow_payload, flow_ts = old._cache_payload("stockflow_hist_600519_d20")
        flow_rec = old._meta_record("stockflow_hist_600519_d20")
        flow_trust = old._meta_trust(flow_rec, flow_payload, flow_ts)

        report["steps"].append({
            "step": "old_code_read_v2",
            "ok": (payload == SECTOR and trust == "ok" and value == SECTOR
                   and meta["meta_status"] == "ok"
                   and meta["completeness"] == "complete"
                   and meta["fetch_status"] == "not_attempted"
                   and flow_payload == FLOW and flow_trust == "ok"),
            "sector_data_equal": payload == SECTOR,
            "sector_meta_trust": trust,
            "sector_data_meta": {k: meta.get(k) for k in
                                 ("meta_status", "completeness", "fetch_status",
                                  "rows", "total", "asof")},
            "sector_cached_get_equal": value == SECTOR,
            "stockflow_data_equal": flow_payload == FLOW,
            "stockflow_meta_trust": flow_trust,
        })

        report["ok"] = all(step["ok"] for step in report["steps"])
        report["cache_file"] = cache_file
        return report
    finally:
        d._CACHE_FILE = old_file
        d._IN_MEMORY_CACHE.clear()
        d._LAST_SUCCESS.clear()


if __name__ == "__main__":
    result = main()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if result.get("ok") else 1)
