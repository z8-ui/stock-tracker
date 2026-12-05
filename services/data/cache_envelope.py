"""缓存信封 v2 的编解码与可信性校验（S3-7A / P0-C / P1-A / P1-B / P1-C / P1-D）。

本模块是**纯函数层**：不读文件、不持锁、不依赖 data_service，方便离线单测。
职责边界：

* JSON Schema（`schema/cache_envelope_v2.schema.json`）描述静态结构；
* `validate_structure()` 是它的可执行镜像（本项目不引入 jsonschema 运行时依赖）；
* `read_entry()` 做跨字段 semantic 校验：key/params 绑定、data_hash、bind_hash、
  Mock 行扫描、时间/来源一致性。**Schema 通过不等于数据可信**。

硬契约（GPT S3-7A r1 复审裁定）：

1. `data_hash` / `bind_hash` 不匹配 → 拒绝该条业务值，不做降级返回；
   key / params 不匹配 → cache miss，绝不返回错误版本；
   未知信封版本 → 保留原件、不返回、不覆盖。
2. 只有“时间/来源等纯元数据字段不一致，但业务哈希与绑定通过”时，才允许
   降级为 unknown/stale（`meta_mismatch`，data 可用、trusted=False）。
3. 新写入的 v2 不得是 `__data=null`、不得缺有效 `fetched_at`。
4. hash 覆盖**持久化的原始业务值**，不能剔除业务字典里的 `_asof` 等真实字段
   （旧版 `_fingerprint()` 的兼容性要求）；运行时注入字段本来就不会进缓存本体。
"""

from __future__ import annotations

import hashlib
import json
import re

from .cache_keys import params_equal, params_for_key as _params_for_key

# ---------------------------------------------------------------- 常量

V2 = 2
META_SCHEMA = 2
LEGACY_META_SCHEMA = 1
META_NAMESPACE = "__data_meta__"

STATUS_SUCCESS = "success"
STATUS_PARTIAL = "partial"
STATUS_LEGACY = "legacy"
STATUS_UNKNOWN = "unknown"
STATUSES = (STATUS_SUCCESS, STATUS_PARTIAL, STATUS_LEGACY, STATUS_UNKNOWN)

ASOF_PROVIDER = "provider"
ASOF_DERIVED = "derived"
ASOF_UNKNOWN = "unknown"
ASOF_SOURCES = (ASOF_PROVIDER, ASOF_DERIVED, ASOF_UNKNOWN)

COMPLETE = "complete"
PARTIAL = "partial"
UNKNOWN = "unknown"
COMPLETENESS_VALUES = (COMPLETE, PARTIAL, UNKNOWN)

# 只用于诊断/测试：运行时注入字段不应出现在持久化的 __data 里。
# 注意：**不得**用这个集合去剥离业务数据后再算 hash —— 业务字典里合法的
# `_asof` 字段必须原样参与 hash，否则与旧版 `_fingerprint()` 不一致。
RUNTIME_FIELDS = frozenset({
    "_asof", "_asof_known", "_age_sec", "_stale", "_stale_reason",
    "_market_status", "_source", "_served_from", "_degraded",
})

# 读取结果枚举（设计 §7.3 + r1 复审新增）
READ_OK_V2 = "ok_v2"                      # 全字段通过，可信
READ_OK_V1 = "ok_v1"                      # 旧 v1 信封（无 v2 meta），可用但不可信
READ_OK_RAW = "ok_raw"                    # 裸业务值，无时间戳
READ_META_MISMATCH = "meta_mismatch"      # 元数据自洽性失败，可降级但不得 complete/fresh
READ_PARAMS_MISMATCH = "params_mismatch"  # key/params 不匹配 → miss
READ_INTEGRITY_REJECTED = "integrity_rejected"  # data_hash/bind_hash 不匹配 → 拒绝值
READ_MOCK_REJECTED = "mock_rejected"      # 元数据或行级 Mock → 拒绝值
READ_UNSUPPORTED_VERSION = "unsupported_version"
READ_CORRUPT_SHAPE = "corrupt_shape"
READ_DATA_ABSENT = "data_absent"          # 信封存在但 __data 为 null

USABLE_STATUSES = (READ_OK_V2, READ_OK_V1, READ_OK_RAW, READ_META_MISMATCH)
REJECTING_STATUSES = (
    READ_PARAMS_MISMATCH, READ_INTEGRITY_REJECTED, READ_MOCK_REJECTED,
    READ_UNSUPPORTED_VERSION, READ_CORRUPT_SHAPE, READ_DATA_ABSENT,
)

_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


class EnvelopeError(ValueError):
    """信封构造/校验失败。所有写入路径必须 fail closed。"""


class HashError(EnvelopeError):
    """业务值无法规范化（不可序列化 / NaN / Infinity）。"""


# ---------------------------------------------------------------- hash

def canonical_json(value) -> str:
    """规范 JSON：排序键、紧凑分隔、UTF-8 友好、禁止 NaN/Infinity。"""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def data_hash(value) -> str:
    """业务值内容 hash：`sha256:<64hex>`。

    输入必须是**持久化的原始业务值**（未注入 `_asof/_stale/...`）。
    对合法 JSON 值，本函数与 S3-6 的 `_fingerprint()` 输出逐字节一致：
    两者都是 sort_keys + 紧凑分隔 + ensure_ascii=False 的 sha256；
    旧函数多一个 `default=str`、且允许 NaN，那正是本函数要 fail closed 的部分。
    """
    try:
        blob = canonical_json(value)
    except (TypeError, ValueError) as exc:
        raise HashError(f"data_not_canonical: {type(exc).__name__}: {exc}") from exc
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def bind_hash(cache_key, params, data_sha, fetched_at, source, schema=META_SCHEMA) -> str:
    """把 key/params/data_hash/fetched_at/source 绑在一起，防止 meta 整块被换绑。"""
    payload = {
        "schema": schema,
        "cache_key": cache_key,
        "params": params if isinstance(params, dict) else {},
        "data_hash": data_sha,
        "fetched_at": _num_or_none(fetched_at),
        "source": source or "",
    }
    return "sha256:" + hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 基础判定

def _is_num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _num_or_none(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _same_ts(a, b) -> bool:
    fa, fb = _num_or_none(a), _num_or_none(b)
    if fa is None or fb is None:
        return False
    return abs(fa - fb) <= 1e-6


def normalize_asof(value) -> str:
    text = str(value or "").strip()
    return text or ASOF_UNKNOWN


def normalize_asof_source(value) -> str:
    text = str(value or "").strip().lower()
    if text in ASOF_SOURCES:
        return text
    # S3-3B/schema=1 里用的是 "upstream"；v2 统一为 provider
    if text in ("upstream", "source", "api"):
        return ASOF_PROVIDER
    return ASOF_UNKNOWN


def is_v2(raw) -> bool:
    return classify(raw) == "v2"


def classify(raw) -> str:
    """信封识别。返回：raw / v1 / v2 / unsupported_version / corrupt_shape。

    r1 复审修正的两个漏洞（原设计会误判为 raw）：

    * `{"__data": [1], "v": 3}`            → unsupported_version（不能当业务 dict）
    * `{"__data": [1], "v": 2, "meta": None}` → corrupt_shape（版本已知但结构损坏）

    只有**不含** `__data` 的普通业务 dict（即使有 `data` 或 `v` 字段）才是 raw。
    """
    if not isinstance(raw, dict):
        return "raw"
    if "__data" not in raw:
        # 普通业务字典：`data` / `v` 是业务字段，不触发信封识别。
        return "raw"
    if "v" not in raw:
        return "v1"
    v = raw.get("v")
    if not _is_int(v):
        # True/False、"2"、2.0 都不算合法版本号：形似信封但结构损坏。
        return "corrupt_shape"
    if v != V2:
        return "unsupported_version"
    meta = raw.get("meta")
    if not isinstance(meta, dict):
        return "corrupt_shape"
    if meta.get("schema") != META_SCHEMA:
        return "corrupt_shape"
    return "v2"


def may_overwrite(raw) -> tuple[bool, str]:
    """写路径守卫：未知版本/损坏信封必须原样保留，不允许被新值覆盖。"""
    kind = classify(raw)
    if kind in ("raw", "v1", "v2"):
        return True, ""
    return False, kind


# ---------------------------------------------------------------- 结构校验（JSON Schema 镜像）

_TOP_KEYS = frozenset({
    "v", "__data", "fetched_at", "asof", "asof_source",
    "source", "status", "params", "meta",
})
_META_REQUIRED = (
    "schema", "cache_key", "data_hash", "bind_hash", "fetched_at",
    "asof", "asof_source", "source", "rows", "total", "completeness",
    "missing", "missing_pages", "notes", "duplicates", "is_mock",
)
_META_OPTIONAL = ("unit", "source_ref")
_PARAM_KEYS = frozenset({"code", "days", "mode"})


def validate_structure(raw) -> list[str]:
    """静态结构与类型校验，返回问题列表（空列表 = 结构合法）。

    与 `schema/cache_envelope_v2.schema.json` 一一对应；
    `tests/test_cache_envelope.py` 用 schema 里的 required 列表反向验证两边一致。
    """
    issues: list[str] = []
    if not isinstance(raw, dict):
        return ["not_object"]

    extra = set(raw) - _TOP_KEYS
    if extra:
        issues.append("unknown_top_keys:" + ",".join(sorted(extra)))
    for key in _TOP_KEYS:
        if key not in raw:
            issues.append("missing:" + key)
    if issues:
        return issues

    if not _is_int(raw["v"]) or raw["v"] != V2:
        issues.append("v_not_2")
    if raw["__data"] is None:
        issues.append("data_null")
    ts_raw = raw["fetched_at"]
    if ts_raw is not None and not _is_num(ts_raw):
        issues.append("fetched_at_not_number")
    if _is_num(ts_raw) and float(ts_raw) < 0:
        issues.append("fetched_at_negative")
    if not isinstance(raw["asof"], str) or not raw["asof"]:
        issues.append("asof_empty")
    if raw["asof_source"] not in ASOF_SOURCES:
        issues.append("asof_source_invalid")
    if not isinstance(raw["source"], str):
        issues.append("source_not_string")
    if raw["status"] not in STATUSES:
        issues.append("status_invalid")
    issues.extend(_validate_params(raw["params"]))

    meta = raw["meta"]
    if not isinstance(meta, dict):
        return issues + ["meta_not_object"]
    extra_meta = set(meta) - set(_META_REQUIRED) - set(_META_OPTIONAL)
    if extra_meta:
        issues.append("unknown_meta_keys:" + ",".join(sorted(extra_meta)))
    for key in _META_REQUIRED:
        if key not in meta:
            issues.append("meta_missing:" + key)
    if not isinstance(meta.get("schema"), int) or isinstance(meta.get("schema"), bool):
        issues.append("meta_schema_not_int")
    elif meta["schema"] != META_SCHEMA:
        issues.append("meta_schema_not_2")
    for key in ("data_hash", "bind_hash"):
        value = meta.get(key)
        if not isinstance(value, str) or not _HASH_RE.match(value):
            issues.append(key + "_invalid")
    if not isinstance(meta.get("cache_key"), str) or not meta.get("cache_key"):
        issues.append("meta_cache_key_invalid")
    if not (_is_num(meta.get("fetched_at")) or meta.get("fetched_at") is None):
        issues.append("meta_fetched_at_not_number")
    if not isinstance(meta.get("asof"), str) or not meta.get("asof"):
        issues.append("meta_asof_empty")
    if meta.get("asof_source") not in ASOF_SOURCES:
        issues.append("meta_asof_source_invalid")
    if not isinstance(meta.get("source"), str):
        issues.append("meta_source_not_string")
    for key in ("rows", "total"):
        value = meta.get(key)
        if value is not None and (not _is_int(value) or value < 0):
            issues.append("meta_%s_invalid" % key)
    if meta.get("completeness") not in COMPLETENESS_VALUES:
        issues.append("meta_completeness_invalid")
    for key in ("missing", "missing_pages", "notes"):
        value = meta.get(key)
        if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
            issues.append("meta_%s_invalid" % key)
    duplicates = meta.get("duplicates")
    if not _is_int(duplicates) or duplicates < 0:
        issues.append("meta_duplicates_invalid")
    if not isinstance(meta.get("is_mock"), bool):
        issues.append("meta_is_mock_not_bool")
    for key in _META_OPTIONAL:
        if key in meta and not isinstance(meta[key], str):
            issues.append("meta_%s_not_string" % key)
    return issues


def _validate_params(params) -> list[str]:
    if not isinstance(params, dict):
        return ["params_not_object"]
    issues = []
    extra = set(params) - _PARAM_KEYS
    if extra:
        issues.append("params_unknown_keys:" + ",".join(sorted(extra)))
    if "code" in params and not isinstance(params["code"], str):
        issues.append("params_code_not_string")
    if "days" in params:
        days = params["days"]
        if not _is_int(days) or days < 1 or days > 250:
            issues.append("params_days_invalid")
    if "mode" in params and params["mode"] not in ("flow", "valuation", "market"):
        issues.append("params_mode_invalid")
    return issues


def value_declares_mock(value, _depth=0) -> bool:
    """行级 Mock 扫描（有界递归）。

    只有严格 `is True` 才算 Mock：`"true"`、`1`、缺失都不算，避免误伤业务字段。
    `meta.is_mock=false` 永远不能覆盖这里的 True —— 行扫描优先。
    """
    if _depth > 6:
        return False
    if isinstance(value, dict):
        if value.get("is_mock") is True:
            return True
        for item in value.values():
            if isinstance(item, (dict, list)) and value_declares_mock(item, _depth + 1):
                return True
        return False
    if isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)) and value_declares_mock(item, _depth + 1):
                return True
        return False
    return False


# ---------------------------------------------------------------- 写入

def build_entry(cache_key, data, fetched_at, source="", params=None, meta=None,
                asof=None, asof_source=None, status=None):
    """构造 v2 信封。任何不满足硬契约的输入都抛 EnvelopeError（fail closed）。

    `meta` 允许传入 schema=1 形态的旁路元数据（S3-6 `_sector_meta_from` 的输出），
    这里把它提升成 v2 元数据；缺失字段按“未知”处理，绝不默认 complete/success。
    """
    if not isinstance(cache_key, str) or not cache_key:
        raise EnvelopeError("cache_key_invalid")
    if data is None:
        raise EnvelopeError("data_null")
    if not _is_num(fetched_at) or float(fetched_at) <= 0:
        raise EnvelopeError("fetched_at_invalid")
    params = params if isinstance(params, dict) else {}
    param_issues = _validate_params(params)
    if param_issues:
        raise EnvelopeError("params_invalid:" + ",".join(param_issues))
    key_params = _params_for_key(cache_key)
    if key_params is None:
        # 旧未 scoped 资金流键：参数未知，不允许写 v2（更不能猜 5/20）。
        raise EnvelopeError("params_unknown_for_key")
    if not params_equal(params, key_params):
        raise EnvelopeError("params_key_mismatch:%r!=%r" % (params, key_params))

    src = source or (meta or {}).get("source") or ""
    if not isinstance(src, str):
        raise EnvelopeError("source_invalid")

    meta = meta if isinstance(meta, dict) else {}
    mock_meta = meta.get("is_mock") is True
    mock_rows = value_declares_mock(data)
    if mock_meta or mock_rows:
        # 新写 v2 永不允许 Mock：既不落盘，也不冒充成功抓取。
        raise EnvelopeError("mock_data")

    sha = data_hash(data)

    completeness = str(meta.get("completeness") or UNKNOWN)
    if completeness not in COMPLETENESS_VALUES:
        completeness = UNKNOWN
    rows = meta.get("rows")
    if rows is None and isinstance(data, list):
        rows = len(data)
    if rows is not None and (not _is_int(rows) or rows < 0):
        raise EnvelopeError("rows_invalid")
    total = meta.get("total")
    if total is not None and (not _is_int(total) or total < 0):
        raise EnvelopeError("total_invalid")
    if completeness == COMPLETE and total is not None and rows != total:
        completeness = PARTIAL

    if asof is None:
        asof = meta.get("asof")
    asof = normalize_asof(asof)
    if asof_source is None:
        asof_source = meta.get("asof_source")
    asof_source = normalize_asof_source(asof_source)
    if asof == ASOF_UNKNOWN:
        asof_source = ASOF_UNKNOWN

    if status is None:
        status = {COMPLETE: STATUS_SUCCESS, PARTIAL: STATUS_PARTIAL}.get(completeness, STATUS_UNKNOWN)
    if status not in STATUSES:
        raise EnvelopeError("status_invalid")
    # 自洽：success 必须 complete；partial 不能声称 complete。
    if status == STATUS_SUCCESS and completeness != COMPLETE:
        status = STATUS_UNKNOWN
    if status == STATUS_PARTIAL and completeness == COMPLETE:
        status = STATUS_UNKNOWN

    fetched = float(fetched_at)
    meta_v2 = {
        "schema": META_SCHEMA,
        "cache_key": cache_key,
        "data_hash": sha,
        "bind_hash": bind_hash(cache_key, params, sha, fetched, src),
        "fetched_at": fetched,
        "asof": asof,
        "asof_source": asof_source,
        "source": src,
        "rows": rows,
        "total": total,
        "completeness": completeness,
        "missing": [str(x) for x in (meta.get("missing") or [])],
        "missing_pages": [str(x) for x in (meta.get("missing_pages") or [])],
        "notes": [str(x) for x in (meta.get("notes") or [])],
        "duplicates": int(meta.get("duplicates") or 0),
        "is_mock": False,
    }
    for optional in _META_OPTIONAL:
        if isinstance(meta.get(optional), str) and meta.get(optional):
            meta_v2[optional] = meta[optional]

    entry = {
        "v": V2,
        "__data": data,
        "fetched_at": fetched,
        "asof": asof,
        "asof_source": asof_source,
        "source": src,
        "status": status,
        "params": dict(params),
        "meta": meta_v2,
    }
    issues = validate_structure(entry)
    if issues:
        raise EnvelopeError("entry_invalid:" + ",".join(issues))
    # 自校验：刚构造的信封必须能通过语义校验（防止 build/read 两套规则漂移）。
    result = read_entry(entry, cache_key, params)
    if result.status != READ_OK_V2:
        raise EnvelopeError("entry_selfcheck_failed:%s:%s" % (result.status, result.reason))
    return entry


def build_mirror_v1(entry) -> dict:
    """由 v2 信封生成 S3-6 `_meta_trust()` 可读的 schema=1 镜像。"""
    if classify(entry) != "v2":
        raise EnvelopeError("mirror_requires_v2")
    meta = entry["meta"]
    return {
        "schema": LEGACY_META_SCHEMA,
        "cache_key": meta["cache_key"],
        "source": meta["source"],
        "fetch_status": "not_attempted",   # 持久化版本，不代表任何一次请求
        "completeness": meta["completeness"],
        "rows": meta["rows"],
        "total": meta["total"],
        "missing": list(meta["missing"]),
        "missing_pages": list(meta["missing_pages"]),
        "notes": list(meta["notes"]),
        "duplicates": meta["duplicates"],
        "fetched_at": meta["fetched_at"],
        "asof": meta["asof"],
        "asof_source": meta["asof_source"],
        "is_mock": meta["is_mock"],
        "data_hash": meta["data_hash"],
    }


# ---------------------------------------------------------------- 读取

class ReadResult:
    """读取判定结果。调用方必须按 `status` 分支，不能用 truthy/falsey。"""

    __slots__ = (
        "status", "reason", "data", "fetched_at", "asof", "asof_source",
        "source", "params", "meta", "completeness", "rows", "total",
        "missing", "missing_pages", "notes", "duplicates", "is_mock",
        "kind", "params_known",
    )

    def __init__(self, status, reason="", data=None, fetched_at=None, asof=ASOF_UNKNOWN,
                 asof_source=ASOF_UNKNOWN, source="", params=None, meta=None,
                 completeness=UNKNOWN, rows=None, total=None, missing=None,
                 missing_pages=None, notes=None, duplicates=0, is_mock=False,
                 kind="", params_known=False):
        self.status = status
        self.reason = reason
        self.data = data
        self.fetched_at = fetched_at
        self.asof = asof
        self.asof_source = asof_source
        self.source = source
        self.params = params
        self.meta = meta
        self.completeness = completeness
        self.rows = rows
        self.total = total
        self.missing = missing or []
        self.missing_pages = missing_pages or []
        self.notes = notes or []
        self.duplicates = duplicates
        self.is_mock = is_mock
        self.kind = kind
        self.params_known = params_known

    @property
    def usable(self) -> bool:
        return self.status in USABLE_STATUSES and self.data is not None

    @property
    def trusted(self) -> bool:
        return self.status == READ_OK_V2

    @property
    def legacy(self) -> bool:
        return self.kind in ("raw", "v1")

    def as_dict(self) -> dict:
        return {
            "status": self.status, "reason": self.reason, "kind": self.kind,
            "usable": self.usable, "trusted": self.trusted,
            "params_known": self.params_known,
            "fetched_at": self.fetched_at, "asof": self.asof,
            "asof_source": self.asof_source, "source": self.source,
            "completeness": self.completeness, "rows": self.rows,
            "total": self.total, "params": self.params,
        }

    def __repr__(self):
        return "ReadResult(status=%r, reason=%r, usable=%r)" % (
            self.status, self.reason, self.usable)


_EMPTY = dict(data=None, fetched_at=None, completeness=UNKNOWN, rows=None, total=None)


def read_entry(raw, cache_key, params=None) -> ReadResult:
    """读取并校验一条缓存条目。

    判定顺序（任一硬失败即拒绝业务值）：

    1. 信封识别（raw/v1/v2/unknown/corrupt）
    2. 静态结构
    3. key / params 绑定
    4. 行级 + 元数据 Mock
    5. data_hash / bind_hash（不匹配 ⇒ 拒绝值）
    6. 时间/来源跨字段一致性（不匹配 ⇒ 可降级，但绝不 trusted）

    `params=None` 表示调用方不校验参数（仅供诊断/旧 key 使用）。
    """
    kind = classify(raw)
    if kind == "raw":
        return ReadResult(READ_OK_RAW, "legacy_raw", data=raw, kind=kind,
                          params_known=False,
                          rows=(len(raw) if isinstance(raw, (list, dict)) else None))
    if kind == "v1":
        data = raw.get("__data")
        fetched = raw.get("fetched_at")
        if data is None:
            return ReadResult(READ_DATA_ABSENT, "v1_data_null", kind=kind)
        if fetched is not None and not _is_num(fetched):
            return ReadResult(READ_CORRUPT_SHAPE, "v1_fetched_at_invalid", kind=kind)
        return ReadResult(
            READ_OK_V1, "legacy_v1", data=data, fetched_at=fetched, kind=kind,
            params_known=False, completeness=UNKNOWN,
            rows=(len(data) if isinstance(data, (list, dict)) else None))
    if kind == "unsupported_version":
        return ReadResult(READ_UNSUPPORTED_VERSION,
                          "v=%r" % (raw.get("v"),), kind=kind)
    if kind == "corrupt_shape":
        return ReadResult(READ_CORRUPT_SHAPE, "envelope_shape_invalid", kind=kind)

    issues = validate_structure(raw)
    if issues:
        return ReadResult(READ_CORRUPT_SHAPE, ",".join(issues), kind=kind)

    meta = raw["meta"]
    env_params = raw["params"]
    if params is not None:
        from .cache_keys import params_equal
        if not params_equal(env_params, params):
            return ReadResult(
                READ_PARAMS_MISMATCH, "params_mismatch:stored=%r request=%r" % (
                    env_params, params),
                kind=kind, params=env_params, meta=meta)

    if meta["cache_key"] != cache_key:
        return ReadResult(READ_PARAMS_MISMATCH,
                          "cache_key_mismatch:%r" % (meta["cache_key"],),
                          kind=kind, params=env_params, meta=meta)

    data = raw["__data"]

    if meta["is_mock"] is True:
        return ReadResult(READ_MOCK_REJECTED, "meta_is_mock", kind=kind,
                          params=env_params, meta=meta, is_mock=True)
    if value_declares_mock(data):
        return ReadResult(READ_MOCK_REJECTED, "rows_declare_mock", kind=kind,
                          params=env_params, meta=meta, is_mock=True)

    try:
        sha = data_hash(data)
    except HashError as exc:
        return ReadResult(READ_INTEGRITY_REJECTED, "data_not_canonical:%s" % exc,
                          kind=kind, params=env_params, meta=meta)
    if sha != meta["data_hash"]:
        return ReadResult(READ_INTEGRITY_REJECTED, "data_hash_mismatch",
                          kind=kind, params=env_params, meta=meta)
    expected_bind = bind_hash(cache_key, env_params, sha, raw["fetched_at"], raw["source"])
    if expected_bind != meta["bind_hash"]:
        return ReadResult(READ_INTEGRITY_REJECTED, "bind_hash_mismatch",
                          kind=kind, params=env_params, meta=meta)

    # ---- 到这里业务值与绑定都已确认；下面只看元数据自洽性 ----
    cross: list[str] = []
    if raw["source"] != meta["source"]:
        cross.append("source")
    if raw["asof"] != meta["asof"]:
        cross.append("asof")
    if raw["asof_source"] != meta["asof_source"]:
        cross.append("asof_source")
    if not _same_ts(raw["fetched_at"], meta["fetched_at"]):
        cross.append("fetched_at")
    if raw["fetched_at"] is None:
        cross.append("fetched_at_missing")
    if meta["completeness"] == COMPLETE and meta["total"] is not None \
            and meta["rows"] != meta["total"]:
        cross.append("rows_total")
    if raw["status"] == STATUS_SUCCESS and meta["completeness"] != COMPLETE:
        cross.append("status_completeness")
    if raw["status"] == STATUS_PARTIAL and meta["completeness"] == COMPLETE:
        cross.append("status_completeness")
    # 行数只对 list 有“长度=行数”的确定语义；dict 的 rows 由 meta 明示
    # （例如资金流的交易天数），不能拿顶层键数冒充。
    if isinstance(data, list) and meta["rows"] is not None \
            and meta["rows"] != len(data):
        cross.append("rows_mismatch")

    base = dict(
        data=data, fetched_at=raw["fetched_at"], asof=raw["asof"],
        asof_source=raw["asof_source"], source=raw["source"], params=env_params,
        meta=meta, completeness=meta["completeness"], rows=meta["rows"],
        total=meta["total"], missing=list(meta["missing"]),
        missing_pages=list(meta["missing_pages"]), notes=list(meta["notes"]),
        duplicates=meta["duplicates"], is_mock=meta["is_mock"], kind=kind,
        params_known=True,
    )
    if cross:
        return ReadResult(READ_META_MISMATCH, ",".join(cross), **base)  # type: ignore[arg-type]
    return ReadResult(READ_OK_V2, "ok", **base)  # type: ignore[arg-type]


def legacy_payload(raw):
    """与 S3-6 `_cache_payload()` 等价：返回 (数据, 抓取时间)。"""
    kind = classify(raw)
    if kind in ("v1", "v2", "unsupported_version", "corrupt_shape") and isinstance(raw, dict):
        return raw.get("__data"), raw.get("fetched_at")
    return raw, None
