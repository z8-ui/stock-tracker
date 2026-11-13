# -*- coding: utf-8 -*-
"""S3-6 Commit A：腾讯指数 K 线 Provider（离线夹具 + 故障注入）。

所有用例不发网络；30/120 根来自 tests/fixtures/s3_0 的真实报文。
"""
import hashlib
import json
import pathlib
import unittest
from unittest import mock

from services.data.providers import tencent as tencent_mod
from services.data.providers.tencent import TencentKlineProvider, TENCENT_INDEX_PREFIX
from data_service import get_index_history, get_index_history_result

ROOT = pathlib.Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "s3_0"
RAW30 = FIX / "tencent_index_kline_sh000001.raw"
RAW120 = FIX / "tencent_index_kline_sh000001_120.raw"


class FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def load_raw(path):
    return json.loads(path.read_text(encoding="utf-8"))


def expected_rows(raw):
    rows = raw["data"]["sh000001"]["day"]
    out = []
    for r in rows:
        out.append({
            "date": r[0],
            "open": round(float(r[1]), 2),
            "close": round(float(r[2]), 2),
            "high": round(float(r[3]), 2),
            "low": round(float(r[4]), 2),
            "volume": int(float(r[5])) if len(r) > 5 and str(r[5]).strip() else None,
        })
    return out


class TencentKlineProviderTest(unittest.TestCase):
    def setUp(self):
        self.p = TencentKlineProvider()

    def test_registered_and_prefix_table(self):
        from services.data import registry
        self.assertIn("tencent_kline", registry.names())
        self.assertEqual(TENCENT_INDEX_PREFIX["899050"], "bj")
        self.assertEqual(TENCENT_INDEX_PREFIX["000688"], "sh")

    def test_fixture_30_all_fields_and_request(self):
        raw = load_raw(RAW30)
        calls = []

        def fake_get(url, **kwargs):
            calls.append((url, kwargs))
            return FakeResp(raw)

        with mock.patch.object(tencent_mod.requests, "get", side_effect=fake_get):
            res = self.p.fetch("000001", 30)

        self.assertTrue(res.ok(), res.error)
        self.assertEqual(res.status, "success")
        self.assertEqual(res.asof, "2026-11-10")
        self.assertEqual(len(res.data), 30)
        self.assertEqual(res.data, expected_rows(raw))
        self.assertEqual(len(calls), 1)
        url, kwargs = calls[0]
        self.assertTrue(url.startswith("https://web.ifzq.gtimg.cn/"))
        self.assertIn("sh000001,day,", kwargs["params"]["param"])
        self.assertTrue(kwargs["params"]["param"].endswith(",30,qfq"))
        self.assertNotIn("is_mock", res.data[0])
        self.assertIsInstance(res.data[0]["volume"], int)

    def test_fixture_120_all_fields_and_sha(self):
        raw_bytes = RAW120.read_bytes()
        self.assertEqual(hashlib.sha256(raw_bytes).hexdigest(),
                         "ede0be992581d7d46093ad396d5c2cd5273347da43f214ed78c25ef7505a7cf7")
        raw = json.loads(raw_bytes)
        with mock.patch.object(tencent_mod.requests, "get", return_value=FakeResp(raw)) as g:
            res = self.p.fetch("000001", 120)
        self.assertTrue(res.ok(), res.error)
        self.assertEqual(len(res.data), 120)
        self.assertEqual(res.data, expected_rows(raw))
        self.assertEqual(res.asof, "2026-11-13")
        self.assertEqual(res.data[0]["date"], "2026-05-21")
        self.assertEqual(res.data[-1]["date"], "2026-11-13")
        self.assertEqual(g.call_count, 1)

    def test_market_prefixes_are_explicit(self):
        raw = load_raw(RAW30)
        cases = {"000001": "sh", "000688": "sh", "000300": "sh",
                 "399001": "sz", "399006": "sz", "899050": "bj"}
        for code, prefix in cases.items():
            with self.subTest(code=code), \
                    mock.patch.object(tencent_mod.requests, "get",
                                      return_value=FakeResp(raw)) as g:
                self.p.fetch(code, 30)
                self.assertTrue(g.call_args.kwargs["params"]["param"].startswith(prefix + code))

    def test_unknown_code_no_request(self):
        with mock.patch.object(tencent_mod.requests, "get") as g:
            res = self.p.fetch("123456", 30)
        self.assertEqual(res.status, "failed")
        self.assertEqual(res.error["field"], "code")
        self.assertEqual(g.call_count, 0)

    def test_empty_data_is_empty_with_notes(self):
        with mock.patch.object(tencent_mod.requests, "get",
                               return_value=FakeResp({"code": 0, "data": {}})):
            res = self.p.fetch("000001", 30)
        self.assertEqual(res.status, "empty")
        self.assertEqual(res.data, [])
        self.assertIn("no_rows", res.notes)
        self.assertIsNone(res.error)

    def test_insufficient_bars_is_empty_with_notes(self):
        raw = load_raw(RAW30)
        raw["data"]["sh000001"]["day"] = raw["data"]["sh000001"]["day"][:1]
        raw["data"]["bj899050"] = raw["data"].pop("sh000001")
        with mock.patch.object(tencent_mod.requests, "get", return_value=FakeResp(raw)):
            res = self.p.fetch("899050", 40)
        self.assertEqual(res.status, "empty")
        self.assertEqual(res.data, [])
        self.assertIn("insufficient_bars:1", res.notes)

    def test_bad_json_is_failed(self):
        with mock.patch.object(tencent_mod.requests, "get",
                               return_value=FakeResp(ValueError("bad json"))):
            res = self.p.fetch("000001", 30)
        self.assertEqual(res.status, "failed")
        self.assertEqual(res.error["type"], "ProviderFormatError")

    def test_http_500_is_failed_with_status(self):
        with mock.patch.object(tencent_mod.requests, "get",
                               return_value=FakeResp({}, status=500)):
            res = self.p.fetch("000001", 30)
        self.assertEqual(res.status, "failed")
        self.assertEqual(res.error["http_status"], 500)

    def test_timeout_and_network_are_failed(self):
        import requests
        with mock.patch.object(tencent_mod.requests, "get", side_effect=requests.Timeout("t")):
            res = self.p.fetch("000001", 30)
        self.assertEqual(res.status, "failed")
        self.assertEqual(res.error["type"], "ProviderTimeout")
        with mock.patch.object(tencent_mod.requests, "get",
                               side_effect=requests.ConnectionError("c")):
            res = self.p.fetch("000001", 30)
        self.assertEqual(res.status, "failed")
        self.assertEqual(res.error["type"], "ProviderNetworkError")

    def test_volume_zero_vs_missing_vs_invalid(self):
        raw = load_raw(RAW30)
        rows = raw["data"]["sh000001"]["day"]
        # 真实 0 保留 0；空串为 None；"-" 是非数字（failed）
        rows[0][5] = "0.000"
        with mock.patch.object(tencent_mod.requests, "get", return_value=FakeResp(raw)):
            self.assertEqual(self.p.fetch("000001", 30).data[0]["volume"], 0)
        rows[0][5] = ""
        with mock.patch.object(tencent_mod.requests, "get", return_value=FakeResp(raw)):
            self.assertIsNone(self.p.fetch("000001", 30).data[0]["volume"])
        rows[0][5] = "-"
        with mock.patch.object(tencent_mod.requests, "get", return_value=FakeResp(raw)):
            self.assertEqual(self.p.fetch("000001", 30).status, "failed")

    def test_non_finite_and_bool_rejected(self):
        for bad in ("NaN", "Infinity", "-Infinity", True):
            raw = load_raw(RAW30)
            raw["data"]["sh000001"]["day"][0][1] = bad
            with self.subTest(bad=bad), \
                    mock.patch.object(tencent_mod.requests, "get", return_value=FakeResp(raw)):
                res = self.p.fetch("000001", 30)
                self.assertEqual(res.status, "failed", bad)

    def test_every_ohlc_field_rejects_non_finite(self):
        # P1-C：不只是 open；close/high/low 任一出现 NaN/Infinity/-Infinity 都必须 failed
        for idx in (1, 2, 3, 4):
            for bad in ("NaN", "Infinity", "-Infinity"):
                raw = load_raw(RAW30)
                raw["data"]["sh000001"]["day"][0][idx] = bad
                with self.subTest(field=idx, bad=bad), \
                        mock.patch.object(tencent_mod.requests, "get", return_value=FakeResp(raw)):
                    res = self.p.fetch("000001", 30)
                    self.assertEqual(res.status, "failed")

    def test_volume_non_finite_rejected(self):
        for bad in ("NaN", "Infinity", "-Infinity"):
            raw = load_raw(RAW30)
            raw["data"]["sh000001"]["day"][0][5] = bad
            with self.subTest(bad=bad), \
                    mock.patch.object(tencent_mod.requests, "get", return_value=FakeResp(raw)):
                res = self.p.fetch("000001", 30)
                self.assertEqual(res.status, "failed")

    def test_invalid_date_order_and_ohlc_rejected(self):
        raw = load_raw(RAW30)
        raw["data"]["sh000001"]["day"][0][0] = "2026-02-30"
        with mock.patch.object(tencent_mod.requests, "get", return_value=FakeResp(raw)):
            self.assertEqual(self.p.fetch("000001", 30).status, "failed")

        raw = load_raw(RAW30)
        raw["data"]["sh000001"]["day"][1][0] = raw["data"]["sh000001"]["day"][0][0]
        with mock.patch.object(tencent_mod.requests, "get", return_value=FakeResp(raw)):
            self.assertEqual(self.p.fetch("000001", 30).status, "failed")

        raw = load_raw(RAW30)
        raw["data"]["sh000001"]["day"][0][3] = "1.00"   # high < low
        with mock.patch.object(tencent_mod.requests, "get", return_value=FakeResp(raw)):
            self.assertEqual(self.p.fetch("000001", 30).status, "failed")

    def test_legacy_wrapper_still_list_or_none(self):
        raw = load_raw(RAW30)
        with mock.patch.object(tencent_mod.requests, "get", return_value=FakeResp(raw)):
            rows = get_index_history("000001", 30)
        self.assertIsInstance(rows, list)
        self.assertEqual(len(rows), 30)
        with mock.patch.object(tencent_mod.requests, "get", return_value=FakeResp({"code": 0})):
            self.assertIsNone(get_index_history("000001", 30))

    def test_result_bridge_is_one_call_and_no_cache(self):
        raw = load_raw(RAW30)
        with mock.patch.object(tencent_mod.requests, "get", return_value=FakeResp(raw)) as g, \
                mock.patch("data_service._cached_get") as cache:
            res = get_index_history_result("000001", 30)
        self.assertTrue(res.ok())
        self.assertEqual(g.call_count, 1)
        self.assertEqual(cache.call_count, 0)

    def test_days_validation(self):
        for bad in (0, 251, "x", True):
            with self.subTest(days=bad):
                res = self.p.fetch("000001", bad)
                self.assertEqual(res.status, "failed")


if __name__ == "__main__":
    unittest.main()
