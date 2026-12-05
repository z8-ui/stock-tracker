"""S3-7A Commit A：缓存信封 v2 编解码/识别/hash/镜像契约（离线）。

覆盖设计矩阵 C1–C10 的可离线部分与 r1 复审 P1-A/B/C/D：
  * classify：v3 / 缺 meta / meta=null / 错误 schema / bool 版本 / 普通业务 dict
  * data_hash 与 S3-6 `_fingerprint()` 逐字节一致（合法 JSON）
  * build_entry fail closed：null 数据、缺失抓取时间、Mock、NaN、params 不符
  * read_entry：hash/bind 不匹配拒绝值；仅时间/来源不一致才可降级
  * JSON Schema 与 validate_structure() 的 required 列表一致
"""

import json
import os
import unittest

import data_service as d
from services.data import cache_envelope as ce
from services.data import cache_keys as ck

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA_PATH = os.path.join(os.path.dirname(HERE), "services", "data", "schema",
                           "cache_envelope_v2.schema.json")

TS = 1763000000.0


def sample_entry(key="sector_flow", data=None, params=None, meta=None, source="eastmoney_sector"):
    if data is None:
        data = [{"code": "BK0001", "change": 1.5, "flow": 2.0},
                {"code": "BK0002", "change": -0.5, "flow": -1.0}]
    if params is None:
        params = ck.params_for_key(key)
    if meta is None:
        meta = {
            "schema": 1, "cache_key": key, "source": source,
            "completeness": "complete", "rows": len(data), "total": len(data),
            "missing": [], "missing_pages": [], "notes": [], "duplicates": 0,
            "fetched_at": TS, "asof": "2026-11-14", "asof_source": "provider",
            "is_mock": False,
        }
    return ce.build_entry(key, data, TS, source=source, params=params, meta=meta)


class TestClassify(unittest.TestCase):
    """P1-C：未知版本识别漏洞（原设计把这两个样例误判为 raw）。"""

    def test_plain_list_is_raw(self):
        self.assertEqual(ce.classify([1, 2, 3]), "raw")

    def test_plain_dict_with_data_or_v_is_raw(self):
        self.assertEqual(ce.classify({"data": [1], "v": 2}), "raw")
        self.assertEqual(ce.classify({"v": 2}), "raw")
        self.assertEqual(ce.classify({"data": None}), "raw")

    def test_v1_envelope(self):
        self.assertEqual(ce.classify({"__data": [1], "fetched_at": TS}), "v1")
        self.assertEqual(ce.classify({"__data": [1]}), "v1")

    def test_unknown_version_is_not_raw(self):
        raw = {"__data": [1], "v": 3}
        self.assertEqual(ce.classify(raw), "unsupported_version")
        self.assertEqual(ce.read_entry(raw, "k").status, ce.READ_UNSUPPORTED_VERSION)

    def test_unknown_version_with_meta_is_not_raw(self):
        raw = {"__data": [1], "v": 3, "meta": {"schema": 2}}
        self.assertEqual(ce.classify(raw), "unsupported_version")

    def test_known_version_missing_or_null_meta_is_corrupt(self):
        for raw in ({"__data": [1], "v": 2},
                    {"__data": [1], "v": 2, "meta": None},
                    {"__data": [1], "v": 2, "meta": {"schema": 1}},
                    {"__data": [1], "v": 2, "meta": {"schema": 3}}):
            self.assertEqual(ce.classify(raw), "corrupt_shape", raw)
            self.assertEqual(ce.read_entry(raw, "k").status, ce.READ_CORRUPT_SHAPE)

    def test_bool_or_string_version_is_corrupt(self):
        for v in (True, False, "2", 2.0):
            raw = {"__data": [1], "v": v, "meta": {"schema": 2}}
            self.assertEqual(ce.classify(raw), "corrupt_shape", v)

    def test_valid_v2(self):
        entry = sample_entry()
        self.assertEqual(ce.classify(entry), "v2")
        self.assertTrue(ce.is_v2(entry))

    def test_may_overwrite(self):
        self.assertTrue(ce.may_overwrite({"__data": [1]})[0])          # v1 可升级
        self.assertTrue(ce.may_overwrite([1])[0])                      # raw 可升级
        self.assertTrue(ce.may_overwrite(sample_entry())[0])           # v2 可替换
        ok, why = ce.may_overwrite({"__data": [1], "v": 9})
        self.assertFalse(ok)
        self.assertEqual(why, "unsupported_version")
        ok, why = ce.may_overwrite({"__data": [1], "v": 2, "meta": None})
        self.assertFalse(ok)
        self.assertEqual(why, "corrupt_shape")


class TestHashContract(unittest.TestCase):
    """P1-D：v2 hash 必须与 S3-6 `_fingerprint()` 对齐，且不得剔除真实业务字段。"""

    VALUES = [
        [],
        [1, 2, 3],
        [{"code": "BK0001", "change": 1.5, "flow": -2.25}],
        {"dates": ["2026-11-13", "2026-11-14"], "flows": {"large": 1.0}},
        {"name": "贵州茅台", "pe": None, "ok": True},
        {"nested": {"a": [1, {"b": "x"}]}},
        {"_asof": "2026-11-14"},          # 合法业务字段：必须参与 hash，不得被剥离
        {"_stale": False, "value": 1},
    ]

    def test_data_hash_matches_legacy_fingerprint(self):
        for value in self.VALUES:
            self.assertEqual(ce.data_hash(value), d._fingerprint(value),
                             "v2/legacy hash 漂移: %r" % (value,))

    def test_business_runtime_like_fields_are_not_stripped(self):
        with_field = {"_asof": "2026-11-14", "value": 1}
        without = {"value": 1}
        self.assertNotEqual(ce.data_hash(with_field), ce.data_hash(without),
                            "剥离了业务字典里的 _asof，hash 会与旧版不一致")

    def test_nan_and_unserializable_fail_closed(self):
        with self.assertRaises(ce.HashError):
            ce.data_hash({"v": float("nan")})
        with self.assertRaises(ce.HashError):
            ce.data_hash({"v": float("inf")})
        with self.assertRaises(ce.HashError):
            ce.data_hash({"v": object()})
        with self.assertRaises(ce.EnvelopeError):
            ce.build_entry("sector_flow", {"v": float("nan")}, TS,
                           source="s", params={"mode": "flow"})

    def test_bind_hash_covers_every_binding_field(self):
        sha = ce.data_hash([1])
        base = ce.bind_hash("sector_flow", {"mode": "flow"}, sha, TS, "s")
        variants = [
            ce.bind_hash("sector_valuation", {"mode": "flow"}, sha, TS, "s"),
            ce.bind_hash("sector_flow", {"mode": "valuation"}, sha, TS, "s"),
            ce.bind_hash("sector_flow", {"mode": "flow"}, ce.data_hash([2]), TS, "s"),
            ce.bind_hash("sector_flow", {"mode": "flow"}, sha, TS + 1, "s"),
            ce.bind_hash("sector_flow", {"mode": "flow"}, sha, TS, "other"),
        ]
        for other in variants:
            self.assertNotEqual(base, other)


class TestBuildEntry(unittest.TestCase):

    def test_happy_path_shape(self):
        entry = sample_entry()
        self.assertEqual(entry["v"], 2)
        self.assertEqual(entry["meta"]["schema"], 2)
        self.assertEqual(entry["meta"]["cache_key"], "sector_flow")
        self.assertEqual(entry["params"], {"mode": "flow"})
        self.assertEqual(entry["meta"]["data_hash"], ce.data_hash(entry["__data"]))
        self.assertEqual(entry["meta"]["bind_hash"], ce.bind_hash(
            "sector_flow", {"mode": "flow"}, entry["meta"]["data_hash"], TS,
            "eastmoney_sector"))
        self.assertIs(entry["meta"]["is_mock"], False)
        self.assertEqual(ce.validate_structure(entry), [])
        self.assertEqual(ce.read_entry(entry, "sector_flow", {"mode": "flow"}).status,
                         ce.READ_OK_V2)

    def test_refuses_null_data(self):
        with self.assertRaises(ce.EnvelopeError) as ctx:
            ce.build_entry("sector_flow", None, TS, source="s", params={"mode": "flow"})
        self.assertIn("data_null", str(ctx.exception))

    def test_refuses_missing_or_invalid_fetched_at(self):
        for bad in (None, 0, -1, "1763000000", True):
            with self.assertRaises(ce.EnvelopeError):
                ce.build_entry("sector_flow", [1], bad, source="s",
                               params={"mode": "flow"})

    def test_refuses_mock_meta_and_mock_rows(self):
        with self.assertRaises(ce.EnvelopeError) as ctx:
            ce.build_entry("sector_flow", [{"is_mock": True}], TS, source="s",
                           params={"mode": "flow"})
        self.assertIn("mock", str(ctx.exception))
        with self.assertRaises(ce.EnvelopeError):
            ce.build_entry("sector_flow", [1], TS, source="s", params={"mode": "flow"},
                           meta={"is_mock": True})

    def test_refuses_params_mismatch_with_key(self):
        with self.assertRaises(ce.EnvelopeError) as ctx:
            ce.build_entry("stockflow_hist_600519_d5", {"dates": ["x"]}, TS,
                           source="eastmoney", params={"code": "600519", "days": 20})
        self.assertIn("params_key_mismatch", str(ctx.exception))

    def test_refuses_v2_for_legacy_unscoped_stockflow(self):
        with self.assertRaises(ce.EnvelopeError) as ctx:
            ce.build_entry("stockflow_hist_600519", {"dates": ["x"]}, TS,
                           source="eastmoney", params={})
        self.assertIn("params_unknown_for_key", str(ctx.exception))

    def test_asof_empty_is_normalized_not_faked(self):
        entry = ce.build_entry("sector_flow", [1], TS, source="s",
                               params={"mode": "flow"}, meta={"asof": ""})
        self.assertEqual(entry["asof"], "unknown")
        self.assertEqual(entry["asof_source"], "unknown")

    def test_upstream_asof_source_is_mapped_to_provider(self):
        entry = ce.build_entry("sector_flow", [1], TS, source="s",
                               params={"mode": "flow"},
                               meta={"asof": "2026-11-14", "asof_source": "upstream"})
        self.assertEqual(entry["asof_source"], "provider")

    def test_status_never_claims_success_without_complete(self):
        entry = ce.build_entry("sector_flow", [1], TS, source="s",
                               params={"mode": "flow"},
                               meta={"completeness": "partial"})
        self.assertEqual(entry["status"], "partial")
        entry = ce.build_entry("sector_flow", [1], TS, source="s",
                               params={"mode": "flow"}, meta={"completeness": "unknown"})
        self.assertEqual(entry["status"], "unknown")


class TestMirror(unittest.TestCase):
    """P1-A/Q2：schema=1 镜像必须与 v2 meta 同源，且能被旧 `_meta_trust` 接受。"""

    def test_mirror_matches_v2_and_legacy_trust(self):
        entry = sample_entry()
        mirror = ce.build_mirror_v1(entry)
        self.assertEqual(mirror["schema"], 1)
        self.assertEqual(mirror["cache_key"], entry["meta"]["cache_key"])
        self.assertEqual(mirror["data_hash"], entry["meta"]["data_hash"])
        self.assertEqual(mirror["fetched_at"], entry["meta"]["fetched_at"])
        self.assertEqual(mirror["rows"], entry["meta"]["rows"])
        self.assertEqual(mirror["fetch_status"], "not_attempted")
        self.assertEqual(d._meta_trust(mirror, entry["__data"], entry["fetched_at"]), "ok")

    def test_mirror_refuses_non_v2(self):
        with self.assertRaises(ce.EnvelopeError):
            ce.build_mirror_v1({"__data": [1], "fetched_at": TS})


class TestReadEntry(unittest.TestCase):
    """P1-B：hash/bind 不匹配拒绝值；P1-A：跨字段不一致不得 trusted。"""

    def setUp(self):
        self.entry = sample_entry()
        self.params = {"mode": "flow"}

    def _read(self, entry, key="sector_flow", params=None):
        return ce.read_entry(entry, key, self.params if params is None else params)

    def test_ok_v2(self):
        res = self._read(self.entry)
        self.assertEqual(res.status, ce.READ_OK_V2)
        self.assertTrue(res.usable and res.trusted)
        self.assertEqual(res.data, self.entry["__data"])
        self.assertEqual(res.fetched_at, TS)

    def test_data_content_tampered_is_rejected(self):
        entry = json.loads(json.dumps(self.entry))
        entry["__data"][0]["flow"] = 999.0
        res = self._read(entry)
        self.assertEqual(res.status, ce.READ_INTEGRITY_REJECTED)
        self.assertIn("data_hash_mismatch", res.reason)
        self.assertFalse(res.usable, "受损数据不得作为正常业务值返回")

    def test_data_hash_field_tampered_is_rejected(self):
        entry = json.loads(json.dumps(self.entry))
        entry["meta"]["data_hash"] = "sha256:" + "0" * 64
        res = self._read(entry)
        self.assertEqual(res.status, ce.READ_INTEGRITY_REJECTED)

    def test_bind_hash_tampered_is_rejected(self):
        entry = json.loads(json.dumps(self.entry))
        entry["meta"]["bind_hash"] = "sha256:" + "1" * 64
        res = self._read(entry)
        self.assertEqual(res.status, ce.READ_INTEGRITY_REJECTED)
        self.assertIn("bind_hash_mismatch", res.reason)

    def test_params_mismatch_is_miss(self):
        res = self._read(self.entry, params={"mode": "valuation"})
        self.assertEqual(res.status, ce.READ_PARAMS_MISMATCH)
        self.assertFalse(res.usable)

    def test_cache_key_mismatch_is_miss(self):
        res = self._read(self.entry, key="sector_valuation", params={"mode": "flow"})
        self.assertEqual(res.status, ce.READ_PARAMS_MISMATCH)
        self.assertIn("cache_key_mismatch", res.reason)

    def test_source_mismatch_degrades_not_trusted(self):
        """X13：envelope.source 与 meta.source 不同 → 拒绝可信状态，但业务值完好。"""
        entry = json.loads(json.dumps(self.entry))
        entry["meta"]["source"] = "other_provider"
        res = self._read(entry)
        self.assertEqual(res.status, ce.READ_META_MISMATCH)
        self.assertIn("source", res.reason)
        self.assertTrue(res.usable)
        self.assertFalse(res.trusted)

    def test_asof_mismatch_degrades(self):
        """X14：asof/asof_source 不一致 → 不得 complete/fresh。"""
        for field, value in (("asof", "2020-01-01"), ("asof_source", "derived")):
            entry = json.loads(json.dumps(self.entry))
            entry["meta"][field] = value
            res = self._read(entry)
            self.assertEqual(res.status, ce.READ_META_MISMATCH, field)
            self.assertIn(field, res.reason)
            self.assertFalse(res.trusted)

    def test_fetched_at_mismatch_degrades(self):
        entry = json.loads(json.dumps(self.entry))
        entry["meta"]["fetched_at"] = TS + 60
        res = self._read(entry)
        self.assertEqual(res.status, ce.READ_META_MISMATCH)
        self.assertIn("fetched_at", res.reason)
        self.assertFalse(res.trusted)

    def test_rows_mismatch_degrades(self):
        entry = json.loads(json.dumps(self.entry))
        entry["meta"]["rows"] = 99
        res = self._read(entry)
        self.assertEqual(res.status, ce.READ_META_MISMATCH)
        self.assertIn("rows", res.reason)

    def test_meta_mock_false_cannot_override_row_mock(self):
        """X5：meta.is_mock=false + 行内 is_mock=true → 拒绝。

        build_entry 本身会拒绝写 Mock（fail closed），所以这里手工构造一条
        “历史错误写入/外部篡改”的 v2 条目：hash/bind 全部重算正确，只有行内
        的 is_mock=true，用来证明读取层的行扫描优先于 meta 声明。
        """
        entry = json.loads(json.dumps(self.entry))
        entry["__data"] = [{"code": "BK0001", "is_mock": True}]
        entry["meta"]["rows"] = 1
        entry["meta"]["total"] = 1
        entry["meta"]["data_hash"] = ce.data_hash(entry["__data"])
        entry["meta"]["bind_hash"] = ce.bind_hash(
            "sector_flow", {"mode": "flow"}, entry["meta"]["data_hash"],
            entry["fetched_at"], entry["source"])
        self.assertIs(entry["meta"]["is_mock"], False)
        res = self._read(entry)
        self.assertEqual(res.status, ce.READ_MOCK_REJECTED)
        self.assertFalse(res.usable)

    def test_meta_mock_true_is_rejected(self):
        entry = json.loads(json.dumps(self.entry))
        entry["meta"]["is_mock"] = True
        res = self._read(entry)
        self.assertEqual(res.status, ce.READ_MOCK_REJECTED)

    def test_unknown_version_never_returns_business_value(self):
        raw = {"__data": [{"code": "X"}], "v": 3, "meta": {"schema": 2}}
        res = ce.read_entry(raw, "sector_flow", self.params)
        self.assertEqual(res.status, ce.READ_UNSUPPORTED_VERSION)
        self.assertIsNone(res.data)

    def test_v1_and_raw_are_usable_but_not_trusted(self):
        res = ce.read_entry({"__data": [1], "fetched_at": TS}, "sector_flow", self.params)
        self.assertEqual(res.status, ce.READ_OK_V1)
        self.assertTrue(res.usable and not res.trusted and res.legacy)
        self.assertFalse(res.params_known)
        res = ce.read_entry([1, 2], "sector_flow", self.params)
        self.assertEqual(res.status, ce.READ_OK_RAW)
        self.assertIsNone(res.fetched_at)

    def test_structural_garbage_is_corrupt(self):
        entry = json.loads(json.dumps(self.entry))
        entry["bogus"] = 1
        self.assertEqual(self._read(entry).status, ce.READ_CORRUPT_SHAPE)
        entry = json.loads(json.dumps(self.entry))
        entry["meta"]["data_hash"] = "not-a-hash"
        self.assertEqual(self._read(entry).status, ce.READ_CORRUPT_SHAPE)

    def test_legacy_payload_matches_s36_semantics(self):
        entry = self.entry
        self.assertEqual(ce.legacy_payload(entry), (entry["__data"], TS))
        self.assertEqual(ce.legacy_payload({"__data": [1], "fetched_at": None}), ([1], None))
        self.assertEqual(ce.legacy_payload([1]), ([1], None))


class TestSchemaParity(unittest.TestCase):
    """JSON Schema 是契约文档，validate_structure() 是它的可执行镜像。"""

    @classmethod
    def setUpClass(cls):
        with open(SCHEMA_PATH, encoding="utf-8") as fh:
            cls.schema = json.load(fh)

    def test_required_top_level_fields_enforced(self):
        for key in self.schema["required"]:
            entry = sample_entry()
            entry.pop(key)
            self.assertNotEqual(ce.validate_structure(entry), [],
                                "schema 必填字段 %s 未被 validate_structure 校验" % key)

    def test_required_meta_fields_enforced(self):
        for key in self.schema["$defs"]["meta"]["required"]:
            entry = sample_entry()
            entry["meta"].pop(key)
            self.assertNotEqual(ce.validate_structure(entry), [],
                                "meta 必填字段 %s 未被校验" % key)

    def test_top_level_properties_match_module(self):
        self.assertEqual(set(self.schema["properties"]), set(ce._TOP_KEYS))
        meta_props = set(self.schema["$defs"]["meta"]["properties"])
        self.assertEqual(meta_props, set(ce._META_REQUIRED) | set(ce._META_OPTIONAL))

    def test_additional_properties_rejected(self):
        entry = sample_entry()
        entry["meta"]["extra"] = "x"
        self.assertNotEqual(ce.validate_structure(entry), [])


if __name__ == "__main__":
    unittest.main()
