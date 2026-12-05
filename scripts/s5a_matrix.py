#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S5-A 证据矩阵：C1–C20 逐条回放，输出一行一条 JSON（TEST_MATRIX §F）。

用法（离线，不访问真实行情网络）：
    python3 scripts/s5a_matrix.py            # 输出 JSON lines
    python3 scripts/s5a_matrix.py > logs/s5a_matrix.log

退出码：0 全部与预期一致；1 有偏差（会打印 verdict=FAIL 的那几条）。
"""

import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import market_calendar as mc  # noqa: E402

try:                          # 与单测同一套离线守卫（禁止真实网络）
    import offline_guard      # noqa: E402
    offline_guard.install()
except Exception:             # pragma: no cover
    offline_guard = None

TMP = tempfile.TemporaryDirectory()
FAILS = []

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


def _write(obj, name="market_calendar.json", raw=False):
    path = os.path.join(TMP.name, name)
    with open(path, "w", encoding="utf-8") as f:
        if raw:
            f.write(obj)
        else:
            json.dump(obj, f, ensure_ascii=False)
    return path


def _load(obj=None, raw=False, **overrides):
    data = dict(V2_2026)
    if obj is not None:
        data = obj
    if isinstance(data, dict):
        data = dict(data)
        data.update(overrides)
    return mc.load_calendar(_write(data, raw=raw))


def emit(case, inputs, expected, actual, note=""):
    ok = expected == actual
    if not ok:
        FAILS.append(case)
    print(json.dumps({
        "case": case,
        "inputs": inputs,
        "expected": expected,
        "actual": actual,
        "verdict": "PASS" if ok else "FAIL",
        "note": note,
        "fetched_at": None,
        "network": "not_used",
    }, ensure_ascii=False, sort_keys=True))


# ---------------------------------------------------------------- C1–C16
def c1():
    cal = _load()
    emit("C1", {"schema": 2, "years": [2026]},
         {"status": "ok", "configured": True, "trusted": True, "schema": 2,
          "exchange": "SSE", "years": [2026],
          "holiday_2026_10_01": [False, "节假日休市", "holiday"],
          "weekday_2026_10_08": [True, "工作日", "weekday"]},
         {"status": cal["status"], "configured": cal["configured"],
          "trusted": cal["trusted"], "schema": cal["schema"],
          "exchange": cal["exchange"], "years": cal["years"],
          "holiday_2026_10_01": list(mc.trading_day_status("2026-10-01", cal)),
          "weekday_2026_10_08": list(mc.trading_day_status("2026-10-08", cal))})


def c2():
    cal = mc.load_calendar(os.path.join(TMP.name, "nope.json"))
    tds = mc.trading_day_status("2026-10-01", cal)
    emit("C2", {"path": "missing"},
         {"status": "unavailable", "configured": False, "trusted": False,
          "error_has_unconfigured": True, "trading_day": None,
          "code": "calendar_unavailable"},
         {"status": cal["status"], "configured": cal["configured"],
          "trusted": cal["trusted"],
          "error_has_unconfigured": "未配置" in (cal["error"] or ""),
          "trading_day": tds[0], "code": tds[2]})


def c3():
    cal = mc.load_calendar(_write("{not json", "broken.json", raw=True))
    emit("C3", {"json": "{not json"},
         {"status": "invalid", "configured": False, "error_has_parse": True,
          "trading_day": None},
         {"status": cal["status"], "configured": cal["configured"],
          "error_has_parse": "无法解析" in (cal["error"] or ""),
          "trading_day": mc.trading_day_status("2026-10-01", cal)[0]})


def c4():
    cal = _load(holidays=[], special_closures=[], special_trading_days=[])
    emit("C4", {"holidays": []},
         {"status": "invalid", "configured": False, "detail": "no_valid_dates"},
         {"status": cal["status"], "configured": cal["configured"],
          "detail": cal["detail"]})


def c5():
    cal = _load(exchange="NYSE")
    tds = mc.trading_day_status("2026-10-08", cal)
    emit("C5", {"exchange": "NYSE"},
         {"status": "unavailable", "trusted": False, "detail": "exchange_unsupported",
          "trading_day": None, "code": "calendar_unavailable"},
         {"status": cal["status"], "trusted": cal["trusted"],
          "detail": cal["detail"], "trading_day": tds[0], "code": tds[2]})


def c6():
    cal = _load()
    tds = mc.trading_day_status("2027-01-01", cal)
    emit("C6", {"query": "2027-01-01", "years": [2026]},
         {"trading_day": None, "code": "calendar_uncovered:2027"},
         {"trading_day": tds[0], "code": tds[2]})


def c7():
    cal = _load()
    emit("C7", {"query": ["2026-12-31", "2027-01-01"]},
         {"2026_12_31": True, "2027_01_01": None, "code": "calendar_uncovered:2027"},
         {"2026_12_31": mc.trading_day_status("2026-12-31", cal)[0],
          "2027_01_01": mc.trading_day_status("2027-01-01", cal)[0],
          "code": mc.trading_day_status("2027-01-01", cal)[2]})


def c8():
    cal = _load()
    fixed = datetime(2026, 12, 3, 10, 30)
    baseline = mc.market_state(now=fixed, cal=cal)
    old = os.environ.get("TZ")
    seen = []
    try:
        for tz in ("UTC", "America/New_York", "Asia/Shanghai"):
            os.environ["TZ"] = tz
            time.tzset()
            st = mc.market_state(now=fixed, cal=cal)
            off = mc.now_shanghai().utcoffset()
            seen.append([st["status"], st["session"], st["trading_day"],
                         int(off.total_seconds()) if off else 0])
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()
    emit("C8", {"TZ": ["UTC", "America/New_York", "Asia/Shanghai"],
                "fixed_now": "2026-12-03T10:30"},
         {"identical": True, "state": [baseline["status"], baseline["session"],
                                       baseline["trading_day"], 28800]},
         {"identical": len({tuple(x) for x in seen}) == 1, "state": seen[0]})


def c9():
    cal = _load(special_closures=["2026-11-23"])
    emit("C9", {"special_closures": ["2026-11-23"]},
         [False, "交易所特别休市", "special_closure"],
         list(mc.trading_day_status("2026-11-23", cal)))


def c10():
    cal = _load(special_trading_days=["2026-11-21"])
    emit("C10", {"special_trading_days": ["2026-11-21"], "weekday": "Saturday"},
         {"status": [True, "交易所特别交易日", "special_trading_day"],
          "legacy": [True, "调休补班"]},
         {"status": list(mc.trading_day_status("2026-11-21", cal)),
          "legacy": list(mc.is_trading_day(date(2026, 11, 21), cal))})


def c11():
    v1 = {"year": 2026, "source": "上海证券交易所《2026年休市安排》",
          "holidays": ["2026-01-01", "2026-10-01"],
          "extra_trading_days": ["2026-02-14"]}
    cal = mc.load_calendar(_write(v1, "v1.json"))
    emit("C11", {"schema": "v1"},
         {"schema": 1, "status": "ok", "configured": True, "trusted": True,
          "exchange_source": "inferred", "years": [2026],
          "coverage": ["2026-01-01", "2026-12-31"],
          "extra_days": ["2026-02-14"],
          "holiday": [False, "节假日休市", "holiday"]},
         {"schema": cal["schema"], "status": cal["status"],
          "configured": cal["configured"], "trusted": cal["trusted"],
          "exchange_source": cal["exchange_source"], "years": cal["years"],
          "coverage": [cal["coverage"]["start"].isoformat(),
                       cal["coverage"]["end"].isoformat()],
          "extra_days": [d.isoformat() for d in sorted(cal["extra"])],
          "holiday": list(mc.trading_day_status("2026-10-01", cal))})


def c12():
    v1 = {"year": 2026, "source": "国务院办公厅 2026 年节假日安排通知",
          "holidays": ["2026-10-01"], "extra_trading_days": ["2026-02-14"]}
    cal = mc.load_calendar(_write(v1, "v1_state.json"))
    emit("C12", {"source": "国务院办公厅", "extra": ["2026-02-14"]},
         {"trusted": False, "code": "calendar_unverified_source",
          "legacy_extra": [True, "调休补班"],
          "freshness_extra": [None, "extra_ignored_non_exchange"],
          "other_day": [None, "calendar_unverified_source"]},
         {"trusted": cal["trusted"], "code": cal["code"],
          "legacy_extra": list(mc.is_trading_day(date(2026, 2, 14), cal)),
          "freshness_extra": [mc.trading_day_status("2026-02-14", cal)[0],
                              mc.trading_day_status("2026-02-14", cal)[2]],
          "other_day": [mc.trading_day_status("2026-06-01", cal)[0],
                        mc.trading_day_status("2026-06-01", cal)[2]]})


def c13():
    cal = mc.load_calendar(_write({
        "schema": 2, "exchange": "SSE", "timezone": "Asia/Shanghai",
        "years": [2028], "coverage": {"start": "2028-01-01", "end": "2028-12-31"},
        "source": "上海证券交易所《2028年休市安排》", "holidays": ["2028-10-02"],
    }, "leap.json"))
    emit("C13", {"years": [2028]},
         {"2028_02_29": True, "2028_12_31": False, "out_of_coverage": None,
          "code": "calendar_uncovered:2027"},
         {"2028_02_29": mc.trading_day_status("2028-02-29", cal)[0],
          "2028_12_31": mc.trading_day_status("2028-12-31", cal)[0],
          "out_of_coverage": mc.trading_day_status("2027-01-01", cal)[0],
          "code": mc.trading_day_status("2027-01-01", cal)[2]})


def c14():
    cal = _load(holidays=["2026-10-01", "2026-10-01", "2026-13-40", "bad", "2026-10-02"])
    emit("C14", {"holidays": ["2026-10-01", "2026-10-01", "2026-13-40", "bad",
                              "2026-10-02"]},
         {"status": "ok", "holiday_count": 2, "warned": True,
          "trading_day": False},
         {"status": cal["status"], "holiday_count": len(cal["holidays"]),
          "warned": any("非法日期" in w for w in cal["warnings"]),
          "trading_day": mc.trading_day_status("2026-10-01", cal)[0]})


def c15():
    cal = mc.load_calendar(_write({
        "schema": 2, "exchange": "SSE", "timezone": "Asia/Shanghai",
        "years": [2025], "coverage": {"start": "2025-01-01", "end": "2027-12-31"},
        "source": "上海证券交易所《2025年休市安排》", "holidays": ["2025-10-01"],
    }, "c15.json"))
    emit("C15", {"years": [2025], "coverage": "2025-01-01..2027-12-31",
                 "query": "2026-06-01"},
         {"trading_day": None, "code": "calendar_uncovered:2026",
          "covered_year": True},
         {"trading_day": mc.trading_day_status("2026-06-01", cal)[0],
          "code": mc.trading_day_status("2026-06-01", cal)[2],
          "covered_year": mc.trading_day_status("2025-06-02", cal)[0]})


def c16():
    cal = _load()
    info = mc.last_trading_day_info(date(2026, 1, 1), cal)
    emit("C16", {"query": "2026-01-01（跨年回看）"},
         {"date": None, "code": "calendar_uncovered:2025",
          "same_day": "2026-01-05"},
         {"date": info["date"], "code": info["code"],
          "same_day": mc.last_trading_day(date(2026, 1, 5), cal).isoformat()})


# ---------------------------------------------------------------- C17–C19
def c17():
    cal = _load()
    unknown = mc.market_state(now=datetime(2027, 1, 4, 10, 0), cal=cal)
    covered = mc.market_state(now=datetime(2026, 12, 3, 10, 0), cal=cal)
    emit("C17", {"unknown_now": "2027-01-04T10:00", "covered_now": "2026-12-03T10:00"},
         {"unknown": {"status": "交易状态未知", "trading_day": None,
                      "in_session": False, "refreshable": True,
                      "code": "calendar_uncovered:2027"},
          "covered": {"status": "交易中", "trading_day": True, "in_session": True}},
         {"unknown": {"status": unknown["status"], "trading_day": unknown["trading_day"],
                      "in_session": unknown["in_session"],
                      "refreshable": unknown["refreshable"],
                      "code": unknown["calendar_code"]},
          "covered": {"status": covered["status"], "trading_day": covered["trading_day"],
                      "in_session": covered["in_session"]}})


def c18():
    import data_service as d
    old_file, old_save = d._CACHE_FILE, d._save_cache
    old_ms = d.market_state
    try:
        d._CACHE_FILE = os.path.join(TMP.name, "cache.json")
        d._save_cache = lambda *a, **k: True
        d._IN_MEMORY_CACHE.clear()
        d._LAST_SUCCESS.clear()
        d.market_state = lambda now=None, cal=None: {
            "status": "交易状态未知", "session": "unknown", "trading_day": None,
            "in_session": False, "refreshable": True, "calendar_status": "ok",
            "calendar_code": "calendar_uncovered:2027", "calendar_detail": "",
            "calendar_trusted": True, "timezone": "Asia/Shanghai",
            "now": "2027-01-04T10:00:00+08:00"}
        calls = {"n": 0}

        def fetcher():
            calls["n"] += 1
            return {"v": calls["n"]}

        key = "s5a_matrix_unknown_refresh"
        for _ in range(3):
            d._cached_get(key, fetcher, ttl=8)
        after_ttl = calls["n"]
        d._IN_MEMORY_CACHE[key]["time"] -= 60
        d._cached_get(key, fetcher, ttl=8)
        d.wait_background(2.0)
        after_expiry = calls["n"]
        emit("C18", {"calendar": "uncovered", "calls_within_ttl": 3,
                     "then_memory_aged_60s": True},
             {"market_status": ["交易状态未知", True],
              "upstream_within_ttl": 1, "after_expiry_resumed": True},
             {"market_status": list(d._market_status()),
              "upstream_within_ttl": after_ttl,
              "after_expiry_resumed": 2 <= after_expiry <= 3},
             note="单飞/受控刷新：TTL 内只打 %d 次上游；过期后恢复刷新（累计 %d 次），"
                  "既不热循环也不无限期暂停" % (after_ttl, after_expiry))
    finally:
        d._CACHE_FILE, d._save_cache = old_file, old_save
        d.market_state = old_ms
        d._IN_MEMORY_CACHE.clear()
        d._LAST_SUCCESS.clear()


def c19():
    cal_path = _write(V2_2026, "c19.json")
    script = os.path.join(TMP.name, "tz_probe.py")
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
            "  'local_hour': datetime.now().hour, 'sh_hour': mc.now_shanghai().hour},\n"
            "  ensure_ascii=False))\n" % (ROOT, cal_path))
    outs = []
    for tz in ("UTC", "America/New_York", "Asia/Shanghai"):
        env = dict(os.environ, TZ=tz)
        p = subprocess.run([sys.executable, script], env=env, capture_output=True,
                           text=True, timeout=60)
        outs.append({"tz": tz, "rc": p.returncode,
                     **json.loads(p.stdout.strip().splitlines()[-1])})
    emit("C19", {"TZ": ["UTC", "America/New_York", "Asia/Shanghai"]},
         {"offset": [28800], "status": ["交易中"], "session": ["morning"],
          "local_differs_under_utc": True},
         {"offset": sorted({int(o["offset"]) for o in outs}),
          "status": sorted({o["status"] for o in outs}),
          "session": sorted({o["session"] for o in outs}),
          "local_differs_under_utc": outs[0]["local_hour"] != outs[0]["sh_hour"]},
         note="；".join("%s: local=%02d sh=%02d" % (o["tz"], o["local_hour"],
                                                   o["sh_hour"]) for o in outs))


def c20():
    cal = mc.load_calendar(mc.DEFAULT_CALENDAR)
    v1 = {"year": 2026, "source": cal["source"],
          "holidays": sorted(d.isoformat() for d in cal["holidays"]),
          "extra_trading_days": []}
    cal1 = mc.load_calendar(_write(v1, "v1_bundled.json"))
    days = ["2026-01-01", "2026-01-05", "2026-02-16", "2026-10-08", "2026-12-31"]
    emit("C20", {"bundled": os.path.basename(mc.DEFAULT_CALENDAR)},
         {"status": "ok", "schema": 2, "exchange": "SSE", "years": [2026],
          "holiday_count": 19, "extra": 0, "v1_same_answers": True},
         {"status": cal["status"], "schema": cal["schema"],
          "exchange": cal["exchange"], "years": cal["years"],
          "holiday_count": len(cal["holidays"]), "extra": len(cal["extra"]),
          "v1_same_answers": all(mc.trading_day_status(x, cal1) ==
                                 mc.trading_day_status(x, cal) for x in days)})


def c21():
    """data_health 三态：未覆盖年份不得输出 is_trading=true / closed=true。"""
    import data_health as h
    from datetime import datetime as _dt
    env_old = os.environ.get("MARKET_CALENDAR_FILE")
    os.environ["MARKET_CALENDAR_FILE"] = _write(dict(V2_2026), "dh2026.json")
    old_now = mc.now_shanghai
    old_cache = h.data_service._CACHE_FILE
    cache_tmp = tempfile.TemporaryDirectory()
    h.data_service._CACHE_FILE = os.path.join(cache_tmp.name, "cache.json")
    try:
        mc.now_shanghai = lambda: _dt(2027, 1, 4, 10, 0, tzinfo=mc.shanghai_tz())
        session, trading_day = h._session()
        m = h.snapshot()["market"]
        actual = {"session": session, "trading_day": trading_day,
                  "is_trading": m["is_trading"], "closed": m["closed"],
                  "refreshable": m["refreshable"], "status": m["status"],
                  "calendar_code": m["calendar_code"],
                  "last_trading_day": m["last_trading_day"]}
    finally:
        mc.now_shanghai = old_now
        h.data_service._CACHE_FILE = old_cache
        cache_tmp.cleanup()
        if env_old is None:
            os.environ.pop("MARKET_CALENDAR_FILE", None)
        else:
            os.environ["MARKET_CALENDAR_FILE"] = env_old
    emit("C21", {"calendar": "2026 only", "now": "2027-01-04T10:00+08:00"},
         {"session": "交易状态未知", "trading_day": None, "is_trading": None,
          "closed": False, "refreshable": True, "status": "交易状态未知",
          "calendar_code": "calendar_uncovered:2027", "last_trading_day": None},
         actual)


def c22():
    """未覆盖年份的最近交易日本人：返回 None + 原因，不再按星期几猜。"""
    import data_health as h
    from datetime import date as _date
    env_old = os.environ.get("MARKET_CALENDAR_FILE")
    os.environ["MARKET_CALENDAR_FILE"] = _write(dict(V2_2026), "lt2026.json")
    try:
        info = h._last_trading_day_info(_date(2027, 1, 4))
        actual = {"date": info["date"].isoformat() if info["date"] else None,
                  "code": info["code"],
                  "legacy": h._last_trading_day(_date(2027, 1, 4)),
                  "in_2026": h._last_trading_day(_date(2026, 10, 1))}
    finally:
        if env_old is None:
            os.environ.pop("MARKET_CALENDAR_FILE", None)
        else:
            os.environ["MARKET_CALENDAR_FILE"] = env_old
    emit("C22", {"today": "2027-01-04"},
         {"date": None, "code": "calendar_uncovered:2027",
          "legacy": None, "in_2026": "20260930"}, actual)


def c23():
    """schema 非法类型：bool / 浮点 / 带小数点字符串都必须 invalid。"""
    actual = {}
    for bad in (2.9, True, "2.0", 3):
        cal = _load(schema=bad)
        actual[repr(bad)] = [cal["status"], cal["detail"], bool(cal["trusted"])]
    emit("C23", {"schema": ["2.9", "true", "\"2.0\"", "3"]},
         {k: ["invalid", "schema_unsupported", False] for k in actual}, actual)


def c24():
    """years 非法类型：浮点/布尔/两位数字符串都必须 invalid，不得截断成整数。"""
    actual = {}
    for bad in ([2026.9], [True], ["26"], [2026.0]):
        cal = _load(years=bad)
        actual[repr(bad)] = [cal["status"], cal["detail"], bool(cal["trusted"])]
    v1 = mc.load_calendar(_write({"year": 2026.9, "source": V2_2026["source"],
                                  "holidays": ["2026-10-01"]}, "v1_bad_year.json"))
    actual["v1 year=2026.9"] = [v1["status"], v1["detail"], bool(v1["trusted"])]
    emit("C24", {"years": ["[2026.9]", "[true]", "['26']", "[2026.0]"]},
         {k: ["invalid", "years_invalid", False] for k in actual}, actual)


def c25():
    """09:25 开盘集合竞价结束边界：秒级切换，refreshable 与 in_session 独立。"""
    from datetime import datetime as _dt
    cal = _load()
    def st(hh, mm, ss):
        s = mc.market_state(now=_dt(2026, 12, 3, hh, mm, ss), cal=cal)
        return [s["status"], s["session"], s["in_session"], s["refreshable"]]
    actual = {"09:14:59": st(9, 14, 59), "09:15:00": st(9, 15, 0),
              "09:24:59": st(9, 24, 59), "09:25:00": st(9, 25, 0),
              "09:29:59": st(9, 29, 59), "09:30:00": st(9, 30, 0)}
    emit("C25", {"date": "2026-12-03"},
         {"09:14:59": ["未开盘", "pre_open", False, False],
          "09:15:00": ["开盘集合竞价", "opening_auction", True, True],
          "09:24:59": ["开盘集合竞价", "opening_auction", True, True],
          "09:25:00": ["待连续竞价", "pre_continuous", False, True],
          "09:29:59": ["待连续竞价", "pre_continuous", False, True],
          "09:30:00": ["交易中", "morning", True, True]}, actual)


def c26():
    """14:57 收盘集合竞价边界 + 午休边界回归。"""
    from datetime import datetime as _dt
    cal = _load()
    def st(hh, mm, ss):
        s = mc.market_state(now=_dt(2026, 12, 3, hh, mm, ss), cal=cal)
        return [s["status"], s["session"], s["in_session"], s["refreshable"]]
    actual = {"11:29:59": st(11, 29, 59), "11:30:00": st(11, 30, 0),
              "13:00:00": st(13, 0, 0), "14:56:59": st(14, 56, 59),
              "14:57:00": st(14, 57, 0), "14:59:59": st(14, 59, 59),
              "15:00:00": st(15, 0, 0)}
    emit("C26", {"date": "2026-12-03"},
         {"11:29:59": ["交易中", "morning", True, True],
          "11:30:00": ["午间休盘", "lunch", False, False],
          "13:00:00": ["交易中", "afternoon", True, True],
          "14:56:59": ["交易中", "afternoon", True, True],
          "14:57:00": ["收盘集合竞价", "closing_auction", True, True],
          "14:59:59": ["收盘集合竞价", "closing_auction", True, True],
          "15:00:00": ["已收盘", "closed", False, False]}, actual)


def c27():
    """schema 带首尾空白/换行的字符串必须拒绝（不允许 strip 后接受）。"""
    actual = {}
    for bad in (" 2 ", "2 ", " 2", "\t2", "2\n"):
        cal = _load(schema=bad)
        actual[repr(bad)] = [cal["status"], cal["detail"], bool(cal["trusted"])]
    actual['"2"'] = [(_c := _load(schema="2"))["status"], _c["schema"],
                     bool(_c["trusted"])]
    emit("C27", {"schema": ["' 2 '", "'2 '", "' 2'", "'\\t2'", "'2\\n'"], "clean": '"2"'},
         dict({k: ["invalid", "schema_unsupported", False]
               for k in list(actual)[:-1]}, **{'"2"': ["ok", 2, True]}), actual)


def c28():
    """years/year 带首尾空白必须拒绝；v1 显式 year 同理。"""
    actual = {}
    for bad in ([" 2026 "], ["2026 "], [" 2026"], ["2026\n"]):
        cal = _load(years=bad)
        actual[repr(bad)] = [cal["status"], cal["detail"], bool(cal["trusted"])]
    v1 = mc.load_calendar(_write({"year": " 2026 ", "source": V2_2026["source"],
                                  "holidays": ["2026-10-01"]}, "v1_ws.json"))
    actual["v1 year=' 2026 '"] = [v1["status"], v1["detail"], bool(v1["trusted"])]
    emit("C28", {"years": ["[' 2026 ']", "['2026 ']", "[' 2026']"], "v1_year": "' 2026 '"},
         {k: ["invalid", "years_invalid", False] for k in actual}, actual)


def c29():
    """合法+非法年份混合：整体 invalid/untrusted，不能挑出合法项继续用。"""
    actual = {}
    for bad in ([2026, 2026.9], [2026, True], [2026, "26"]):
        cal = _load(years=bad)
        actual[repr(bad)] = [cal["status"], cal["detail"], bool(cal["trusted"]),
                             list(cal.get("years") or [])]
    v1 = mc.load_calendar(_write({"year": 2026, "years": [2026, 2026.9],
                                  "source": V2_2026["source"],
                                  "holidays": ["2026-10-01"]}, "v1_mix.json"))
    actual["v1 year+years 混合"] = [v1["status"], v1["detail"], bool(v1["trusted"]),
                                   list(v1.get("years") or [])]
    ok = _load(years=[2026, "2027"],
               coverage={"start": "2026-01-01", "end": "2027-12-31"})
    actual["[2026,'2027']"] = [ok["status"], ok["years"], bool(ok["trusted"])]
    emit("C29", {"years": ["[2026,2026.9]", "[2026,true]", "[2026,'26']"]},
         dict({k: ["invalid", "years_invalid", False, []]
               for k in list(actual)[:-1]},
              **{"[2026,'2027']": ["ok", [2026, 2027], True]}), actual)


CASES = [c1, c2, c3, c4, c5, c6, c7, c8, c9, c10,
         c11, c12, c13, c14, c15, c16, c17, c18, c19, c20,
         c21, c22, c23, c24, c25, c26, c27, c28, c29]

if __name__ == "__main__":
    if "--state" in sys.argv:
        print(json.dumps(mc.calendar_state(), ensure_ascii=False, indent=2,
                         sort_keys=True))
        sys.exit(0)
    try:
        for fn in CASES:
            fn()
    finally:
        if offline_guard is not None:
            offline_guard.stop()
        TMP.cleanup()
    print(json.dumps({"summary": {"cases": len(CASES),
                                  "failed": FAILS,
                                  "verdict": "PASS" if not FAILS else "FAIL"}},
                     ensure_ascii=False, sort_keys=True))
    sys.exit(0 if not FAILS else 1)
