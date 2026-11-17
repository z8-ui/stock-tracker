"""缓存键 → 参数映射（S3-7A P0-A）。

参数是**缓存身份**的一部分，不是数据描述：`stockflow_hist_600519_d5` 与
`..._d20` 各有独立的内存/SWR/single-flight/文件条目，永不互相填充。

本模块只做两件事（纯函数，不依赖 data_service，SWR 线程只拿 key 也能解析）：

* 构造 scoped key；
* 从 key 反解 params（写入 v2 信封、读取时校验）。

S3-7A 只对 `stockflow_hist` 做键级隔离；其它 family 保持原键，params 用于
信封绑定。全 key 注册表/版本化键留 S3-7B —— 不得把 7A 说成“全量键隔离完成”。
"""

from __future__ import annotations

import re

STOCKFLOW_PREFIX = "stockflow_hist_"
_MIN_DAYS = 1
_MAX_DAYS = 250

_SCOPED = re.compile(r"^stockflow_hist_(?P<code>[A-Za-z0-9]+)_d(?P<days>\d{1,3})$")
_LEGACY = re.compile(r"^stockflow_hist_(?P<code>[A-Za-z0-9]+)$")

_SIMPLE_FAMILIES = (
    ("quote_", "code"),
    ("fin_", "code"),
    ("industry_pe_", "code"),
)


def _norm_days(days) -> int:
    try:
        value = int(days)
    except (TypeError, ValueError):
        raise ValueError("days_invalid:%r" % (days,))
    if isinstance(days, bool) or not (_MIN_DAYS <= value <= _MAX_DAYS):
        raise ValueError("days_out_of_range:%r" % (days,))
    return value


def stockflow_hist_key(code, days) -> str:
    """`stockflow_hist_{code}_d{days}` —— 5 天与 20 天不再共用一个键。"""
    code = str(code or "").strip()
    if not code:
        raise ValueError("code_empty")
    return "%s%s_d%d" % (STOCKFLOW_PREFIX, code, _norm_days(days))


def is_legacy_unscoped_stockflow(key) -> bool:
    """旧键 `stockflow_hist_{code}`：保留在文件里，但不参与 5/20 请求。"""
    return isinstance(key, str) and bool(_LEGACY.match(key)) and not _SCOPED.match(key)


def family_of(key) -> str:
    if not isinstance(key, str):
        return ""
    if key == "market_flow":
        return "market_flow"
    if key in ("sector_flow", "sector_valuation"):
        return key
    if _SCOPED.match(key):
        return "stockflow_hist_scoped"
    if _LEGACY.match(key):
        return "stockflow_hist_legacy"
    for prefix, _ in _SIMPLE_FAMILIES:
        if key.startswith(prefix) and len(key) > len(prefix):
            return prefix.rstrip("_")
    return ""


def split_stockflow_key(key):
    """解析资金流键 → (code, days|None, legacy: bool)；不是资金流键返回 None。"""
    if not isinstance(key, str):
        return None
    match = _SCOPED.match(key)
    if match:
        return match.group("code"), int(match.group("days")), False
    match = _LEGACY.match(key)
    if match:
        return match.group("code"), None, True
    return None


def params_for_key(key):
    """从缓存键解析参数。

    返回 dict；`None` 表示**参数未知**（旧未 scoped 资金流键），
    调用方不得据此推断 5/20 口径，也不得写入 v2 信封。
    """
    if not isinstance(key, str):
        return None
    if key == "market_flow":
        return {}
    if key == "sector_flow":
        return {"mode": "flow"}
    if key == "sector_valuation":
        return {"mode": "valuation"}
    parsed = split_stockflow_key(key)
    if parsed is not None:
        code, days, legacy = parsed
        if legacy:
            return None                     # 参数未知：不猜 days
        return {"code": code, "days": days}
    for prefix, field in _SIMPLE_FAMILIES:
        if key.startswith(prefix) and len(key) > len(prefix):
            return {field: key[len(prefix):]}
    return {}


def params_equal(a, b) -> bool:
    """严格字典相等：缺字段、类型不同（bool vs int）都算不匹配。"""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    return a == b and {k: type(v) for k, v in a.items()} == {k: type(v) for k, v in b.items()}
