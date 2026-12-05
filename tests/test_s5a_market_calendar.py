# -*- coding: utf-8 -*-
"""S5-A 交易日历 v2 / 三态交易日 / 上海时区 —— C1–C20 受控测试。

全部离线、受控时钟、受控日历，不访问真实行情网络。

用例编号与 `dist/S3-7B-S5-PLAN-2026-11-22/TEST_MATRIX.md` 对齐：

  C1  v2 正常 2026              C11 v1 兼容
  C2  文件缺失                   C12 非交易所来源的 extra
  C3  JSON 损坏                  C13 闰年/跨年
  C4  无有效日期                 C14 重复/非法日期
  C5  非 SSE                     C15 years 未含目标年但 coverage 横跨
  C6  2027 未覆盖                C16 跨年回看不到上一个年度就不猜
  C7  覆盖边界                   C17 日历 unknown 时不得冒称"交易中"
  C8  时区独立（进程内）          C18 交易状态 unknown 时刷新有界
  C9  特别休市                   C19 上海时区与服务器本地 TZ 无关（子进程）
  C10 特别交易日                 C20 2026 休市数据与 v1 兼容不回归
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import market_calendar as mc          # noqa: E402

try:                                  # 测试进程禁止真实网络（见 offline_guard.py）
    import offline_guard              # noqa: E402
except ImportError:                   # `python -m unittest tests.x`
    from tests import offline_guard    # noqa: E402


def setUpModule():
    offline_guard.install()


def tearDownModule():
    offline_guard.stop()


V2_2026 = {
    "schema": 2,
    "exchange": "SSE",
    "timezone": "Asia/Shanghai",
    "years": [2026],
    "coverage": {"start": "2026-01-01", "end": "2026-12-31"},
    "source": "上海证券交易所《2026年休市安排》",
    "source_url": "https://www.sse.com.cn/disclosure/dealinstruc/closed/",
    "published_at": "2025-12-22",
    "holidays": ["2026-01-01", "2026-01-02", "2026-10-01", "2026-10-02"],
    "special_closures": [],
    "special_trading_days": [],
}


class CalendarFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, obj, name="market_calendar.json"):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as f:
            if isinstance(obj, str):
                f.write(obj)
            else:
                json.dump(obj, f, ensure_ascii=False)
        return path

    def load(self, obj=None, **overrides):
        data = dict(V2_2026)
        if obj is not None:
            data = dict(obj) if isinstance(obj, dict) else obj
        if isinstance(data, dict):
            data.update(overrides)
        return mc.load_calendar(self.write(data))


# ----------------------------------------------------------------------
#  A. 日历单元 C1–C16
# ----------------------------------------------------------------------
class TestCalendarSchema(CalendarFixture):

    def test_C1_v2_normal_2026(self):
        cal = mc.load_calendar(self.write(V2_2026))
        self.assertEqual(cal["status"], "ok")
        self.assertTrue(cal["configured"])
        self.assertTrue(cal["trusted"])
        self.assertEqual(cal["schema"], 2)
        self.assertEqual(cal["exchange"], "SSE")
        self.assertEqual(cal["timezone"], "Asia/Shanghai")
        self.assertEqual(cal["years"], [2026])
        self.assertEqual(cal["coverage"]["start"], date(2026, 1, 1))
        self.assertEqual(cal["coverage"]["end"], date(2026, 12, 31))
        self.assertEqual(mc.trading_day_status("2026-10-01", cal),
                         (False, "节假日休市", "holiday"))
        self.assertEqual(mc.trading_day_status("2026-10-08", cal),
                         (True, "工作日", "weekday"))

    def test_C2_missing_file(self):
        missing = os.path.join(self.tmp.name, "nope.json")
        cal = mc.load_calendar(missing)
        self.assertEqual(cal["status"], "unavailable")
        self.assertFalse(cal["configured"])
        self.assertFalse(cal["trusted"])
        self.assertIn("未配置", cal["error"])
        self.assertEqual(cal["detail"], "missing_file")
        ok, _why, code = mc.trading_day_status("2026-10-01", cal)
        self.assertIsNone(ok)
        self.assertEqual(code, "calendar_unavailable")

    def test_C3_broken_json(self):
        cal = mc.load_calendar(self.write("{not json"))
        self.assertEqual(cal["status"], "invalid")
        self.assertFalse(cal["configured"])
        self.assertIn("无法解析", cal["error"])
        self.assertEqual(cal["detail"], "unreadable_json")
        self.assertIsNone(mc.trading_day_status("2026-10-01", cal)[0])

    def test_C4_no_valid_dates(self):
        cal = mc.load_calendar(self.write(dict(V2_2026, holidays=[],
                                               special_trading_days=[])))
        self.assertEqual(cal["status"], "invalid")
        self.assertFalse(cal["configured"])
        self.assertEqual(cal["detail"], "no_valid_dates")

    def test_C5_non_sse_exchange(self):
        cal = mc.load_calendar(self.write(dict(V2_2026, exchange="NYSE")))
        self.assertEqual(cal["status"], "unavailable")
        self.assertFalse(cal["trusted"])
        self.assertEqual(cal["detail"], "exchange_unsupported")
        ok, _why, code = mc.trading_day_status("2026-10-08", cal)
        self.assertIsNone(ok)
        self.assertEqual(code, "calendar_unavailable")

    def test_C6_uncovered_year_2027(self):
        cal = mc.load_calendar(self.write(V2_2026))
        ok, _why, code = mc.trading_day_status("2027-01-01", cal)
        self.assertIsNone(ok, "2027 没覆盖就不能按工作日推断")
        self.assertEqual(code, "calendar_uncovered:2027")

    def test_C7_coverage_boundary(self):
        cal = mc.load_calendar(self.write(V2_2026))
        self.assertTrue(mc.trading_day_status("2026-12-31", cal)[0])
        self.assertIsNone(mc.trading_day_status("2027-01-01", cal)[0])
        self.assertEqual(mc.trading_day_status("2027-01-01", cal)[2],
                         "calendar_uncovered:2027")

    def test_C8_inprocess_tz_independent(self):
        """改进程 TZ 不改变 now_shanghai()/market_state()。"""
        cal = mc.load_calendar(self.write(V2_2026))
        fixed = datetime(2026, 12, 3, 10, 30)          # 周四 10:30 上海
        baseline = mc.market_state(now=fixed, cal=cal)
        old = os.environ.get("TZ")
        results = []
        try:
            for tz in ("UTC", "America/New_York", "Asia/Shanghai"):
                os.environ["TZ"] = tz
                time.tzset()
                now = mc.now_shanghai()
                self.assertEqual(now.utcoffset(), timedelta(hours=8), tz)
                st = mc.market_state(now=fixed, cal=cal)
                results.append((st["status"], st["session"], st["trading_day"]))
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(results[0], (baseline["status"], baseline["session"],
                                      baseline["trading_day"]))
        self.assertEqual(results[0][0], "交易中")

    def test_C9_special_closure(self):
        cal = mc.load_calendar(self.write(dict(V2_2026,
                                               special_closures=["2026-11-23"])))
        self.assertEqual(mc.trading_day_status("2026-11-23", cal),
                         (False, "交易所特别休市", "special_closure"))

    def test_C10_special_trading_day(self):
        # 2026-11-21 是周六
        cal = mc.load_calendar(self.write(dict(V2_2026,
                                               special_trading_days=["2026-11-21"])))
        self.assertEqual(mc.trading_day_status("2026-11-21", cal),
                         (True, "交易所特别交易日", "special_trading_day"))
        self.assertEqual(mc.is_trading_day(date(2026, 11, 21), cal),
                         (True, "调休补班"))

    def test_C11_v1_compat(self):
        v1 = {
            "year": 2026,
            "source": "上海证券交易所《2026年休市安排》",
            "holidays": ["2026-01-01", "2026-10-01"],
            "extra_trading_days": ["2026-02-14"],
        }
        cal = mc.load_calendar(self.write(v1))
        self.assertEqual(cal["schema"], 1)
        self.assertEqual(cal["status"], "ok")
        self.assertTrue(cal["configured"])
        self.assertTrue(cal["trusted"], "source 明确是上交所 → 可推断 SSE")
        self.assertEqual(cal["exchange_source"], "inferred")
        self.assertEqual(cal["years"], [2026])
        self.assertEqual(cal["coverage"]["start"], date(2026, 1, 1))
        self.assertEqual(cal["coverage"]["end"], date(2026, 12, 31))
        self.assertEqual(cal["extra"], {date(2026, 2, 14)})
        self.assertEqual(mc.is_trading_day(date(2026, 2, 14), cal),
                         (True, "调休补班"))
        self.assertEqual(mc.trading_day_status("2026-10-01", cal),
                         (False, "节假日休市", "holiday"))

    def test_C12_non_exchange_extra(self):
        v1 = {
            "year": 2026,
            "source": "国务院办公厅 2026 年节假日安排通知",
            "holidays": ["2026-10-01"],
            "extra_trading_days": ["2026-02-14"],
        }
        cal = mc.load_calendar(self.write(v1))
        self.assertFalse(cal["trusted"])
        self.assertEqual(cal["code"], "calendar_unverified_source")
        # 旧接口保留原行为（兼容，不是交易事实）
        self.assertEqual(mc.is_trading_day(date(2026, 2, 14), cal),
                         (True, "调休补班"))
        # 新接口：该日由未验证来源标注 → 无法确认
        ok, _why, code = mc.trading_day_status("2026-02-14", cal)
        self.assertIsNone(ok)
        self.assertEqual(code, "extra_ignored_non_exchange")
        # 其他日期同样不能拿未验证来源当交易事实
        ok2, _why2, code2 = mc.trading_day_status("2026-06-01", cal)
        self.assertIsNone(ok2)
        self.assertEqual(code2, "calendar_unverified_source")

    def test_C13_leap_year_and_cross_year(self):
        cal = mc.load_calendar(self.write({
            "schema": 2, "exchange": "SSE", "timezone": "Asia/Shanghai",
            "years": [2028],
            "coverage": {"start": "2028-01-01", "end": "2028-12-31"},
            "source": "上海证券交易所《2028年休市安排》",
            "holidays": ["2028-10-02"],
        }))
        self.assertTrue(mc.trading_day_status("2028-02-29", cal)[0])
        self.assertTrue(mc.trading_day_status("2028-12-29", cal)[0])
        self.assertEqual(mc.trading_day_status("2028-12-31", cal),
                         (False, "周末休市", "weekend"))

        self.assertIsNone(mc.trading_day_status("2027-01-01", cal)[0])
        self.assertEqual(mc.trading_day_status("2027-01-01", cal)[2],
                         "calendar_uncovered:2027")

    def test_C14_duplicates_and_invalid_dates(self):
        cal = mc.load_calendar(self.write(dict(
            V2_2026,
            holidays=["2026-10-01", "2026-10-01", "2026-13-40", "bad",
                      "2026-10-02"])))
        self.assertEqual(cal["status"], "ok")
        self.assertEqual(cal["closures"], {date(2026, 10, 1), date(2026, 10, 2)})
        self.assertEqual(cal["holidays"], {date(2026, 10, 1), date(2026, 10, 2)})
        self.assertTrue(any("非法日期" in w for w in cal["warnings"]))
        self.assertEqual(mc.trading_day_status("2026-10-01", cal)[0], False)

    def test_C15_year_missing_but_inside_coverage(self):
        cal = mc.load_calendar(self.write({
            "schema": 2, "exchange": "SSE", "timezone": "Asia/Shanghai",
            "years": [2025],
            "coverage": {"start": "2025-01-01", "end": "2027-12-31"},
            "source": "上海证券交易所《2025年休市安排》",
            "holidays": ["2025-10-01"],
        }))
        self.assertEqual(cal["status"], "ok", cal["error"])
        # 2026 落在 coverage 内，但 years 没声明 → 仍然是 uncovered
        ok, _why, code = mc.trading_day_status("2026-06-01", cal)
        self.assertIsNone(ok)
        self.assertEqual(code, "calendar_uncovered:2026")
        # 2025 自己声明过 → 正常回答
        self.assertEqual(mc.trading_day_status("2025-06-02", cal)[0], True)

    def test_C16_cross_year_lookback_does_not_guess(self):
        cal = mc.load_calendar(self.write(V2_2026))
        info = mc.last_trading_day_info(date(2026, 1, 1), cal)
        self.assertIsNone(info["date"], "2025 未覆盖 → 不得返回 2025 的某天")
        self.assertEqual(info["code"], "calendar_uncovered:2025")
        self.assertEqual(mc.last_trading_day(date(2026, 1, 5), cal),
                         date(2026, 1, 5))
        self.assertEqual(mc.last_trading_day_info(date(2026, 1, 5), cal)["days_back"], 0)


# ----------------------------------------------------------------------
#  B. 交易状态 / 刷新（C17–C19）
# ----------------------------------------------------------------------
class TestMarketState(CalendarFixture):

    def test_C17_unknown_calendar_never_claims_trading(self):
        cal = mc.load_calendar(self.write(V2_2026))
        for now in (datetime(2027, 1, 4, 10, 0),      # 未覆盖年份
                    datetime(2026, 12, 3, 10, 0)):    # 覆盖年份（对照）
            st = mc.market_state(now=now, cal=cal)
            if now.year == 2027:
                self.assertIsNone(st["trading_day"])
                self.assertEqual(st["calendar_code"], "calendar_uncovered:2027")
                self.assertFalse(st["in_session"])
                self.assertNotIn(st["status"], ("交易中", "集合竞价"))
                self.assertEqual(st["status"], "交易状态未知")
                self.assertTrue(st["refreshable"],
                                "无法确认休市 → 按可能开市做受控刷新")
            else:
                self.assertIs(st["trading_day"], True)
                self.assertEqual(st["status"], "交易中")
                self.assertTrue(st["in_session"])

    def test_C18_unknown_status_keeps_refresh_bounded(self):
        """交易状态 unknown：不每请求打上游，也不无限期暂停刷新。"""
        import data_service as d

        tmp = tempfile.TemporaryDirectory()
        old_file, old_save = d._CACHE_FILE, d._save_cache
        old_status, old_market_state = d._market_status, d.market_state
        try:
            d._CACHE_FILE = os.path.join(tmp.name, "cache.json")
            d._save_cache = lambda *a, **k: True
            d._IN_MEMORY_CACHE.clear()
            d._LAST_SUCCESS.clear()
            unknown = {
                "status": "交易状态未知", "session": "unknown", "trading_day": None,
                "in_session": False, "refreshable": True, "calendar_status": "ok",
                "calendar_code": "calendar_uncovered:2027", "calendar_detail": "",
                "calendar_trusted": True, "timezone": "Asia/Shanghai",
                "now": "2027-01-04T10:00:00+08:00",
            }
            d.market_state = lambda now=None, cal=None: dict(unknown)
            self.assertEqual(d._market_status(), ("交易状态未知", True))

            calls = {"n": 0, "t": []}

            def fetcher():
                calls["n"] += 1
                calls["t"].append(time.time())
                return {"value": calls["n"]}

            key = "test_s5a_unknown_refresh"
            for _ in range(3):                      # TTL 内连续 3 次
                d._cached_get(key, fetcher, ttl=8)
            self.assertEqual(calls["n"], 1, "TTL 内只允许一次上游，不能每请求都打")

            d._IN_MEMORY_CACHE[key]["time"] -= 60   # 让内存过期（不等于休市直出）
            d._cached_get(key, fetcher, ttl=8)
            d.wait_background(2.0)                  # SWR 后台刷新收尾
            self.assertGreaterEqual(calls["n"], 2,
                                    "unknown 不允许无限期暂停刷新")
            self.assertLessEqual(calls["n"], 3)
        finally:
            d._CACHE_FILE, d._save_cache = old_file, old_save
            d._market_status, d.market_state = old_status, old_market_state
            d._IN_MEMORY_CACHE.clear()
            d._LAST_SUCCESS.clear()
            tmp.cleanup()

    def test_C19_shanghai_tz_ignores_server_tz(self):
        cal_path = self.write(V2_2026)
        script = os.path.join(self.tmp.name, "tz_probe.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(
                "import json, sys\n"
                "sys.path.insert(0, %r)\n"
                "from datetime import datetime\n"
                "import market_calendar as mc\n"
                "cal = mc.load_calendar(%r)\n"
                "st = mc.market_state(now=datetime(2026, 12, 3, 10, 30), cal=cal)\n"
                "print(json.dumps({'status': st['status'], 'session': st['session'],\n"
                "  'offset': mc.now_shanghai().utcoffset().total_seconds(),\n"
                "  'local_hour': datetime.now().hour,\n"
                "  'sh_hour': mc.now_shanghai().hour}, ensure_ascii=False))\n"
                % (ROOT, cal_path))
        outs = []
        for tz in ("UTC", "America/New_York", "Asia/Shanghai"):
            env = dict(os.environ, TZ=tz)
            proc = subprocess.run([sys.executable, script], env=env,
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            outs.append(json.loads(proc.stdout.strip().splitlines()[-1]))
        for o in outs:
            self.assertEqual(o["offset"], 8 * 3600)
            self.assertEqual((o["status"], o["session"]), ("交易中", "morning"))
        # 本地钟与上海钟的差必须随 TZ 变，说明用的是上海时区而不是本地时区
        self.assertNotEqual(outs[0]["local_hour"], outs[0]["sh_hour"])
        self.assertEqual(outs[2]["local_hour"], outs[2]["sh_hour"])

    def test_market_status_adapter(self):
        """_market_status() 的时区与日历状态适配（不改变二元组契约）。"""
        import data_service as d
        cal_path = self.write(V2_2026)
        old_env = os.environ.get("MARKET_CALENDAR_FILE")
        old_now = mc.now_shanghai
        try:
            os.environ["MARKET_CALENDAR_FILE"] = cal_path
            mc.now_shanghai = lambda: datetime(2026, 12, 3, 10, 30,
                                               tzinfo=mc.shanghai_tz())
            self.assertEqual(d._market_status(), ("交易中", True))
            mc.now_shanghai = lambda: datetime(2026, 12, 3, 8, 0,
                                               tzinfo=mc.shanghai_tz())
            self.assertEqual(d._market_status(), ("未开盘", False))
            mc.now_shanghai = lambda: datetime(2026, 10, 1, 10, 30,
                                               tzinfo=mc.shanghai_tz())
            self.assertEqual(d._market_status(), ("节假日休市", False))
            mc.now_shanghai = lambda: datetime(2027, 1, 4, 10, 30,
                                               tzinfo=mc.shanghai_tz())
            self.assertEqual(d._market_status(), ("交易状态未知", True))
        finally:
            mc.now_shanghai = old_now
            if old_env is None:
                os.environ.pop("MARKET_CALENDAR_FILE", None)
            else:
                os.environ["MARKET_CALENDAR_FILE"] = old_env


# ----------------------------------------------------------------------
#  C. 2026 数据与 v1 兼容不回归（C20）
# ----------------------------------------------------------------------
class TestBundledCalendar(unittest.TestCase):

    def test_C20_bundled_2026_and_v1_compat(self):
        cal = mc.load_calendar(mc.DEFAULT_CALENDAR)
        self.assertEqual(cal["status"], "ok", cal["error"])
        self.assertTrue(cal["trusted"])
        self.assertEqual(cal["schema"], 2)
        self.assertEqual(cal["exchange"], "SSE")
        self.assertEqual(cal["timezone"], "Asia/Shanghai")
        self.assertEqual(cal["years"], [2026])
        self.assertEqual(cal["coverage"]["start"], date(2026, 1, 1))
        self.assertEqual(cal["coverage"]["end"], date(2026, 12, 31))
        self.assertEqual(len(cal["holidays"]), 19)
        for day in ("2026-01-01", "2026-01-02", "2026-02-16", "2026-02-23",
                    "2026-04-06", "2026-05-01", "2026-05-05", "2026-06-19",
                    "2026-09-25", "2026-10-07"):
            self.assertEqual(mc.trading_day_status(day, cal)[0], False, day)
        for day in ("2026-01-05", "2026-02-24", "2026-10-08", "2026-12-31"):
            self.assertEqual(mc.trading_day_status(day, cal)[0], True, day)
        self.assertEqual(cal["extra"], set())

        # 同一份数据写成 v1 必须得到相同答案（兼容映射没有偷偷改语义）
        v1 = {
            "year": 2026,
            "source": cal["source"],
            "holidays": sorted(d.isoformat() for d in cal["holidays"]),
            "extra_trading_days": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "v1.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(v1, f, ensure_ascii=False)
            cal1 = mc.load_calendar(path)
        self.assertEqual(cal1["years"], cal["years"])
        self.assertEqual(cal1["coverage"], cal["coverage"])
        for day in ("2026-01-01", "2026-01-05", "2026-02-16", "2026-10-08",
                    "2026-12-31"):
            self.assertEqual(mc.trading_day_status(day, cal1),
                             mc.trading_day_status(day, cal), day)


# ----------------------------------------------------------------------
#  D. r2 追加：data_health 三态 / 严格校验 / 时段边界（C21–C26）
# ----------------------------------------------------------------------
class TestDataHealthTriState(CalendarFixture):
    """C21/C22：data_health 不得把 unknown 当成"在交易"或"休市"。"""

    def setUp(self):
        super().setUp()
        import data_service as d
        self.d = d
        self._old_env = os.environ.get("MARKET_CALENDAR_FILE")
        self._old_now = mc.now_shanghai
        self._old_cache_file = d._CACHE_FILE
        self._cache_tmp = tempfile.TemporaryDirectory()
        d._CACHE_FILE = os.path.join(self._cache_tmp.name, "cache.json")
        os.environ["MARKET_CALENDAR_FILE"] = self.write(V2_2026)

    def tearDown(self):
        self.d._CACHE_FILE = self._old_cache_file
        mc.now_shanghai = self._old_now
        if self._old_env is None:
            os.environ.pop("MARKET_CALENDAR_FILE", None)
        else:
            os.environ["MARKET_CALENDAR_FILE"] = self._old_env
        self._cache_tmp.cleanup()
        super().tearDown()

    def _pin_now(self, dt):
        mc.now_shanghai = lambda: dt.replace(tzinfo=mc.shanghai_tz())

    def test_C21_data_health_unknown_is_not_trading(self):
        import data_health as h
        from datetime import datetime as _dt
        self._pin_now(_dt(2027, 1, 4, 10, 0))     # 2027 未覆盖

        session, trading_day = h._session()
        self.assertEqual(session, "交易状态未知")
        self.assertIsNone(trading_day, "data_health 内部必须保留三态 None")

        snap = h.snapshot()
        market = snap["market"]
        self.assertIsNone(market["is_trading"], "未知时不得输出 true")
        self.assertFalse(market["closed"], "未知时不得说成休市")
        self.assertTrue(market["refreshable"])
        self.assertEqual(market["status"], "交易状态未知")
        self.assertEqual(market["calendar_code"], "calendar_uncovered:2027")
        self.assertIsNone(market["last_trading_day"], "未覆盖年份不得给出猜测的交易日")
        self.assertEqual(market["last_trading_day_code"], "calendar_uncovered:2027")

        # 行级：不能出现"休市"口径，也不能声称在交易
        for row in snap["rows"]:
            self.assertNotIn("周末休市", row["detail"], row["module"])
            self.assertNotIn("展示最近交易日收盘数据", row["detail"], row["module"])
        by_module = {r["module"]: r for r in snap["rows"]}
        self.assertIn("交易状态未知", by_module["市场资金"]["detail"])

        # 外部数据源行：进程内可能已有别的用例留下的统计，显式打空统计才测得到"未调用"分支
        from unittest import mock
        with mock.patch.object(h.data_service, "source_stats", return_value={}), \
                mock.patch.object(h.data_service, "provider_stats", return_value={}):
            src = h._sources_row()
        self.assertIn("交易状态未知", src["detail"])
        self.assertNotIn("休市", src["detail"])
        self.assertTrue(src["ok"], "未知不等于失败，不能把整行标红")

        # /api/data-health 的实际输出（不是只测 market_state）
        from flask import Flask
        import routes
        app = Flask(__name__)
        app.register_blueprint(routes.bp)
        resp = app.test_client().get("/api/data-health")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()["data"]["market"]
        self.assertIsNone(body["is_trading"])
        self.assertFalse(body["closed"])
        self.assertTrue(body["refreshable"])
        self.assertEqual(body["status"], "交易状态未知")
        self.assertEqual(body["calendar_code"], "calendar_uncovered:2027")
        self.assertIsNone(body["last_trading_day"])

    def test_C21b_confirmed_sessions_still_true_or_false(self):
        import data_health as h
        from datetime import datetime as _dt
        self._pin_now(_dt(2026, 12, 3, 10, 30))   # 周四上午
        self.assertEqual(h._session(), ("交易中", True))
        self.assertIs(h.snapshot()["market"]["is_trading"], True)

        import json as _json
        path = os.path.join(self.tmp.name, "holiday.json")
        with open(path, "w", encoding="utf-8") as f:
            _json.dump(dict(V2_2026, holidays=["2026-12-03"]), f)
        os.environ["MARKET_CALENDAR_FILE"] = path
        self.assertEqual(h._session(), ("节假日休市", False))
        market = h.snapshot()["market"]
        self.assertIs(market["is_trading"], False)
        self.assertTrue(market["closed"])

    def test_C22_last_trading_day_not_guessed(self):
        import data_health as h
        from datetime import date as _date

        info = h._last_trading_day_info(_date(2027, 1, 4))
        self.assertIsNone(info["date"])
        self.assertEqual(info["code"], "calendar_uncovered:2027")
        self.assertIsNone(h._last_trading_day(_date(2027, 1, 4)))

        # 覆盖内：受控日历里 10-01 是休市，回看到 09-30（周三）
        self.assertEqual(h._last_trading_day(_date(2026, 10, 1)), "20260930")

    def test_C22b_bundled_calendar_last_trading_day(self):
        import data_health as h
        from datetime import date as _date
        old = os.environ.pop("MARKET_CALENDAR_FILE", None)
        try:
            self.assertEqual(h._last_trading_day(_date(2026, 10, 5)), "20260930")
            self.assertIsNone(h._last_trading_day(_date(2027, 1, 4)))
        finally:
            if old is not None:
                os.environ["MARKET_CALENDAR_FILE"] = old


class TestStrictSchemaAndYears(CalendarFixture):
    """C23/C24：schema 与 years 不允许被 int() 静默截断。"""

    def test_C23_schema_bad_types(self):
        for bad in (2.9, True, 3, "2.0", "abc", [2]):
            cal = mc.load_calendar(self.write(dict(V2_2026, schema=bad),
                                              name="schema_%s.json" % str(bad).replace(".", "_")))
            self.assertEqual(cal["status"], "invalid", bad)
            self.assertFalse(cal["trusted"], bad)
            self.assertEqual(cal["detail"], "schema_unsupported", bad)
            self.assertIsNone(mc.trading_day_status("2026-10-08", cal)[0], bad)

    def test_C23b_schema_valid_forms(self):
        for ok in (2, "2"):
            cal = mc.load_calendar(self.write(dict(V2_2026, schema=ok),
                                              name="ok_schema_%s.json" % ok))
            self.assertEqual(cal["status"], "ok", ok)
            self.assertTrue(cal["trusted"], ok)
            self.assertEqual(cal["schema"], 2, ok)

    def test_C24_years_bad_types(self):
        for bad in ([2026.9], [True], ["26"], [2026.0], [None], [{}]):
            cal = mc.load_calendar(self.write(dict(V2_2026, years=bad),
                                              name="years_%s.json" % str(bad)[:6].replace(".", "_")))
            self.assertEqual(cal["status"], "invalid", bad)
            self.assertEqual(cal["detail"], "years_invalid", bad)
            self.assertFalse(cal["trusted"], bad)

    def test_C24b_years_valid_forms(self):
        for ok in ([2026], [2026, "2027"]):
            coverage = {"start": "2026-01-01", "end": "2027-12-31"}
            cal = mc.load_calendar(self.write(
                dict(V2_2026, years=ok, coverage=coverage),
                name="ok_years_%s.json" % len(ok)))
            self.assertEqual(cal["status"], "ok", ok)
            self.assertEqual(cal["years"], [2026, 2027] if len(ok) > 1 else [2026], ok)

    def test_C24c_v1_invalid_year_is_not_backfilled(self):
        v1 = {"year": 2026.9, "source": "上海证券交易所《2026年休市安排》",
              "holidays": ["2026-10-01"]}
        cal = mc.load_calendar(self.write(v1, name="v1_bad_year.json"))
        self.assertEqual(cal["status"], "invalid")
        self.assertEqual(cal["detail"], "years_invalid")
        self.assertFalse(cal["trusted"])


class TestSessionBoundaries(CalendarFixture):
    """C25/C26：2026-07-06 起上交所时段边界（秒级）。"""

    def _state(self, *args):
        from datetime import datetime as _dt
        cal = mc.load_calendar(self.write(V2_2026))
        return mc.market_state(now=_dt(*args), cal=cal)

    def test_C25_opening_auction_boundary(self):
        s = self._state(2026, 12, 3, 9, 14, 59)
        self.assertEqual((s["status"], s["session"], s["in_session"]),
                         ("未开盘", "pre_open", False))
        s = self._state(2026, 12, 3, 9, 15, 0)
        self.assertEqual((s["status"], s["session"], s["in_session"]),
                         ("开盘集合竞价", "opening_auction", True))
        s = self._state(2026, 12, 3, 9, 24, 59)
        self.assertEqual(s["session"], "opening_auction")
        s = self._state(2026, 12, 3, 9, 25, 0)
        self.assertEqual((s["status"], s["session"], s["in_session"]),
                         ("待连续竞价", "pre_continuous", False))
        self.assertTrue(s["refreshable"], "refreshable 与 in_session 独立")
        s = self._state(2026, 12, 3, 9, 29, 59)
        self.assertEqual(s["session"], "pre_continuous")
        s = self._state(2026, 12, 3, 9, 30, 0)
        self.assertEqual((s["status"], s["session"], s["in_session"]),
                         ("交易中", "morning", True))

    def test_C26_closing_auction_boundary(self):
        s = self._state(2026, 12, 3, 14, 56, 59)
        self.assertEqual((s["status"], s["session"], s["in_session"]),
                         ("交易中", "afternoon", True))
        s = self._state(2026, 12, 3, 14, 57, 0)
        self.assertEqual((s["status"], s["session"], s["in_session"]),
                         ("收盘集合竞价", "closing_auction", True))
        self.assertTrue(s["refreshable"])
        s = self._state(2026, 12, 3, 14, 59, 59)
        self.assertEqual(s["session"], "closing_auction")
        s = self._state(2026, 12, 3, 15, 0, 0)
        self.assertEqual((s["status"], s["session"], s["in_session"]),
                         ("已收盘", "closed", False))
        self.assertFalse(s["refreshable"])
        # 午休边界（回归：不能被收盘集合竞价覆盖）
        self.assertEqual(self._state(2026, 12, 3, 11, 30, 0)["session"], "lunch")
        self.assertEqual(self._state(2026, 12, 3, 13, 0, 0)["session"], "afternoon")


class TestNoWhitespaceTolerance(CalendarFixture):
    """C27/C28/C29：不做 strip、混合年份整体 fail-closed（调真实 load_calendar）。"""

    def test_C27_schema_with_whitespace_rejected(self):
        for bad in (" 2 ", "2 ", " 2", "\t2", "2\n"):
            cal = mc.load_calendar(
                self.write(dict(V2_2026, schema=bad),
                           name="ws_schema_%d.json" % len(bad)))
            self.assertEqual(cal["status"], "invalid", repr(bad))
            self.assertEqual(cal["detail"], "schema_unsupported", repr(bad))
            self.assertFalse(cal["trusted"], repr(bad))
            self.assertIsNone(mc.trading_day_status("2026-10-08", cal)[0], repr(bad))

    def test_C27b_clean_schema_string_still_accepted(self):
        cal = mc.load_calendar(self.write(dict(V2_2026, schema="2"), name="clean_schema.json"))
        self.assertEqual(cal["status"], "ok")
        self.assertEqual(cal["schema"], 2)

    def test_C28_years_with_whitespace_rejected(self):
        for bad in ([" 2026 "], ["2026 "], [" 2026"], ["2026\n"]):
            cal = mc.load_calendar(
                self.write(dict(V2_2026, years=bad),
                           name="ws_years_%d.json" % len(bad)))
            self.assertEqual(cal["status"], "invalid", repr(bad))
            self.assertEqual(cal["detail"], "years_invalid", repr(bad))
            self.assertFalse(cal["trusted"], repr(bad))

    def test_C28b_v1_year_with_whitespace_rejected(self):
        v1 = {"year": " 2026 ", "source": V2_2026["source"],
              "holidays": ["2026-10-01"]}
        cal = mc.load_calendar(self.write(v1, name="v1_ws_year.json"))
        self.assertEqual(cal["status"], "invalid")
        self.assertEqual(cal["detail"], "years_invalid")
        self.assertFalse(cal["trusted"])

    def test_C29_mixed_years_are_fail_closed(self):
        for bad in ([2026, 2026.9], [2026, True], [2026, "26"]):
            cal = mc.load_calendar(
                self.write(dict(V2_2026, years=bad),
                           name="mix_years_%d.json" % len(bad)))
            self.assertEqual(cal["status"], "invalid", repr(bad))
            self.assertEqual(cal["detail"], "years_invalid", repr(bad))
            self.assertFalse(cal["trusted"], repr(bad))
            # 合法的那个年份不能被"捡出来继续用"
            self.assertNotIn(2026, cal.get("years") or [], repr(bad))

    def test_C29b_v1_mixed_years_are_fail_closed(self):
        v1 = {"year": 2026, "years": [2026, 2026.9],
              "source": V2_2026["source"], "holidays": ["2026-10-01"]}
        cal = mc.load_calendar(self.write(v1, name="v1_mix.json"))
        self.assertEqual(cal["status"], "invalid")
        self.assertEqual(cal["detail"], "years_invalid")
        self.assertFalse(cal["trusted"])

    def test_C29c_valid_year_forms_still_ok(self):
        cal = mc.load_calendar(self.write(dict(V2_2026), name="ok2026.json"))
        self.assertEqual((cal["status"], cal["years"]), ("ok", [2026]))
        cal = mc.load_calendar(self.write(
            dict(V2_2026, years=[2026, "2027"],
                 coverage={"start": "2026-01-01", "end": "2027-12-31"}),
            name="ok2027.json"))
        self.assertEqual((cal["status"], cal["years"]), ("ok", [2026, 2027]))
        v1 = {"year": 2026, "source": V2_2026["source"], "holidays": ["2026-10-01"]}
        cal = mc.load_calendar(self.write(v1, name="v1_ok.json"))
        self.assertEqual((cal["status"], cal["years"]), ("ok", [2026]))
        # 重复年份去重规则不变
        cal = mc.load_calendar(self.write(dict(V2_2026, years=[2026, 2026, "2026"]),
                                         name="dup.json"))
        self.assertEqual((cal["status"], cal["years"]), ("ok", [2026]))


if __name__ == "__main__":
    unittest.main()
