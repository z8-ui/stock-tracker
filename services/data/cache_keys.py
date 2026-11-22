"""缓存键注册表与身份版本（S3-7B S1）。

S3-7A 只对 `stockflow_hist` 做键级参数隔离；本模块把它扩展为**统一注册表**：

* 每个实际使用的缓存 family 登记为一个 `KeySpec`；
* `build()` 统一构造，`parse()` 统一反解，`spec()` 查定义，`all_specs()` 枚举；
* 所有键身份 `version=1`（与 S3-7A 的键格式逐字节一致）。

边界（S3-7B 设计补充 r1 §5）：

* `KeySpec.version` 是**缓存键身份规则版本**，不是信封版本，也不是写入 rev；
* 当前 schema=2 信封**不写** `key_version`，读取时隐含 1；
* 只有键规则真正升级到 ≥2 时，才在对应切片启用 `meta.schema=3` 并落盘版本；
* 本模块是纯函数，不依赖 data_service（SWR 线程只拿 key 也能解析）。

旧未 scoped 键 `stockflow_hist_{code}` 参数未知：登记为 legacy，不可构造、
不参与 5/20 请求，`params_for_key()` 继续返回 `None`（不猜口径）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

STOCKFLOW_PREFIX = "stockflow_hist_"
_MIN_DAYS = 1
_MAX_DAYS = 250

# 所有键的身份规则版本。S1 不做身份迁移，全部为 1。
KEY_VERSION = 1

# 只接受 ASCII 数字；d0 / d005 / d251 / d999 / Unicode 数字都不匹配。
# 先由正则排除前导零与超长，再由 parse() 用 build() 反证一次：
# 「能被解析」必须等价于「能被 build() 规范构造」。
_SCOPED = re.compile(r"^stockflow_hist_(?P<code>[A-Za-z0-9]+)_d(?P<days>[1-9][0-9]{0,2})$")
_LEGACY = re.compile(r"^stockflow_hist_(?P<code>[A-Za-z0-9]+)$")
_CODE = re.compile(r"^[A-Za-z0-9]+$")


@dataclass(frozen=True)
class KeySpec:
    """一个缓存 family 的身份定义（不可变，模块级单例）。"""

    name: str
    family: str
    kind: str                 # exact | prefixed | scoped | legacy
    template: str
    params: tuple = ()        # build() 必须提供的参数名
    version: int = KEY_VERSION
    buildable: bool = True
    parsed_params: tuple = () # parse() 返回的固定参数（如 mode=flow）

    def describe(self) -> dict:
        return {
            "name": self.name,
            "family": self.family,
            "kind": self.kind,
            "template": self.template,
            "params": list(self.params),
            "version": self.version,
            "buildable": self.buildable,
        }


@dataclass(frozen=True)
class ParsedKey:
    """`parse()` 的结果：键、定义与参数。legacy 的 params 为 None。"""

    key: str
    spec: KeySpec
    params: dict | None

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def version(self) -> int:
        return self.spec.version


_SPECS = (
    KeySpec("market_flow", "market_flow", "exact", "market_flow"),
    KeySpec("sector_flow", "sector_flow", "exact", "sector_flow",
            parsed_params=("mode", "flow")),
    KeySpec("sector_valuation", "sector_valuation", "exact", "sector_valuation",
            parsed_params=("mode", "valuation")),
    KeySpec("stockflow_hist", "stockflow_hist", "scoped",
            "stockflow_hist_{code}_d{days}", params=("code", "days")),
    KeySpec("quote", "quote", "prefixed", "quote_{code}", params=("code",)),
    KeySpec("fin", "fin", "prefixed", "fin_{code}", params=("code",)),
    KeySpec("industry_pe", "industry_pe", "prefixed", "industry_pe_{code}",
            params=("code",)),
    KeySpec("stockflow_hist_legacy", "stockflow_hist_legacy", "legacy",
            "stockflow_hist_{code}", buildable=False),
)

_REGISTRY = {spec.name: spec for spec in _SPECS}
_PREFIXES = tuple((spec.template.split("{", 1)[0], spec)
                  for spec in _SPECS if spec.kind == "prefixed")
# 长前缀优先，避免未来 family 名前缀互相包含时误判
_PREFIXES = tuple(sorted(_PREFIXES, key=lambda item: len(item[0]), reverse=True))


def all_specs() -> tuple:
    """按登记顺序返回全部 KeySpec（含不可构造的 legacy）。"""
    return _SPECS


def spec(ref):
    """按 family 名或具体 key 查定义；查不到返回 None。"""
    if ref in _REGISTRY:
        return _REGISTRY[ref]
    parsed = parse(ref)
    return parsed.spec if parsed else None


def _norm_days(days) -> int:
    """严格整数：拒绝 bool、float、带符号/小数/空白字符串、Unicode 数字。

    字符串先在**进 int() 之前**卡长度：4400 位数字会让 int() 抛
    `Exceeds the limit (4300 digits)`，虽然也是 ValueError，但那是解释器
    上限而不是本函数的契约；`days` 最大 250，4 位以上一定越界。
    """
    if isinstance(days, bool):
        raise ValueError("days_invalid:%r" % (days,))
    if isinstance(days, int):
        value = days
    elif isinstance(days, str):
        if not days.isascii() or not days.isdigit() or len(days) > 4:
            raise ValueError("days_invalid:%r" % (days,))
        value = int(days)
    else:
        raise ValueError("days_invalid:%r" % (days,))
    if not (_MIN_DAYS <= value <= _MAX_DAYS):
        raise ValueError("days_out_of_range:%r" % (days,))
    return value


def _norm_code(code) -> str:
    value = str(code or "").strip()
    if not value:
        raise ValueError("code_empty")
    if not _CODE.match(value):
        raise ValueError("code_invalid:%r" % (code,))
    return value


def _check_params(spec_: KeySpec, params: dict) -> dict:
    given = set(params)
    required = set(spec_.params)
    if given != required:
        raise ValueError("params_mismatch:%s:expected=%s:got=%s"
                         % (spec_.name, sorted(required), sorted(given)))
    out = {}
    if "code" in required:
        out["code"] = _norm_code(params["code"])
    if "days" in required:
        out["days"] = _norm_days(params["days"])
    return out


def build(name: str, **params) -> str:
    """构造缓存键。参数必须与 KeySpec 完全一致（多传/少传都报错）。"""
    spec_ = _REGISTRY.get(name)
    if spec_ is None:
        raise ValueError("spec_unknown:%s" % (name,))
    if not spec_.buildable:
        raise ValueError("spec_not_buildable:%s" % (name,))
    if spec_.kind == "exact":
        if params:
            raise ValueError("params_mismatch:%s:expected=[]:got=%s"
                             % (name, sorted(params)))
        return spec_.template
    values = _check_params(spec_, params)
    if spec_.kind == "scoped":
        return spec_.template.format(code=values["code"], days=values["days"])
    return spec_.template.format(code=values["code"])


def parse(key):
    """反解缓存键 → ParsedKey；未知/非规范键返回 None。

    scoped 键必须**同时**满足三件事，缺一即视为未知（不猜参数身份）：

    1. ASCII 正则匹配（`d005` / `d0` / Unicode 数字 / 非法代码字符都不匹配）；
    2. days 在 1–250（`d251`、`d999` 虽匹配正则但越界）；
    3. 用同一个 `build()` 反证：`build(**params) == key`。
       前导零、额外分隔符等任何 build() 不会产出的形态都会在这里被拒绝。

    旧未 scoped 键 `stockflow_hist_{code}` 仍然是 legacy（params=None）。
    """
    if not isinstance(key, str) or not key:
        return None
    spec_ = _REGISTRY.get(key)
    if spec_ is not None and spec_.kind == "exact":
        params = dict(zip(spec_.parsed_params[::2], spec_.parsed_params[1::2]))
        return ParsedKey(key, spec_, params)
    match = _SCOPED.match(key)
    if match:
        code = match.group("code")
        days = int(match.group("days"))
        if not (_MIN_DAYS <= days <= _MAX_DAYS):
            return None
        # 唯一的规范构造器说了算：parse 不能接受 build 构造不出来的键。
        if build("stockflow_hist", code=code, days=days) != key:
            return None
        return ParsedKey(key, _REGISTRY["stockflow_hist"],
                         {"code": code, "days": days})
    match = _LEGACY.match(key)
    if match:
        # 旧键参数未知：不猜 5/20
        return ParsedKey(key, _REGISTRY["stockflow_hist_legacy"], None)
    for prefix, spec_ in _PREFIXES:
        if key.startswith(prefix) and len(key) > len(prefix):
            return ParsedKey(key, spec_, {"code": key[len(prefix):]})
    return None


def stockflow_hist_key(code, days) -> str:
    """兼容入口：`stockflow_hist_{code}_d{days}`。"""
    return build("stockflow_hist", code=code, days=days)


def is_legacy_unscoped_stockflow(key) -> bool:
    """旧键 `stockflow_hist_{code}`：保留在文件里，但不参与 5/20 请求。"""
    return isinstance(key, str) and bool(_LEGACY.match(key)) and not _SCOPED.match(key)


def family_of(key) -> str:
    parsed = parse(key)
    if parsed is None:
        return ""
    if parsed.spec.kind == "scoped":
        return "stockflow_hist_scoped"
    if parsed.spec.kind == "legacy":
        return "stockflow_hist_legacy"
    return parsed.spec.family


def split_stockflow_key(key):
    """解析资金流键 → (code, days|None, legacy: bool)；不是资金流键返回 None。

    与 `parse()` 共用同一套规则：`d005` / `d251` / `d999` / Unicode 数字
    既不能当作 scoped 键，也不能被拆出参数。
    """
    if not isinstance(key, str):
        return None
    parsed = parse(key)
    if parsed is None:
        return None
    if parsed.spec.kind == "scoped":
        params = parsed.params or {}
        return params["code"], params["days"], False
    if parsed.spec.kind == "legacy":
        return key[len(STOCKFLOW_PREFIX):], None, True
    return None


def params_for_key(key):
    """从缓存键解析参数。

    返回 dict；`None` 表示**参数未知**（旧未 scoped 资金流键，或形如
    `stockflow_hist_...` 但不符合规范构造的损坏键），调用方不得据此推断
    5/20 口径，也不得写入 v2 信封。非资金流的未知键仍返回 `{}`（与旧行为一致）。
    """
    if not isinstance(key, str):
        return None
    parsed = parse(key)
    if parsed is None:
        # 损坏的 stockflow 键：不能退化成 {} 被当成"无参数/合法身份"。
        return None if key.startswith(STOCKFLOW_PREFIX) else {}
    return None if parsed.params is None else dict(parsed.params)


def key_version(key):
    """键身份规则版本；未知键返回 None。"""
    parsed = parse(key)
    return parsed.version if parsed else None


def params_equal(a, b) -> bool:
    """严格字典相等：缺字段、类型不同（bool vs int）都算不匹配。"""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    return a == b and {k: type(v) for k, v in a.items()} == {k: type(v) for k, v in b.items()}
