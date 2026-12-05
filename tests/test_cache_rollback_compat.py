"""X10：旧代码（S3-6 验收 commit 8d0cdfb）实际读取 v2 缓存与 schema=1 镜像。

要求（GPT r1 复审 P1-D）：
  * 不重新实现类似的 `_fingerprint/_meta_trust`，直接执行基线 commit 的原文件；
  * 不只比较两个 hash 字符串，要让旧代码真正走一遍读缓存/读元数据/data_meta。

做法：`tests/fixtures/s3_6_data_service_8d0cdfb.py` 是从
`git show 8d0cdfb37d2b409ea5e271d463b3f1afdcdc45de:data_service.py` 原样导出的
基线文件（SHA256 固定校验），以独立模块名加载后指向新代码写出的缓存文件。
"""

import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import data_service as d                                  # noqa: E402
from services.data import cache_envelope as ce            # noqa: E402

FIXTURE = os.path.join(ROOT, "tests", "fixtures", "s3_6_data_service_8d0cdfb.py")
BASELINE_SHA256 = "5080d52e7bcc1f1b4464ee40217e162cad82abfe35bb341b20588b7f16e264c5"


def _load_s36_module(path=FIXTURE):
    spec = importlib.util.spec_from_file_location("s36_ref_data_service", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestBaselineFixture(unittest.TestCase):
    def test_fixture_is_verbatim_baseline(self):
        with open(FIXTURE, "rb") as fh:
            blob = fh.read()
        self.assertEqual(hashlib.sha256(blob).hexdigest(), BASELINE_SHA256,
                         "旧代码 fixture 被改动过，X10 证据失效")

    def test_git_object_matches_fixture_when_available(self):
        try:
            import subprocess
            out = subprocess.run(
                ["git", "show", "8d0cdfb37d2b409ea5e271d463b3f1afdcdc45de:data_service.py"],
                cwd=ROOT, capture_output=True, check=True)
        except Exception as exc:                     # 无 git/无该对象：fixture 仍是证据
            self.skipTest("git baseline object unavailable: %s" % exc)
        self.assertEqual(hashlib.sha256(out.stdout).hexdigest(), BASELINE_SHA256,
                         "工作区 fixture 与基线 commit 不一致")


class TestX10OldCodeReadsV2(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_file = d._CACHE_FILE
        d._CACHE_FILE = os.path.join(self.tmp.name, "_data_cache.json")
        d._IN_MEMORY_CACHE.clear()
        d._LAST_SUCCESS.clear()
        with d._CACHE_LOCK:
            d._IN_FLIGHT.clear()
        self.old = _load_s36_module()
        self.old._CACHE_FILE = d._CACHE_FILE
        self.rows = [{"code": "BK%04d" % i, "name": "板块%d" % i,
                      "change": 1.0 + i, "flow": 2.0 + i} for i in range(6)]
        self.ts = time.time() - 30
        self.entry = ce.build_entry(
            "sector_flow", self.rows, self.ts, source="eastmoney_sector",
            params={"mode": "flow"},
            meta={"completeness": "complete", "rows": len(self.rows),
                  "total": len(self.rows), "asof": "2026-11-17",
                  "asof_source": "provider"})
        self.mirror = ce.build_mirror_v1(self.entry)
        with open(d._CACHE_FILE, "w", encoding="utf-8") as fh:
            json.dump({"sector_flow": self.entry, "__data_meta__": {
                "sector_flow": self.mirror}}, fh, ensure_ascii=False)

    def tearDown(self):
        d._CACHE_FILE = self._old_file
        d._IN_MEMORY_CACHE.clear()
        d._LAST_SUCCESS.clear()
        with d._CACHE_LOCK:
            d._IN_FLIGHT.clear()
        self.tmp.cleanup()

    def test_old_payload_and_meta_trust_pass(self):
        payload, fetched_at = self.old._cache_payload("sector_flow")
        self.assertEqual(payload, self.rows, "旧 _cache_payload 读不到 v2 __data")
        self.assertAlmostEqual(float(fetched_at), self.ts, places=3)
        record = self.old._meta_record("sector_flow")
        self.assertEqual(record["schema"], 1, "旧代码必须读到 schema=1 镜像")
        self.assertEqual(record["data_hash"], ce.data_hash(self.rows))
        self.assertEqual(self.old._meta_trust(record, payload, fetched_at), "ok",
                         "旧 _meta_trust 的 schema/hash/时间校验必须通过")

    def test_old_data_meta_reports_complete_and_not_fake_success(self):
        payload, fetched_at = self.old._cache_payload("sector_flow")
        meta = self.old.data_meta("sector_flow", served_from="file",
                                  trace={"version": fetched_at}, data=payload)
        self.assertEqual(meta["meta_status"], "ok")
        self.assertEqual(meta["completeness"], "complete")
        self.assertEqual(meta["rows"], len(self.rows))
        self.assertEqual(meta["total"], len(self.rows))
        # 历史版本不能冒充本次请求成功
        self.assertEqual(meta["fetch_status"], "not_attempted")
        self.assertEqual(meta["asof"], "2026-11-17")

    def test_old_cached_get_returns_same_business_value(self):
        self.old._market_status = lambda: ("周末休市", False)
        self.old._IN_MEMORY_CACHE.clear()
        self.old._IN_FLIGHT.clear()
        trace = {}
        value = self.old._cached_get(
            "sector_flow", lambda: (_ for _ in ()).throw(AssertionError("旧代码不应打上游")),
            source="eastmoney_sector", ttl=60, trace=trace)
        self.assertEqual(value, self.rows, "旧 _cached_get 读 v2 的业务值必须一致")
        self.assertEqual(trace.get("served"), "file")
        self.assertAlmostEqual(float(trace.get("version")), self.ts, places=3)

    def test_old_code_ignores_unknown_version_entries_safely(self):
        """未知版本：旧代码按老语义读 __data（不会崩），新代码则拒绝返回业务值。"""
        with open(d._CACHE_FILE, "w", encoding="utf-8") as fh:
            json.dump({"sector_flow": {"__data": self.rows, "v": 3}}, fh)
        payload, _ = self.old._cache_payload("sector_flow")
        self.assertEqual(payload, self.rows)          # 旧代码容忍
        new = ce.read_entry({"__data": self.rows, "v": 3}, "sector_flow",
                            {"mode": "flow"})
        self.assertEqual(new.status, ce.READ_UNSUPPORTED_VERSION)
        self.assertIsNone(new.data, "新代码不得把未知版本当业务值返回")


if __name__ == "__main__":
    unittest.main()
