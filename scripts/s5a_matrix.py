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


CASES = [c1, c2, c3, c4, c5, c6, c7, c8, c9, c10,
         c11, c12, c13, c14, c15, c16, c17, c18, c19, c20]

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
