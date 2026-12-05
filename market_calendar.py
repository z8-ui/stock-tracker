# -*- coding: utf-8 -*-
"""交易日历（交易所休市安排 / 特别交易日），schema v2。

为什么单独一个文件
------------------
`_market_status` 原来只判断「周末」，于是国庆、春节期间会被当成交易日：
接口返回上一交易日的旧数据，页面照样标"交易中"，这就是把旧数据当实时数据。
但节假日安排每年由交易所公告、还会有调休，硬编码一份假的日历比不写更糟。

S5-A 起这里只做「机制 + 校验」，不做「事实」：
  - 只有**交易所来源**（SSE）且**覆盖该年份**的日历才能回答「是不是交易日」；
  - 没有日历 / 文件损坏 / 交易所不认识 / 该年份未覆盖 → 三态返回 None
    （无法确认），**不退回"周一到周五就是交易日"**；
  - 旧 `is_trading_day()` 保留 `(bool, reason)` 兼容签名与旧的周末推断，
    但新代码（freshness / 交易状态 / 刷新策略）必须用 `trading_day_status()`，
    不能把旧兼容包装的 weekday 推断当成交易所事实。

文件格式
--------
v2（推荐）：

    {
      "schema": 2,
      "exchange": "SSE",
      "timezone": "Asia/Shanghai",
      "years": [2026],
      "coverage": {"start": "2026-01-01", "end": "2026-12-31"},
      "source": "上海证券交易所《2026年休市安排》",
      "source_url": "https://...",
      "published_at": "2025-12-22",
      "holidays": ["2026-01-01"],             # 法定休市（工作日）
      "special_closures": [],                 # 交易所临时休市
      "special_trading_days": []              # 交易所特别交易日（含周末补班）
    }

v1（历史文件，仍兼容）：

    {"year": 2026, "source": "...", "holidays": [...], "extra_trading_days": [...]}

    v1 视为「只覆盖 year 这一年」；exchange 只能从 source 文本推断，
    推断不出来就是「来源未验证」，不能用于 freshness。

覆盖判定（D3）：`day.year in years` 且 `coverage.start <= day <= coverage.end`
**两个条件同时成立**。只落在 coverage 范围内、但年份没写进 years 的，
一律 `calendar_uncovered:<year>`，不猜。
"""

import json
import os
import time as _time
from datetime import date, datetime, timedelta, timezone as _timezone

try:                                    # Python 3.9+
    from zoneinfo import ZoneInfo
except ImportError:                     # pragma: no cover - 3.8 兜底
    ZoneInfo = None

_ROOT = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CALENDAR = os.path.join(_ROOT, "market_calendar.json")

SHANGHAI_TZ = "Asia/Shanghai"
SUPPORTED_EXCHANGES = ("SSE",)
SUPPORTED_SCHEMAS = (1, 2)
_SSE_HINTS = ("上海证券交易所", "上交所", "SSE")

# 交易时段（分钟，自 00:00 起算）
_M_0915 = 9 * 60 + 15
_M_0930 = 9 * 60 + 30
_M_1130 = 11 * 60 + 30
_M_1300 = 13 * 60
_M_1500 = 15 * 60


# ------------------------------------------------------------------
#  上海时区：永远不读服务器本地时区
# ------------------------------------------------------------------
def shanghai_tz():
    """Asia/Shanghai 时区对象；系统缺 tzdata 时退回固定 +08:00。"""
    if ZoneInfo is not None:
        try:
            return ZoneInfo(SHANGHAI_TZ)
        except Exception:               # pragma: no cover - 缺 tzdata 的环境
            pass
    # 中国 1991 年后无夏令时，固定 +08:00 与 Asia/Shanghai 等价
    return _timezone(timedelta(hours=8), SHANGHAI_TZ)


def now_shanghai():
    """当前上海时间（aware）。与进程 TZ / 服务器本地时区无关。"""
    return datetime.fromtimestamp(_time.time(), shanghai_tz())


def _as_shanghai(now=None):
    """把 None / naive datetime / date / aware datetime 统一成上海 aware datetime。"""
    tz = shanghai_tz()
    if now is None:
        return now_shanghai()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=tz)
        return now.astimezone(tz)
    d = _as_date(now)
    if d is None:
        return now_shanghai()
    return datetime(d.year, d.month, d.day, tzinfo=tz)


# ------------------------------------------------------------------
#  解析工具
# ------------------------------------------------------------------
def _as_date(value):
    """date / datetime / 'YYYY-MM-DD' / 'YYYYMMDD' → date；非法返回 None。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        s = value.strip()
        if len(s) == 8 and s.isdigit():
            try:
                return date(int(s[:4]), int(s[4:6]), int(s[6:]))
            except ValueError:
                return None
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            return None
    return None


def _iso(d):
    return d.isoformat() if isinstance(d, date) else ""


def _parse_days(items, problems=None, field="holidays"):
    """解析日期列表：去重、跳过非法日期（并记录），不因为一条坏值丢整份日历。"""
    out = set()
    if items is None:
        return out
    if not isinstance(items, (list, tuple, set)):
        if problems is not None:
            problems.append("%s 不是列表" % field)
        return out
    for x in items:
        d = _as_date(x) if not isinstance(x, date) else x
        if d is None:
            if problems is not None:
                problems.append("%s 含非法日期：%r" % (field, x))
            continue
        out.add(d)
    return out


def _parse_years(raw, problems):
    if raw is None:
        return []
    if isinstance(raw, int) and not isinstance(raw, bool):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        problems.append("years 不是列表")
        return []
    out = set()
    for x in raw:
        if isinstance(x, bool):
            problems.append("years 含非法年份：%r" % (x,))
            continue
        try:
            y = int(x)
        except (TypeError, ValueError):
            problems.append("years 含非法年份：%r" % (x,))
            continue
        if not (1990 <= y <= 2100):
            problems.append("years 含越界年份：%r" % (x,))
            continue
        out.add(y)
    return sorted(out)


def _parse_coverage(raw, problems):
    """返回 (start, end)，任一缺失返回 (None, None)。"""
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        problems.append("coverage 不是对象")
        return None, None
    start = _as_date(raw.get("start"))
    end = _as_date(raw.get("end"))
    if start is None or end is None:
        problems.append("coverage.start/end 缺失或非法")
        return None, None
    return start, end


# ------------------------------------------------------------------
#  日历加载与校验
# ------------------------------------------------------------------
def _empty_calendar(path):
    return {
        "status": "unavailable",         # ok | invalid | unavailable
        "code": "calendar_unavailable",  # 粗粒度：给 freshness 用
        "detail": "",                    # 细粒度：给诊断用
        "configured": False,             # 结构有效且有日期（旧字段语义）
        "trusted": False,                # 交易所来源 + 上海时区 + 覆盖有效
        "schema": 0,
        "exchange": "",
        "exchange_source": "none",       # explicit | inferred | none
        "timezone": SHANGHAI_TZ,
        "years": [],
        "coverage": {"start": None, "end": None},
        "closures": set(),               # 法定/常规休市
        "special_closures": set(),       # 交易所临时休市
        "holidays": set(),               # closures + special_closures（兼容旧字段）
        "special_trading_days": set(),
        "extra": set(),                  # v1 extra_trading_days + v2 special_trading_days
        "extra_trusted": set(),          # 只在 trusted 日历里才非空
        "extra_untrusted": set(),
        "source": "",
        "source_url": "",
        "published_at": "",
        "error": None,
        "warnings": [],
        "path": path,
    }


def _fail(cal, status, detail, error, code="calendar_unavailable"):
    cal["status"] = status
    cal["detail"] = detail
    cal["error"] = error
    cal["code"] = code
    cal["configured"] = False
    cal["trusted"] = False
    return cal


def load_calendar(path=None):
    """读取并校验交易日历。

    返回 dict（旧字段全部保留：holidays / extra / configured / source / error / path）：
      status       ok | invalid | unavailable
      code         粗粒度原因，`trading_day_status` 原样透出：
                   calendar_unavailable / calendar_unverified_source / ""
      detail       细粒度原因（missing_file / unreadable_json / no_valid_dates /
                   schema_unsupported / exchange_unsupported / timezone_unsupported /
                   years_missing / coverage_unusable / coverage_mismatch /
                   exchange_unverified）
      configured   结构有效且有日期（旧语义：这份日历能不能驱动 is_trading_day）
      trusted      交易所来源 + Asia/Shanghai + 覆盖有效（能否作为交易事实）
      years        已声明覆盖的年份（升序）
      coverage     {"start": date|None, "end": date|None}
    """
    path = path or os.environ.get("MARKET_CALENDAR_FILE") or DEFAULT_CALENDAR
    cal = _empty_calendar(path)

    if not os.path.exists(path):
        cal["detail"] = "missing_file"
        cal["error"] = "未配置 market_calendar.json（无法确认交易日，节假日/跨年一律按未知处理）"
        return cal

    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        cal["detail"] = "unreadable_json"
        cal["error"] = "日历文件无法解析：%s" % type(e).__name__
        cal["status"] = "invalid"
        return cal

    if not isinstance(raw, dict):
        return _fail(cal, "invalid", "not_object", "日历文件顶层不是 JSON 对象")

    problems = []
    warnings = cal["warnings"]
    cal["source"] = str(raw.get("source") or "")
    cal["source_url"] = str(raw.get("source_url") or "")
    cal["published_at"] = str(raw.get("published_at") or "")

    # ---- schema ----
    schema_raw = raw.get("schema")
    if schema_raw is None:
        schema = 1                       # v1：没有 schema 字段
    else:
        try:
            schema = int(schema_raw)
        except (TypeError, ValueError):
            return _fail(cal, "invalid", "schema_unsupported",
                         "日历 schema=%r 无法识别" % (schema_raw,))
        if schema not in SUPPORTED_SCHEMAS:
            return _fail(cal, "invalid", "schema_unsupported",
                         "日历 schema=%r 不受支持（支持 1/2）" % (schema_raw,))
    cal["schema"] = schema

    # ---- exchange ----
    exchange_raw = raw.get("exchange")
    if exchange_raw:
        exchange = str(exchange_raw).strip().upper()
        cal["exchange_source"] = "explicit"
    else:
        exchange = ""
        for hint in _SSE_HINTS:
            if hint and hint in cal["source"]:
                exchange = "SSE"
                cal["exchange_source"] = "inferred"
                break
        else:
            cal["exchange_source"] = "none"
    cal["exchange"] = exchange
    if exchange and exchange not in SUPPORTED_EXCHANGES:
        return _fail(cal, "unavailable", "exchange_unsupported",
                     "日历交易所 %s 不受支持（仅支持 %s）"
                     % (exchange, "/".join(SUPPORTED_EXCHANGES)))
    if schema == 2 and not exchange:
        return _fail(cal, "invalid", "exchange_missing",
                     "schema=2 的日历必须声明 exchange（如 SSE）")

    # ---- timezone ----
    tz_raw = raw.get("timezone")
    if tz_raw:
        tz = str(tz_raw).strip()
        if tz != SHANGHAI_TZ:
            return _fail(cal, "unavailable", "timezone_unsupported",
                         "日历时区 %s 不受支持（仅支持 %s）" % (tz, SHANGHAI_TZ))
        cal["timezone"] = tz
    elif schema == 2:
        return _fail(cal, "invalid", "timezone_missing",
                     "schema=2 的日历必须声明 timezone=Asia/Shanghai")
    # v1 没有 timezone 字段：按 A 股惯例视为 Asia/Shanghai（不改任何数据）

    # ---- 日期 ----
    cal["closures"] = _parse_days(raw.get("holidays"), problems, "holidays")
    cal["special_closures"] = _parse_days(raw.get("special_closures"), problems,
                                          "special_closures")
    cal["special_trading_days"] = _parse_days(raw.get("special_trading_days"), problems,
                                              "special_trading_days")
    extra_v1 = _parse_days(raw.get("extra_trading_days"), problems, "extra_trading_days")
    cal["holidays"] = cal["closures"] | cal["special_closures"]
    cal["extra"] = extra_v1 | cal["special_trading_days"]

    if not cal["holidays"] and not cal["extra"]:
        return _fail(cal, "invalid", "no_valid_dates", "日历文件存在但没有有效日期")

    # ---- years / coverage ----
    years = _parse_years(raw.get("years"), problems)
    if not years and schema == 1:
        # v1 兼容：优先用 year，缺省时只能从已有日期反推覆盖年份
        years = _parse_years(raw.get("year"), problems)
        if not years:
            years = sorted({d.year for d in (cal["holidays"] | cal["extra"])})
        if not years:
            return _fail(cal, "invalid", "years_missing",
                         "v1 日历缺少 year，且无法从日期反推覆盖年份")
    if not years:
        return _fail(cal, "invalid", "years_missing",
                     "schema=2 的日历必须声明非空 years")
    cal["years"] = years

    start, end = _parse_coverage(raw.get("coverage"), problems)
    if start is None or end is None:
        if schema == 2:
            return _fail(cal, "invalid", "coverage_unusable",
                         "schema=2 的日历必须声明 coverage.start/end（ISO 日期）")
        start, end = date(years[0], 1, 1), date(years[-1], 12, 31)
    if start > end:
        return _fail(cal, "invalid", "coverage_unusable",
                     "coverage.start %s 晚于 coverage.end %s"
                     % (start.isoformat(), end.isoformat()))
    cal["coverage"] = {"start": start, "end": end}

    # years 里的每一年都必须被 coverage 完整覆盖；否则年份与覆盖区间自相矛盾
    for y in years:
        if not (start <= date(y, 1, 1) and date(y, 12, 31) <= end):
            return _fail(cal, "invalid", "coverage_mismatch",
                         "years 声明的 %d 年未被 coverage %s..%s 完整覆盖"
                         % (y, start.isoformat(), end.isoformat()))

    # 休市日/特别交易日落在 coverage 之外：保留数据但明确标注，不静默用
    for d in sorted(cal["holidays"] | cal["extra"]):
        if not (start <= d <= end) or d.year not in years:
            warnings.append("date_outside_coverage:%s" % d.isoformat())
    for d in sorted(cal["holidays"] & cal["extra"]):
        warnings.append("date_both_closed_and_trading:%s" % d.isoformat())

    # ---- 可信度 ----
    cal["status"] = "ok"
    cal["configured"] = True
    if not exchange:
        cal["code"] = "calendar_unverified_source"
        cal["detail"] = "exchange_unverified"
        cal["error"] = ("日历未声明交易所，且 source 无法识别为交易所公告"
                        "（来源未验证，不能作为交易事实）")
        cal["trusted"] = False
    else:
        cal["code"] = ""
        cal["detail"] = ""
        cal["error"] = None
        cal["trusted"] = True

    if cal["trusted"]:
        cal["extra_trusted"] = set(cal["extra"])
        cal["extra_untrusted"] = set()
    else:
        cal["extra_trusted"] = set()
        cal["extra_untrusted"] = set(cal["extra"])

    if problems:
        warnings.extend(problems)
    return cal


# ------------------------------------------------------------------
#  查询
# ------------------------------------------------------------------
def _covered(day, cal):
    start = cal["coverage"].get("start")
    end = cal["coverage"].get("end")
    if not start or not end:
        return False
    return start <= day <= end and day.year in (cal.get("years") or ())


def trading_day_status(day, cal=None):
    """三态交易日判断：(True, reason, code) / (False, reason, code) / (None, reason, code)。

    None 表示「无法确认」——日历缺失、损坏、来源未验证、年份未覆盖、日期冲突。
    调用方不得把 None 当成 True 或 False：
      - 不能据此宣称"确认交易中"；
      - 也不能据此断言"确认休市"；
      - 缓存刷新按 market_state() 的 refreshable 走受控 TTL。
    """
    cal = cal if cal is not None else load_calendar()
    d = _as_date(day)
    if d is None:
        return None, "无法识别的日期：%r" % (day,), "invalid_date"

    # 同日既休市又交易：日历自相矛盾，不猜
    if d in cal["holidays"] and d in cal["extra"]:
        return (None, "日历自相矛盾：%s 同时被标为休市与交易日" % d.isoformat(),
                "calendar_conflict")

    # 仅由未验证来源标注的交易日/补班：旧接口保留行为，但不算交易事实
    if d in cal.get("extra_untrusted", ()):
        return (None,
                "该日仅由未验证来源标注为交易日（%s），不能作为交易事实"
                % (cal.get("source") or "来源未知"),
                "extra_ignored_non_exchange")

    if not cal.get("trusted"):
        code = cal.get("code") or "calendar_unavailable"
        reason = cal.get("error") or "交易日历不可用"
        return None, reason, code

    if not _covered(d, cal):
        return (None,
                "交易日历未覆盖 %d 年（years=%s）" % (d.year, cal.get("years")),
                "calendar_uncovered:%d" % d.year)

    if d in cal["extra_trusted"]:
        return True, "交易所特别交易日", "special_trading_day"
    if d in cal["special_closures"]:
        return False, "交易所特别休市", "special_closure"
    if d in cal["closures"]:
        return False, "节假日休市", "holiday"
    if d.weekday() >= 5:
        return False, "周末休市", "weekend"
    return True, "工作日", "weekday"


def is_trading_day(day, cal=None):
    """旧兼容包装：(bool, reason)。保留原有周末推断与调休行为。

    **新代码不要用它判 freshness**：日历不可靠时它仍会按"周一到周五"返回 True，
    那是兼容行为，不是交易所事实。需要三态请用 `trading_day_status()`。
    """
    cal = cal if cal is not None else load_calendar()
    d = _as_date(day)
    if d is None:
        return False, "无法识别的日期"
    if d in cal["holidays"]:
        return False, "节假日休市"
    if d in cal["extra"]:
        return True, "调休补班"
    if d.weekday() >= 5:
        return False, "周末休市"
    return True, "工作日"


def last_trading_day_info(day=None, cal=None, lookback=45):
    """最近交易日（含当天）信息：{"date": date|None, "code", "reason", "days_back"}。

    往回找的过程中一旦遇到「无法确认」的日子就立即停：
    跨年时上一年度没覆盖，不拿更早的日期猜一个结果（D3/C16）。
    """
    cal = cal if cal is not None else load_calendar()
    start = _as_date(day) or now_shanghai().date()
    for i in range(lookback + 1):
        cur = start - timedelta(days=i)
        ok, reason, code = trading_day_status(cur, cal)
        if ok is True:
            return {"date": cur, "code": "ok", "reason": reason, "days_back": i}
        if ok is None:
            return {"date": None, "code": code, "reason": reason, "days_back": i}
    return {"date": None, "code": "lookback_exhausted",
            "reason": "回看 %d 天仍未找到交易日" % lookback, "days_back": lookback}


def last_trading_day(day=None, cal=None, lookback=45):
    """最近交易日（date|None）。None 表示无法确认（未覆盖/日历不可用），不是"没有交易日"。"""
    return last_trading_day_info(day, cal, lookback)["date"]


def session_of(now=None, cal=None):
    """当前时段：pre_open / auction / morning / lunch / afternoon / closed /
    non_trading / unknown。"""
    return market_state(now, cal)["session"]


def market_state(now=None, cal=None):
    """交易状态（三态感知）。返回 dict，不抛异常。

    关键字段：
      status         展示文案：交易中/午间休盘/集合竞价/未开盘/已收盘/
                     周末休市/节假日休市/交易所特别休市/交易状态未知
      trading_day    True / False / None
      in_session     是否确认处于集合竞价或连续竞价（None 时恒 False）
      refreshable    是否允许按 TTL 正常刷新缓存。None（无法确认）时为 True：
                     "无法确认休市"按可能开市处理，刷新频率仍受 TTL/single-flight
                     约束，既不会每请求打上游，也不会无限期暂停刷新。
    """
    cal = cal if cal is not None else load_calendar()
    n = _as_shanghai(now)
    day_status, reason, code = trading_day_status(n.date(), cal)
    out = {
        "status": "交易状态未知",
        "session": "unknown",
        "trading_day": day_status,
        "in_session": False,
        "refreshable": True,
        "calendar_status": cal.get("status"),
        "calendar_code": code or cal.get("code") or "",
        "calendar_detail": cal.get("detail") or "",
        "calendar_trusted": bool(cal.get("trusted")),
        "timezone": SHANGHAI_TZ,
        "now": n.isoformat(),
    }
    if day_status is None:
        out["status"] = "交易状态未知"
        out["session"] = "unknown"
        out["refreshable"] = True
        return out
    if day_status is False:
        out["status"] = reason or "休市"
        out["session"] = "non_trading"
        out["refreshable"] = False
        return out

    minutes = n.hour * 60 + n.minute
    if minutes < _M_0915:
        out.update(status="未开盘", session="pre_open", refreshable=False)
    elif minutes < _M_0930:
        out.update(status="集合竞价", session="auction", refreshable=True, in_session=True)
    elif minutes < _M_1130:
        out.update(status="交易中", session="morning", refreshable=True, in_session=True)
    elif minutes < _M_1300:
        out.update(status="午间休盘", session="lunch", refreshable=False)
    elif minutes < _M_1500:
        out.update(status="交易中", session="afternoon", refreshable=True, in_session=True)
    else:
        out.update(status="已收盘", session="closed", refreshable=False)
    return out


def calendar_state(now=None, cal=None):
    """日历的可观测状态（给 /api/health、诊断脚本用，不含业务数据）。"""
    cal = cal if cal is not None else load_calendar()
    n = _as_shanghai(now)
    day_status, _reason, code = trading_day_status(n.date(), cal)
    return {
        "status": cal.get("status"),
        "code": cal.get("code") or "",
        "detail": cal.get("detail") or "",
        "configured": bool(cal.get("configured")),
        "trusted": bool(cal.get("trusted")),
        "schema": cal.get("schema"),
        "exchange": cal.get("exchange") or "",
        "exchange_source": cal.get("exchange_source") or "none",
        "timezone": cal.get("timezone") or SHANGHAI_TZ,
        "years": list(cal.get("years") or []),
        "coverage": {
            "start": _iso(cal.get("coverage", {}).get("start")),
            "end": _iso(cal.get("coverage", {}).get("end")),
        },
        "holidays": len(cal.get("holidays") or ()),
        "special_closures": len(cal.get("special_closures") or ()),
        "special_trading_days": len(cal.get("special_trading_days") or ()),
        "extra_trading_days": len(cal.get("extra") or ()),
        "source": cal.get("source") or "",
        "source_url": cal.get("source_url") or "",
        "published_at": cal.get("published_at") or "",
        "error": cal.get("error"),
        "warnings": list(cal.get("warnings") or []),
        "today": n.date().isoformat(),
        "today_status": day_status,
        "today_code": code,
        "coverage_current_year": n.date().year in (cal.get("years") or ()),
        "path": os.path.basename(cal.get("path") or ""),
    }
