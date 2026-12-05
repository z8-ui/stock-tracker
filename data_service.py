"""
数据层 - 直接请求免费公开 API + 模拟兜底
数据来源：腾讯行情（稳定）+ 东方财富（辅助）+ 模拟数据（兜底）
"""

import requests
import hashlib
import json
import math
import os
import shutil
import tempfile
import time
import threading
import contextlib
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

from policy_notes import get_policy_notes
from config import STALE_AFTER_SEC, VALUATION_SAFETY_MARGIN
from market_calendar import load_calendar, is_trading_day, market_state, calendar_state

# V2.1 S1：数据源访问开始走 Provider 体系（目前只搬了腾讯行情）
from services.data import registry as _providers
from services.data.providers.eastmoney_industry_pe import F9_SCALE
# S3-7A：缓存信封 v2 + 参数化缓存键（纯函数层，不反向依赖 data_service）
from services.data import cache_envelope as _envelope
from services.data import cache_keys as _cache_keys

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://data.eastmoney.com/"
}

# ==============================================================
#  文件持久化缓存（重启不丢数据，休盘时段显示定格快照）
# ==============================================================

_CACHE_FILE = os.path.join(os.path.dirname(__file__), "_data_cache.json")
_CACHE_LOCK_TIMEOUT = 2.0          # 秒；多进程文件锁等待上限（超时不写，可观测）

# S3-7A P1-C/P1-D：损坏文件只读保护（跨请求生效，只能人工/显式操作解除）
_CACHE_READ_ONLY = {"reason": "", "detail": "", "at": None, "backup": "", "path": ""}

try:                                # Linux/WSL：真正的进程间文件锁
    import fcntl as _fcntl
except ImportError:                 # Windows 原生：不声称 flock 可用，按单进程设计
    _fcntl = None


class CacheCorrupt(Exception):
    """缓存文件无法解析（写路径必须 fail closed，绝不返回空字典覆盖）。"""


class CacheLockTimeout(Exception):
    """等不到跨进程文件锁：本次不写，记录 lock_timeout。"""


def _lock_file_path():
    return _CACHE_FILE + ".lock"


@contextlib.contextmanager
def _cache_file_lock(timeout=None):
    """`fcntl.flock` 排他锁，只包读-改-写，不包 Provider 网络请求。

    Windows（无 fcntl）直接降级为进程内锁：单进程/单 worker 部署约束在
    docs/V2.1_S3_7A_IMPLEMENTATION.md 里写明，不把线程锁冒充成跨进程 single-flight。
    """
    if _fcntl is None:
        yield False
        return
    timeout = _CACHE_LOCK_TIMEOUT if timeout is None else timeout
    fd = os.open(_lock_file_path(), os.O_CREAT | os.O_RDWR, 0o644)
    deadline = time.time() + timeout
    try:
        while True:
            try:
                _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() >= deadline:
                    raise CacheLockTimeout("lock_timeout")
                time.sleep(0.02)
        yield True
    finally:
        try:
            _fcntl.flock(fd, _fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def _cache_readonly_active():
    """只读闩锁只对“进入只读时那个文件”生效。

    换了缓存文件（测试隔离、运维改路径）时旧闩锁不再适用——否则一次历史损坏
    会把后续完全无关的新缓存文件也永久锁死。同一路径仍然必须显式解除。
    """
    if not _CACHE_READ_ONLY["reason"]:
        return False
    try:
        return os.path.realpath(_CACHE_READ_ONLY.get("path") or "") == os.path.realpath(_CACHE_FILE)
    except Exception:
        return False


def _enter_cache_readonly(reason, detail=""):
    """进入只读：先尽力备份 `.corrupt-<UTC>`，备份失败也必须只读。"""
    if _cache_readonly_active():
        return
    backup = ""
    try:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        backup = "%s.corrupt-%s" % (_CACHE_FILE, stamp)
        if os.path.exists(_CACHE_FILE):
            shutil.copy2(_CACHE_FILE, backup)
    except Exception as exc:
        _CACHE_READ_ONLY.update({"reason": "backup_failed",
                                 "detail": "%s;%s" % (detail, exc),
                                 "at": time.time(), "backup": "",
                                 "path": os.path.realpath(_CACHE_FILE)})
        _note_cache_write(False, "backup_failed")
        return
    _CACHE_READ_ONLY.update({"reason": reason, "detail": str(detail)[:300],
                             "at": time.time(), "backup": backup,
                             "path": os.path.realpath(_CACHE_FILE)})


def cache_readonly_state():
    """给 /api/data-health 与测试：只读状态（enabled=False 表示当前文件可写）。"""
    state = dict(_CACHE_READ_ONLY)
    state["enabled"] = _cache_readonly_active()
    return state


def clear_cache_readonly():
    """显式管理动作（人工恢复后调用）；普通请求永远不自动解除。"""
    _CACHE_READ_ONLY.update({"reason": "", "detail": "", "at": None,
                             "backup": "", "path": ""})


def _load_cache_strict():
    """写路径专用：解析失败抛 CacheCorrupt，不把损坏文件当空缓存。"""
    if not os.path.exists(_CACHE_FILE):
        return {}
    try:
        with open(_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (IsADirectoryError, NotADirectoryError):
        # 路径指向目录/父路径不存在：没有缓存文件可读，不属于“文件损坏”，
        # 不能因此把进程锁进只读。
        return {}
    except (OSError, ValueError) as exc:
        raise CacheCorrupt(str(exc))
    if not isinstance(data, dict):
        raise CacheCorrupt("cache_root_not_object")
    return data


def _load_cache():
    """从文件加载缓存（读路径）。损坏 → 备份 + 只读，返回空视图但绝不覆盖原文件。"""
    try:
        return _load_cache_strict()
    except CacheCorrupt as exc:
        _enter_cache_readonly("corrupt_file", str(exc))
        return {}

# 文件缓存锁：RLock 是因为 _cache_update() 内部还会调用 _save_cache()，
# 同一线程要能重入；同时这把锁也保护 _IN_FLIGHT（见下面 _inflight_*）。
_CACHE_LOCK = threading.RLock()

# 后台刷新（SWR）线程登记：测试与停机可等待，避免孤儿线程跨用例写缓存
_BG_THREADS = set()
_BG_LOCK = threading.Lock()

def _save_cache(cache_dict):
    """保存整份缓存到文件（唯一临时文件 + fsync + 原子替换）。

    注意：写单 key 请用 _cache_update()。整份覆盖只适合"我已经持有最新全量快照"的场景，
    否则并发下会把别人刚写进去的 key 覆盖掉。

    返回 True/False：写盘成功与否必须能被调用方识别（S3-3B r1）。
    失败时旧文件保持原样，不会破坏已有合法缓存。

    S3-7A：临时文件名唯一（`tempfile.mkstemp`），不再共用固定 `.tmp`；
    写完 flush + fsync 再 `os.replace`，避免多进程争用同一临时路径或半截 JSON。
    """
    tmp = None
    try:
        with _CACHE_LOCK:
            directory = os.path.dirname(os.path.abspath(_CACHE_FILE)) or "."
            fd, tmp = tempfile.mkstemp(prefix=".data_cache.", suffix=".tmp",
                                       dir=directory)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(cache_dict, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, _CACHE_FILE)
            tmp = None
            try:                      # 目录 fsync（加固项，失败不影响本次写入）
                dfd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass
        return True
    except Exception:
        return False
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


# S3-7A：写盘结果可观测（/api/data-health）。不参与业务判断，失败不影响已返回数据。
_CACHE_WRITE_STATS = {
    "ok": 0, "failed": 0, "lock_timeout": 0, "write_failed": 0,
    "unknown_version": 0, "backup_failed": 0, "readonly": 0,
    "last_reason": "", "last_key": "", "last_at": None,
}


def _note_cache_write(ok, reason="", cache_key=""):
    try:
        with _CACHE_LOCK:
            if ok:
                _CACHE_WRITE_STATS["ok"] += 1
                _CACHE_WRITE_STATS["last_reason"] = ""
            else:
                _CACHE_WRITE_STATS["failed"] += 1
                bucket = {
                    "write_failed": "write_failed",
                    "unknown_version": "unknown_version",
                    "backup_failed": "backup_failed",
                    "lock_timeout": "lock_timeout",
                }.get(reason)
                if bucket is None and str(reason).startswith("readonly"):
                    bucket = "readonly"
                if bucket:
                    _CACHE_WRITE_STATS[bucket] += 1
                _CACHE_WRITE_STATS["last_reason"] = str(reason)[:200]
            _CACHE_WRITE_STATS["last_key"] = cache_key
            _CACHE_WRITE_STATS["last_at"] = time.time()
    except Exception:
        pass


def cache_write_stats():
    """给 /api/data-health 的快照（进程内计数，重启清零）。"""
    with _CACHE_LOCK:
        return dict(_CACHE_WRITE_STATS)


def _cache_update(cache_key, data, fetched_at, meta=None, drop_meta=False):
    """只更新一个 key：读-改-写全程持锁。

    修复的问题：原实现的 _cached_get 在请求开始时 _load_cache() 拿一份快照，
    请求结束再把整份快照写回。两个不同 cache_key 并发时，后写的会用旧快照
    把先写的那个 key 抹掉（lost update）——表现为"刚刷新的数据过一会儿又变回旧值"。

    S3-3B：可选 `meta`（旁路元数据）与数据在**同一次**读-改-写里落盘，
    避免"数据已更新、元数据还是旧的"被当成完整数据。业务数据本身的信封
    `{"__data": ..., "fetched_at": ...}` 一个字都不变。

    S3-3B r1：
      - `meta=None, drop_meta=True` → 同一次更新里删掉该 key 的旧元数据。
        元数据生成失败时必须走这里，否则"新数据 + 旧元数据"可能因内容相同而继续被信任。
      - 返回写盘结果（True/False）。失败时内存可能已更新、磁盘仍是旧数据，
        调用方必须据此把本次响应的完整性降级为 unknown。

    S3-7A（P1-A/P1-B/P1-C）：
      - 有 `meta` 时写 **v2 信封**（key/params/hash/bind_hash/时间/来源全部绑定），
        同一事务内写 schema=1 镜像供旧代码回滚读取；
      - 未知版本/损坏信封原样保留，拒绝覆盖（`unknown_version`）；
      - 信封构造失败（null 数据、缺抓取时间、Mock、NaN、params 不符）一律
        **fail closed**：不写数据、不动旧文件，返回 False。
    """
    if _cache_readonly_active():
        # 损坏文件/备份失败后：不写内存、不写文件，只返回已有数据或 miss。
        _note_cache_write(False, "readonly:%s" % _CACHE_READ_ONLY["reason"], cache_key)
        return False
    try:
        with _CACHE_LOCK:
            with _cache_file_lock():
                return _cache_update_locked(cache_key, data, fetched_at, meta, drop_meta)
    except CacheLockTimeout:
        _note_cache_write(False, "lock_timeout", cache_key)
        return False
    except CacheCorrupt as exc:
        _enter_cache_readonly("corrupt_file", str(exc))
        _note_cache_write(False, "readonly:corrupt_file", cache_key)
        return False


def _cache_update_locked(cache_key, data, fetched_at, meta=None, drop_meta=False):
    """读-改-写的临界区（线程锁 + flock 已由调用方持有）。"""
    cache = _load_cache_strict()
    allowed, why = _envelope.may_overwrite(cache.get(cache_key))
    if not allowed:
        # P1-C：不得自动覆盖未知版本条目；写其他 key 时也必须保留它。
        _note_cache_write(False, "unknown_version", cache_key)
        return False

    entry = None
    mirror = meta
    if meta is not None:
        params = _cache_keys.params_for_key(cache_key)
        try:
            entry = _envelope.build_entry(
                cache_key, data, fetched_at,
                source=(meta or {}).get("source") or "",
                params=params, meta=meta)
        except _envelope.EnvelopeError as exc:
            # 不写新数据，也不删旧镜像：磁盘保持上一份自洽的旧版本。
            _note_cache_write(False, "envelope:%s" % exc, cache_key)
            return False
        mirror = _envelope.build_mirror_v1(entry)

    cache[cache_key] = (entry if entry is not None
                        else {"__data": data, "fetched_at": fetched_at})
    store = cache.get(_META_NAMESPACE)
    if not isinstance(store, dict):
        store = {}
    if mirror is not None:
        store[cache_key] = mirror
    elif drop_meta:
        store.pop(cache_key, None)
    if store:
        cache[_META_NAMESPACE] = store
    elif _META_NAMESPACE in cache:
        cache.pop(_META_NAMESPACE, None)
    ok = _save_cache(cache)
    _note_cache_write(ok, "" if ok else "write_failed", cache_key)
    return ok


def _cache_delete_key(cache_key, expected_hash=None, expected_fetched_at=None):
    """删除单个缓存键的统一事务（S3-7A r2 / P1-A）。

    删除也是"读-改-写"：必须和 `_cache_update()` 使用同一把跨进程文件锁，
    否则旧快照会抹掉另一个进程刚写入的键（lost update），同键场景还会把
    另一进程刚写入的合法数据一起删掉。

    保护规则（缺一不可）：
      1. 只读闩锁生效时拒绝删除；
      2. `_CACHE_LOCK` + `_cache_file_lock()` 同时持有；
      3. 锁内重新 `_load_cache_strict()`，绝不复用调用方锁外的快照；
      4. 只删除与调用方验证过的那一份内容相同的条目（hash / fetched_at）；
      5. 未知版本、损坏信封、无版本凭据的条目一律保留；
      6. 数据条目与 schema=1 元数据镜像同一次落盘删除。

    返回 True 仅表示"确实删除且写盘成功"；条目已被更新/不存在/被保护
    都返回 False，调用方不得把未完成删除报告为成功。
    """
    if _cache_readonly_active():
        _note_cache_write(False, "readonly:%s" % _CACHE_READ_ONLY["reason"], cache_key)
        return False
    if expected_hash is None and expected_fetched_at is None:
        # 没有"本次验证过的版本"可比较：宁可保留，也不做无条件删除。
        _note_cache_write(False, "delete_unverified", cache_key)
        return False
    try:
        with _CACHE_LOCK:
            with _cache_file_lock():
                return _cache_delete_key_locked(cache_key, expected_hash,
                                                expected_fetched_at)
    except CacheLockTimeout:
        _note_cache_write(False, "lock_timeout", cache_key)
        return False
    except CacheCorrupt as exc:
        _enter_cache_readonly("corrupt_file", str(exc))
        _note_cache_write(False, "readonly:corrupt_file", cache_key)
        return False


def _cache_delete_key_locked(cache_key, expected_hash=None, expected_fetched_at=None):
    """删除事务临界区（线程锁 + flock 已由调用方持有）。"""
    cache = _load_cache_strict()
    raw = cache.get(cache_key)
    if raw is None:
        return False                      # 已被删除：没有东西可写，不重写整份文件
    allowed, why = _envelope.may_overwrite(raw)
    if not allowed:
        # 未知版本 / 损坏信封：原样保留，绝不因为一次"清理"就自动删掉。
        _note_cache_write(False, "unknown_version", cache_key)
        return False
    kind = _envelope.classify(raw)
    if kind in ("v1", "v2"):
        current_data, current_ts = raw.get("__data"), raw.get("fetched_at")
    else:
        current_data, current_ts = raw, None
    if expected_hash is not None:
        # 用与旧 `_fingerprint()` 一致的容错 hash：财报里的 inf/NaN 也要能淘汰。
        if _fingerprint(current_data) != expected_hash:
            return False                  # 另一进程已写入新数据：保留它
    if expected_fetched_at is not None:
        if current_ts is None:
            return False
        try:
            if abs(float(current_ts) - float(expected_fetched_at)) > 1e-6:
                return False
        except (TypeError, ValueError):
            return False
    cache.pop(cache_key, None)
    store = cache.get(_META_NAMESPACE)
    if isinstance(store, dict):
        store.pop(cache_key, None)
        if not store:
            cache.pop(_META_NAMESPACE, None)
    ok = _save_cache(cache)
    _note_cache_write(ok, "" if ok else "write_failed", cache_key)
    return ok


# ==============================================================
#  旁路元数据（S3-3B）
#
#  业务数据保持裸结构（list 仍是 list，`{"__data": ..., "fetched_at": ...}`
#  信封一个字不改）；元数据放 `_data_cache.json` 的独立命名空间
#  `__data_meta__`，与业务 key 平级但永不混入数据本体。
#
#  为什么不是单独一个文件：数据与元数据必须能一次原子替换（否则崩溃后
#  会出现"新数据 + 旧元数据"），且现有测试用 patch `_load_cache/_save_cache`
#  隔离缓存 —— 同一份文件让隔离自动生效，不会把测试元数据写进真实目录。
#
#  绑定方式：元数据里存 `data_hash`（规范 JSON 的 sha256）。读取时重新算
#  当前缓存数据的 hash，不一致就整条作废 → 三个维度全部 unknown，
#  绝不让旧元数据冒充当前状态。
# ==============================================================

_META_NAMESPACE = "__data_meta__"
_META_SCHEMA = 1
LEGACY_MIGRATION_INTERVAL = 1800      # 旧缓存一次性安全刷新的冷却（秒）


def _fingerprint(data):
    """数据内容指纹：元数据靠它绑定"这份元数据描述的就是这份数据"。"""
    try:
        blob = json.dumps(data, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return ""
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _meta_record(cache_key):
    """读一条持久化元数据（不存在或形态不对都返回 None）。"""
    with _CACHE_LOCK:
        store = _load_cache().get(_META_NAMESPACE) or {}
        rec = store.get(cache_key) if isinstance(store, dict) else None
    return rec if isinstance(rec, dict) else None


def _cache_payload(cache_key):
    """读缓存条目 → (数据, 抓取时间)。旧格式（裸数据）没有抓取时间。"""
    with _CACHE_LOCK:
        raw = _load_cache().get(cache_key)
    if isinstance(raw, dict) and "__data" in raw:
        return raw.get("__data"), raw.get("fetched_at")
    return raw, None


def _freshness_of(fetched_at, served_from):
    """freshness 只看"这份数据有多旧"，和完整度是两件事。"""
    if served_from == "file_fallback":
        return "stale"
    if not fetched_at:
        return "unknown"
    status, trading = _market_status()
    limit = STALE_AFTER_SEC if trading else 3 * 86400
    try:
        age = time.time() - float(fetched_at)
    except (TypeError, ValueError):
        return "unknown"
    return "fresh" if age <= limit else "stale"


def _meta_trust(record, data, fetched_at):
    """元数据可信性判定 —— 唯一入口，data_meta 与 _needs_legacy_migration 共用。

    返回：
      ok          可信
      missing     没有元数据
      schema      版本不认识（不能拿当前规则解释旧/新格式）
      mismatch    data_hash 与当前数据不一致
      fetched_at  元数据不是这一轮抓取的（时间对不上 / 缺时间）

    r1 复审新增后两条：只比 hash 不够 —— 同样内容的两轮抓取 hash 相同，
    但完整性可能已经从 complete 变成 partial，不能继续复用旧结论。
    """
    if not isinstance(record, dict):
        return "missing"
    if record.get("schema") != _META_SCHEMA:
        return "schema"
    if not record.get("data_hash") or record.get("data_hash") != _fingerprint(data):
        return "mismatch"
    rec_ts = record.get("fetched_at")
    if rec_ts is None or fetched_at is None:
        return "fetched_at"
    try:
        if abs(float(rec_ts) - float(fetched_at)) > 1e-6:
            return "fetched_at"
    except (TypeError, ValueError):
        return "fetched_at"
    return "ok"


def _v2_meta_view(cache_key, params=None):
    """把 v2 信封折算成 `data_meta()` 使用的 schema=1 视图（S3-7A P1-A）。

    返回 `(record, status)`：

    * 不是 v2 条目 → `(None, None)`，调用方继续走旧的 `__data_meta__` 镜像路径；
    * v2 全字段通过 → `(镜像, "ok")`；
    * 只有时间/来源不一致 → `(镜像, "fetched_at"|"mismatch")`，数据可用但**不得**
      complete/fresh；
    * hash/bind/Mock/未知版本 → `(None, "mismatch"|"schema")`，不得沿用任何旧结论。
    """
    with _CACHE_LOCK:
        raw = _load_cache().get(cache_key)
    if not isinstance(raw, dict) or "__data" not in raw:
        return None, None
    if _envelope.classify(raw) != "v2":
        return None, None
    if params is None:
        params = _cache_keys.params_for_key(cache_key)
    result = _envelope.read_entry(raw, cache_key, params)
    if result.status == _envelope.READ_OK_V2:
        return _envelope.build_mirror_v1(raw), "ok"
    if result.status == _envelope.READ_META_MISMATCH:
        fields = result.reason.split(",")
        return _envelope.build_mirror_v1(raw), (
            "fetched_at" if "fetched_at" in fields else "mismatch")
    if result.status in (_envelope.READ_UNSUPPORTED_VERSION,
                         _envelope.READ_CORRUPT_SHAPE):
        return None, "schema"
    if result.status == _envelope.READ_PARAMS_MISMATCH:
        return None, "missing"
    return None, "mismatch"


def data_meta(cache_key, served_from=None, trace=None, data=None):
    """S3-3B：把持久化旁路元数据 + 当前缓存数据合成对外三维度。

    返回字段（缺信息一律 unknown，绝不默认 complete）：
      meta_status    ok / missing / schema / mismatch / fetched_at / orphan / not_persisted
      fetch_status   success / failed / empty / not_attempted / unknown
      completeness   complete / partial / unknown
      freshness      fresh / stale / unknown
      rows/total     int 或 None（未知）
      missing        缺失项（分页号、duplicates:N、meta:* 等）
      fetched_at     epoch（本地抓取时刻，不是交易所时间）
      asof           上游数据时间；上游不提供时 "unknown"
      served_from    本次请求的数据来源（由 _cached_get 的 trace 传入）

    参数：
      data   本次**实际返回**的业务数据（r1）。写盘失败时磁盘还是旧数据，
             只有传进来才能保证 Headers 描述的是本次真正返回的这份数据。
      trace  _cached_get 的来源记录：fetch_failed / fetch_empty / persisted。

    `served_from == "file_fallback"` 表示本次抓上游失败、退回旧数据：
    freshness 必须是 stale，fetch_status 记本次失败（failed）。
    """
    persisted, persisted_at = _cache_payload(cache_key)
    record = _meta_record(cache_key)
    served = served_from or "none"
    trace = trace or {}
    # 只有调用方明确传 served_from="none" 才表示“本次确实没有数据”；
    # 旧调用方不传 served_from 时仍沿用磁盘缓存元信息（兼容）。
    explicit_none = served_from == "none"
    served_data = (data if data is not None
                   else (None if explicit_none else persisted))
    # r2：优先用"本次实际返回的那份数据"的版本（trace["version"]），而不是磁盘条目的时间。
    # 两次读取之间别的请求可能已经更新了缓存：磁盘是 B，本次返回的是 A，
    # 拿 B 的元数据描述 A 就是跨请求错配（GPT 复现）。没有 version 的调用方才退回磁盘时间。
    if "version" in trace:
        version = trace.get("version")
    else:
        version = persisted_at
    out = {
        "cache_key": cache_key,
        "meta_status": "missing",
        "fetch_status": "unknown",
        "completeness": "unknown",
        "freshness": "unknown",
        "rows": (len(served_data) if isinstance(served_data, (list, dict))
                 else (1 if served_data is not None else None)),
        "total": None,
        "missing": [],
        "missing_pages": [],
        "notes": [],
        "duplicates": 0,
        "fetched_at": version,
        "fetched_at_iso": _fmt_ts(version) if version else None,
        "asof": "unknown",
        "source": "",
        "served_from": served,
        "is_mock": False,
        "data_hash": None,
    }

    if served_data is None:
        out["rows"] = None
        # r4：明确“本次无数据”时，不能继续沿用被拒绝磁盘版本的抓取时间。
        if explicit_none:
            out["fetched_at"] = None
            out["fetched_at_iso"] = None
        # S3-7A：v2 条目被拒绝（hash/bind/Mock/未知版本）时，如实报告原因，
        # 不能让 orphan/missing 把“这条缓存不可信”说成“没有元数据”。
        _v2_rec, v2_status = _v2_meta_view(cache_key)
        if v2_status in ("mismatch", "schema", "fetched_at"):
            out["meta_status"] = v2_status
            out["missing"] = {
                "mismatch": ["meta:hash_mismatch"],
                "schema": ["meta:schema_unsupported"],
                "fetched_at": ["meta:fetched_at_mismatch"],
            }.get(v2_status, [])
        else:
            out["meta_status"] = "orphan" if record else "missing"
        if trace.get("fetch_failed"):
            out["fetch_status"] = "failed"      # 本次确实打了上游、并且失败了
        elif trace.get("fetch_empty"):
            out["fetch_status"] = "empty"       # 接口成功，但确实没有数据（≠ 接口挂了）
        elif trace.get("fetch_not_attempted"):
            out["fetch_status"] = "not_attempted"  # 等待他人刷新/冷却期内拒绝，自己没打上游
        return out

    out["data_hash"] = _fingerprint(served_data)

    # ---- r1：写盘失败 → 磁盘上没有能描述这份数据的记录，完整性/新鲜度一律 unknown ----
    if data is not None and trace.get("persisted") is False:
        out["meta_status"] = "not_persisted"
        out["missing"] = ["meta:not_persisted"]
        if trace.get("fetch_failed"):
            out["fetch_status"] = "failed"
        elif trace.get("fetch_empty"):
            out["fetch_status"] = "empty"
        elif served == "network":
            out["fetch_status"] = "success"     # 抓取本身成功，只是没能落盘
        return out

    status = _meta_trust(record, served_data, version)
    # S3-7A：v2 是唯一真源；只有“纯时间/来源不一致”才允许降级，其余一律不可信。
    v2_record, v2_status = _v2_meta_view(cache_key)
    if v2_record is not None:
        record = v2_record
    if v2_status is not None:
        status = "ok" if v2_status == "ok" else v2_status
        if status == "ok":
            status = _meta_trust(record, served_data, version)
    if status != "ok":
        out["meta_status"] = status
        out["missing"] = {
            "mismatch": ["meta:hash_mismatch"],
            "fetched_at": ["meta:fetched_at_mismatch"],
            "schema": ["meta:schema_unsupported"],
        }.get(status, [])
        # 本次抓取失败后退回旧数据：新鲜度与抓取结果必须如实反映降级
        if served == "file_fallback":
            out["freshness"] = "stale"
            out["fetch_status"] = "failed"
        if trace.get("fetch_failed") and served_data is not None:
            out["fetch_status"] = "failed"
        elif trace.get("fetch_empty") and served_data is not None:
            out["fetch_status"] = "empty"
        elif trace.get("fetch_not_attempted") and served_data is not None:
            out["fetch_status"] = "not_attempted"
        if trace.get("stale") and served_data is not None:
            out["freshness"] = "stale"
        return out

    record = record if isinstance(record, dict) else {}
    # rows：优先用元数据里**捕获时**记录的行数。市场资金是 dict（不是 list），
    # `len(served_data)` 会变成字段个数，永远对不上 total=2。
    rec_rows = record.get("rows")
    if isinstance(rec_rows, int) and not isinstance(rec_rows, bool) and rec_rows >= 0:
        rows = rec_rows
    elif isinstance(served_data, (list, dict)):
        rows = len(served_data)
    else:
        rows = 1
    completeness = str(record.get("completeness") or "unknown")
    total = record.get("total")
    if completeness == "complete" and (total is None or rows != total):
        # 防御：元数据自称完整，但行数对不上 total → 降级，不冒充完整
        completeness = "partial" if total is not None else "unknown"
    out.update({
        "meta_status": "ok",
        "fetch_status": record.get("fetch_status") or "unknown",
        "completeness": completeness,
        "rows": rows,
        "total": total,
        "missing": [str(m) for m in (record.get("missing") or [])],
        "missing_pages": list(record.get("missing_pages") or []),
        "notes": [str(n) for n in (record.get("notes") or [])],
        "duplicates": int(record.get("duplicates") or 0),
        "fetched_at": record.get("fetched_at") or persisted_at,
        "asof": (str(record.get("asof") or "").strip() or "unknown"),
        "source": record.get("source") or "",
        "is_mock": bool(record.get("is_mock")),
    })
    out["fetched_at_iso"] = _fmt_ts(out["fetched_at"]) if out["fetched_at"] else None
    out["freshness"] = _freshness_of(out["fetched_at"], served)
    if served == "file_fallback":
        out["fetch_status"] = "failed"      # 本次抓取失败后才退回的旧数据
    elif served == "network":
        # 持久化镜像里的 fetch_status 固定 not_attempted（历史版本状态不能冒充
        # 本次请求）；本次确实打了上游并成功，请求状态在这里补。
        out["fetch_status"] = "success"
    if trace.get("fetch_failed") and served_data is not None:
        out["fetch_status"] = "failed"
    elif trace.get("fetch_empty") and served_data is not None:
        out["fetch_status"] = "empty"
    elif trace.get("fetch_not_attempted") and served_data is not None:
        # 等待 leader 恢复/读已验证内存：数据本身可能来自成功抓取，
        # 但“本次请求是否调用 Provider”必须按请求维度如实记为 not_attempted。
        out["fetch_status"] = "not_attempted"
    if trace.get("stale") and served_data is not None:
        out["freshness"] = "stale"
    # r2 P1-B：r1 写下的 v2 条目把腾讯报价日期标成 asof_source=derived。
    # 资金数据没有这个业务日期，读到旧条目时也必须报 unknown，不能继续借用。
    if cache_key == "market_flow" and record.get("asof_source") == "derived":
        out["asof"] = "unknown"
    return out


# ==============================================================
#  Short-lived in-memory cache（交易时段 8 秒 TTL，减少重复外部调用）
#  2026-08 升级：SWR(过期先返回旧数据后台重建) + single-flight(并发只建一次)
# ==============================================================

_IN_MEMORY_CACHE = {}   # key -> {"data": ..., "time": fetched_at}
_IN_MEMORY_TTL = 8      # seconds

# 外部数据源调用统计（进程内，重启清零）——只给"数据健康"面板用，不参与业务判断
SOURCE_STATS = {}       # source -> {calls, ok, fail, ms_total, last_ok, last_error, last_error_at}
_SOURCE_LOCK = threading.Lock()


def record_source(source, ok, ms, error=""):
    """记录一次外部数据源调用结果（成功/失败、耗时、最近错误）。"""
    name = str(source or "unknown")
    now = time.time()
    try:
        with _SOURCE_LOCK:
            st = SOURCE_STATS.setdefault(name, {
                "calls": 0, "ok": 0, "fail": 0, "ms_total": 0.0,
                "last_ok": None, "last_error": "", "last_error_at": None})
            st["calls"] += 1
            st["ms_total"] += float(ms or 0)
            if ok:
                st["ok"] += 1
                st["last_ok"] = now
            else:
                st["fail"] += 1
                st["last_error"] = str(error or "")[:200]
                st["last_error_at"] = now
    except Exception:
        pass   # 统计失败绝不能影响主流程


def source_stats():
    """给 /api/data-health 的快照（成功率、平均耗时、最近错误）。"""
    out = {}
    with _SOURCE_LOCK:
        for name, st in SOURCE_STATS.items():
            calls = st["calls"] or 1
            out[name] = {
                "calls": st["calls"],
                "success_rate": round(st["ok"] / calls, 3),
                "avg_ms": round(st["ms_total"] / calls, 1),
                "last_ok_at": (_fmt_ts(st["last_ok"]) if st["last_ok"] else None),
                "last_error": st["last_error"],
                "last_error_at": (_fmt_ts(st["last_error_at"]) if st["last_error_at"] else None),
            }
    return out


# 缓存层统计（与 Provider 的上游统计分开：命中不等于发生了一次请求）
CACHE_STATS = {"hit": 0, "miss": 0, "stale_served": 0, "closed_served": 0, "refresh": 0}
_CACHE_STATS_LOCK = threading.Lock()


def _bump(key, n=1):
    try:
        with _CACHE_STATS_LOCK:
            CACHE_STATS[key] = CACHE_STATS.get(key, 0) + n
    except Exception:
        pass


def cache_stats():
    """缓存命中/未命中/降级/休市直出 —— 用来证明"缓存命中不算一次真实请求"。"""
    with _CACHE_STATS_LOCK:
        snap = dict(CACHE_STATS)
    total = snap["hit"] + snap["miss"] + snap["closed_served"] + snap["stale_served"]
    snap["total"] = total
    snap["hit_rate"] = round(snap["hit"] / total, 3) if total else 0.0
    return snap


def provider_stats():
    """Provider 层（真实上游请求）统计，见 services/data/telemetry.py。"""
    try:
        from services.data import telemetry
        return telemetry.snapshot()
    except Exception:
        return {}


def _fmt_ts(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except Exception:
        return None
_IN_FLIGHT = {}         # key -> threading.Event，正在构建中的请求（single-flight）
_LAST_SUCCESS = {}      # key -> float，最后成功构建时间（/api/ready 硬过期判断用）


def _get_from_cache(key):
    """交易时段内存缓存：TTL 内返回已有结果，不调外部 API"""
    cached = _IN_MEMORY_CACHE.get(key)
    if cached and (time.time() - cached['time']) < _IN_MEMORY_TTL:
        return cached['data']
    return None


def _memory_entry(value, ts, params=None):
    """构造可验证的内存条目：只有成功 Provider 写入才带 verified 标记。

    verified 只代表“这份内存值由一次已通过校验的抓取产生”，不是全局抓取状态；
    hash 用来防止测试/其他代码随后原地篡改同一条目仍被当成真实数据。
    S3-7A：同时记录 params，内存层也要能拒绝“同键不同参数”的串味条目。
    """
    entry = {
        "data": value,
        "time": ts,
        "verified": True,
        "verified_hash": _fingerprint(value),
    }
    if params is not None:
        entry["params"] = dict(params)
    return entry


def _set_in_cache(key, data):
    _IN_MEMORY_CACHE[key] = {'data': data, 'time': time.time()}


def _inflight_acquire(cache_key):
    """原子地"检查 + 登记"。返回 (my_event, other_event)：

    - 抢到：返回 (Event, None)，调用方负责 release
    - 别人在跑：返回 (None, 别人的 Event)，调用方只能等
    """
    with _CACHE_LOCK:
        evt = _IN_FLIGHT.get(cache_key)
        if evt is not None:
            return None, evt
        evt = threading.Event()
        _IN_FLIGHT[cache_key] = evt
        return evt, None


def _inflight_release(cache_key, evt):
    with _CACHE_LOCK:
        _IN_FLIGHT.pop(cache_key, None)
    evt.set()


def _is_empty_result(value):
    """空结果判定（只看容器，不猜业务含义）。"""
    return value is None or (isinstance(value, (dict, list, tuple, str)) and len(value) == 0)


def _refresh_is_valid(fresh, validate_fn, existing):
    """后台刷新结果能不能覆盖现有缓存。

    2026-11 P1 修复：原来只写 ``validate_fn is None or validate_fn(fresh)``，
    validate_fn=None 时 ``None`` 也能过关 —— 一次失败的后台抓取会把内存缓存、
    文件缓存和 _LAST_SUCCESS 同时刷成 None，页面从"有数据"变成"暂无数据"。
    四条规则收在一处，和 _cached_get() 里的 _ok() 同口径：
      1. None 永远无效
      2. 有 validate_fn 以它为准；它自己抛异常也算无效
      3. 空结果不许覆盖非空的旧缓存（SWR 的意义是保住最后一次好数据）
      4. 其余放行
    """
    if fresh is None:
        return False
    if validate_fn is not None:
        try:
            if not validate_fn(fresh):
                return False
        except Exception:
            return False
    if _is_empty_result(fresh) and not _is_empty_result(existing):
        return False
    return True


def _spawn_background(target, name="bg"):
    """登记式的后台线程：便于测试/停机等待，避免“孤儿 SWR 线程”跨用例写缓存。

    S3-7A 实测背景：SWR 线程若在测试的 mock 撤销后才完成，会真的打上游并把
    数据写进*下一个*用例的临时缓存文件。生产上无害（本来就是后台刷新），
    但测试必须能 join 到它，否则隔离性无法证明。
    """
    def _run():
        try:
            target()
        finally:
            with _BG_LOCK:
                _BG_THREADS.discard(threading.current_thread())

    t = threading.Thread(target=_run, name=name, daemon=True)
    if not isinstance(t, threading.Thread):
        # 测试可能把 threading.Thread 换成“内联执行”的假线程：不登记，直接跑
        return t.start()
    with _BG_LOCK:
        _BG_THREADS.add(t)
    t.start()
    return t


def background_threads():
    """仍在运行的后台刷新线程（只读观测）。"""
    with _BG_LOCK:
        return [t for t in _BG_THREADS
                if getattr(t, "is_alive", lambda: False)()]


def wait_background(timeout=2.0):
    """等待后台刷新线程结束；返回仍未结束的线程名列表（供测试/停机）。"""
    deadline = time.time() + max(0.0, timeout)
    while True:
        alive = background_threads()
        if not alive or time.time() >= deadline:
            return [t.name for t in alive]
        for t in alive:
            join = getattr(t, "join", None)
            if join is None:
                continue
            join(min(0.05, max(0.0, deadline - time.time())))


def _spawn_refresh(cache_key, fetcher, validate_fn, meta_fn=None):
    """SWR 后台刷新：不阻塞当前请求，重建成功后更新内存 + 文件缓存。

    2026-11 修复三件事：
    1. 检查/登记/清理三者都走 _CACHE_LOCK（原来裸字典操作，两个请求可能同时刷新）
    2. 文件缓存写入与 _store() 同构：{"__data": ..., "fetched_at": ...}
       原来写成裸数据，重启后 _file_cache() 认不出来源时间 → 页面显示"抓取时间未知"
    3. 同时更新 _LAST_SUCCESS（/api/ready 的硬过期判断依赖它）

    S3-3B：`meta_fn` 与前台 _store() 用同一个函数生成旁路元数据 ——
    否则后台刷新会把 partial 数据写成"没有元数据"，重启后退化成 unknown。
    """
    evt, _ = _inflight_acquire(cache_key)
    if evt is None:
        return          # 已有刷新在跑，直接跳过

    def _refresh():
        try:
            fresh = fetcher()
            # 只有"确实拿到比旧缓存更好的数据"才允许写三处缓存
            existing = _IN_MEMORY_CACHE.get(cache_key, {}).get("data")
            if _refresh_is_valid(fresh, validate_fn, existing):
                ts = time.time()
                meta, meta_failed = None, False
                if meta_fn is not None:
                    try:
                        meta = meta_fn(fresh, ts)
                    except Exception:
                        meta = None
                    if not isinstance(meta, dict) or not meta:
                        meta, meta_failed = None, True
                if meta_fn is not None:
                    # r1b：先落盘、后发布。写盘失败时磁盘仍是旧数据 + 旧元数据，
                    # 此时若先把新数据写进 _IN_MEMORY_CACHE，响应会拿新数据配旧
                    # complete 元数据（GPT 复现：新 partial 被旧 complete 掩盖）。
                    if not _cache_update(cache_key, fresh, ts, meta=meta,
                                         drop_meta=meta_failed):
                        return
                else:
                    _cache_update(cache_key, fresh, ts)
                with _CACHE_LOCK:
                    _IN_MEMORY_CACHE[cache_key] = _memory_entry(
                        fresh, ts, _cache_keys.params_for_key(cache_key))
                    _LAST_SUCCESS[cache_key] = ts
        except Exception:
            pass          # 后台刷新失败不影响前台：旧内存/文件缓存原样保留
        finally:
            _inflight_release(cache_key, evt)

    _spawn_background(_refresh, "swr:%s" % cache_key)


def _get(url, params=None, timeout=8):
    try:
        resp = requests.get(url, params=params, headers=HEADERS, timeout=timeout)
        resp.encoding = "utf-8"
        return resp.text
    except:
        return None


# ==============================================================
#  市场交易时段检测 + 文件持久化缓存
# ==============================================================

def _market_status():
    """判断当前 A 股交易状态
    返回: ('交易中'|'开盘集合竞价'|'待连续竞价'|'收盘集合竞价'|'午间休盘'|'未开盘'|'已收盘'
           |'周末休市'|'节假日休市'|'交易所特别休市'|'交易状态未知', refreshable)

    S5-A 起：
      - 时间一律按 Asia/Shanghai 计算（`market_calendar.now_shanghai`），
        不再读服务器本地时区；`TZ=UTC` 的部署不会再把 10:00 判成"已收盘"；
      - 交易日走三态日历（`trading_day_status`）：日历缺失/损坏/来源未验证/
        年份未覆盖时返回"交易状态未知"，**不冒充"交易中"或"确认休市"**；
      - 时段按 2026-07-06 起上交所规则：09:15–09:25 开盘集合竞价、
        09:25–09:30 待连续竞价、14:57–15:00 收盘集合竞价；
      - 第二个返回值语义是 **refreshable**（此刻是否允许按 TTL 正常刷新），
        不是"已确认在交易"，也不等于 in_session（09:25–09:30 的 in_session 为
        False 但 refreshable 仍为 True）。未知时取 True：无法确认休市就按可能开市
        处理，刷新仍受 TTL / single-flight 约束，既不会每请求打上游，
        也不会像"确认休市"那样无限期直出旧缓存。
    """
    state = market_state()
    return state["status"], state["refreshable"]


def calendar_info():
    """给 /api/health 和测试用：日历配置状态（configured=False 说明不能驱动交易判断）。"""
    cal = load_calendar()
    info = calendar_state(cal=cal)
    # 旧字段保持原样，新字段只增不改
    info.update({
        "configured": cal["configured"],
        "source": cal["source"],
        "holidays": len(cal["holidays"]),
        "extra_trading_days": len(cal["extra"]),
        "error": cal["error"],
        "path": os.path.basename(cal["path"]),
    })
    return info


def yuan_to_yi(value):
    """金额字段：元 → 亿元，保留两位小数。

    只接受"源给的元"这一种口径，不再按数值大小猜单位 —— 旧实现
    `round(v/1e8,2) if abs(v) > 1e6 else round(v,2)` 会把百分比 -299 当成 -299 亿，
    也会把 100 万以下的真实净流入按"元"原样返回。
    缺失就抛异常，由调用方决定"这条记录不可用"，绝不默认填 0。
    """
    if value is None or value == "":
        raise ValueError("missing monetary field")
    return round(float(value) / 100_000_000, 2)


def _finite_number(value):
    """有限实数（bool 不算数值）。None 由调用方按字段规则单独处理。"""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(float(value)))


def _flow_payload_numbers_valid(data):
    """market_flow 实际输出到业务/图表的数值必须全部有限。

    P1-r3：旧 v1 缓存的顶层金额合法、但 `indices[*]` 或 `index_price/
    index_change` 里含 NaN/Infinity 时，`_has_valid_data()` 以前会放行。
    这里覆盖：
      - 顶层主力/超大/大单（必须有）；
      - 顶层中单/小单（允许 None，不允许非有限）；
      - index_price / index_change（允许 None，不允许非有限）；
      - indices[*] 的上述金额字段（中/小单允许 None）。
    """
    for field in ("main_force", "super_large", "large_order"):
        if not _finite_number(data.get(field)):
            return False
    for field in ("middle_order", "small_order"):
        value = data.get(field)
        if value is not None and not _finite_number(value):
            return False
    for field in ("index_price", "index_change"):
        value = data.get(field)
        if value is not None and not _finite_number(value):
            return False
    rows = data.get("indices")
    if rows is not None:
        if not isinstance(rows, list):
            return False
        for row in rows:
            if not isinstance(row, dict):
                return False
            for field in ("main_force", "super_large", "large_order"):
                if not _finite_number(row.get(field)):
                    return False
            for field in ("middle_order", "small_order"):
                value = row.get(field)
                if value is not None and not _finite_number(value):
                    return False
    return True


def _has_valid_data(data):
    """检查市场资金 dict 是否包含**真实的资金记录**（不是全零/全空）。

    S2-C 修正：这里不再要求 `index_price > 0`。
    指数报价（腾讯）与资金流（东财）是两个独立来源：报价失败不能让已经
    成功拿到的资金数据变成"没有数据"；反过来，资金源失败时上游返回 None，
    也不会因为报价存在就凭空组装出 0 亿资金合计。

    S2-r3 P1：所有实际输出到业务/图表的数值（含嵌套 indices、index_price、
    index_change）都必须有限；非有限旧缓存一律拒绝，允许受控刷新。

    判据：
      - 源明确返回过资金记录（`_flow_available is True`）→ 全 0 也是真实数据；
      - 旧缓存没有该标记 → 退回"至少一项非零"的保守判断，避免把空结果当行情。
    """
    if not data:
        return False
    if "main_force" in data:
        if not _flow_payload_numbers_valid(data):
            return False
        if data.get("_flow_available") is True:
            return True
        flow_fields = ["main_force", "super_large", "large_order",
                       "middle_order", "small_order"]
        vals = [data.get(f) for f in flow_fields
                if isinstance(data.get(f), (int, float))
                and not isinstance(data.get(f), bool)
                and math.isfinite(float(data.get(f)))]
        return any(abs(v) > 0.01 for v in vals)
    return True


def _cached_get(cache_key, fetcher, validate_fn=None, source="", ttl=None, force=False,
                trace=None, meta_fn=None, allow_file_fallback=True):
    """统一的缓存读写（SWR + single-flight + 数据标注注入）

    cache_key:    字符串标识
    fetcher:      无参函数，返回可 JSON 序列化的数据
    validate_fn:  可选，接收数据返回 bool，判断数据是否有效
    source:       数据源名称（如 "tencent"/"eastmoney"），注入返回数据
    ttl:          内存缓存秒数（默认 _IN_MEMORY_TTL）
    force:        为 True 时跳过全部缓存，强制同步拉取并写回缓存（手动更新按钮用）
    trace:        可选 dict；本函数在**实际决定返回数据的那条路径**里写入
                  {"served": "network|memory|stale|file|file_fallback|none"}，
                  调用方据此判断"这次是从哪拿到的"，不用靠调用前的缓存状态去猜。
    meta_fn:      可选 `fn(value, ts) -> dict`；写缓存时生成旁路元数据（S3-3B）。
                  只对需要三维度可验证的 key（板块）传，其它 key 不传即老行为。
    allow_file_fallback:
                  False 时任何路径都不得退回磁盘旧值（S3-7A r2 / P1-B）。
                  仅用于"可信元数据已声明 Mock"的恢复：旧 v1 行没有 is_mock，
                  file_fallback 会把 Mock 文件当真实数据返回。

    行为：
    - 交易时段：TTL 内命中内存直接返回；过期先返回旧数据并后台重建（SWR）；
      并发同 key 只允许一次真实构建（single-flight）；构建失败降级文件缓存
    - 非交易时段：优先文件缓存（定格快照），无缓存才抓一次
    - force=True：无视交易时段/缓存，直接抓取并写回（抓取失败仍降级文件缓存）
    - 返回的 dict 自动注入 _asof(数据获取时间)/_market_status/_source
    """
    status, is_trading = _market_status()
    ttl = ttl or _IN_MEMORY_TTL
    now = time.time()
    # S3-7A：参数是缓存身份的一部分。所有层（内存/SWR/single-flight/文件/休市/force）
    # 都用同一个 scoped key，并从键解析出同一份 params 做校验。
    params = _cache_keys.params_for_key(cache_key)

    def _mark(where, version=None):
        """记录本次实际返回来源 + **该返回值所属的缓存版本**（r2）。

        version 是这条返回路径上那份数据的 fetched_at（内存/文件/网络各自的真实时间）。
        data_meta() 必须用它把"这份数据"和"描述这份数据的元数据"绑在一起；
        没有它就会出现"请求拿到旧 A、元数据却是新 B"的跨请求错配（GPT 复现）。
        """
        if trace is not None:
            trace["served"] = where
            trace["version"] = version
            trace["version_known"] = version is not None
        return where

    def _inject(value, asof):
        if isinstance(value, dict):
            # 浅拷贝：不把 _asof 写回缓存本体，否则同一份数据每读一次就把时间刷成"现在"
            value = dict(value)
            value["_asof"] = asof
            value["_asof_known"] = asof is not None
            age = (time.time() - asof) if asof else None
            value["_age_sec"] = round(age, 1) if age is not None else None
            # 陈旧判定：盘中 15 分钟；休盘时允许"最近一次收盘"的旧快照，
            # 但超过 3 天（例如缓存停在两个月前）必须标出来，不能当最新行情。
            if asof is None:
                stale, why = True, "缓存没有抓取时间（旧格式），无法确认新鲜度"
            else:
                limit = STALE_AFTER_SEC if is_trading else 3 * 86400
                stale = age > limit
                why = "" if not stale else f"缓存已 {age/60:.0f} 分钟未更新"
            value["_stale"] = stale
            value["_stale_reason"] = why
            value["_market_status"] = status
            if source:
                value["_source"] = source
        return value

    def _store(value, ts=None):
        ts = ts if ts is not None else now
        _IN_MEMORY_CACHE[cache_key] = _memory_entry(value, ts, params)
        _LAST_SUCCESS[cache_key] = ts
        # 旁路元数据与业务数据同一次落盘（S3-3B）；生成失败也不能影响主流程，
        # 但必须**同一次**把旧元数据删掉 —— 否则"新数据 + 旧元数据"可能因内容
        # 相同（hash 相同）继续被当成可信，把旧的 complete 复用到新一轮数据上（r1）。
        meta, meta_failed = None, False
        if meta_fn is not None:
            try:
                meta = meta_fn(value, ts)
            except Exception:
                meta = None
            if not isinstance(meta, dict) or not meta:
                meta, meta_failed = None, True
        # 落盘结构与 _spawn_refresh 完全一致：{"__data": ..., "fetched_at": ...}
        persisted = _cache_update(cache_key, value, ts, meta=meta,
                                  drop_meta=meta_failed)
        if trace is not None:
            trace["persisted"] = bool(persisted)
        return value

    def _memory_usable(mem):
        """内存条目也要过一遍“参数 + Mock + hash”三道闸（S3-7A P0-A/P0-B）。

        测试/旧代码手工塞进来的条目没有 verified_hash，保持兼容（不因缺字段否定）；
        但一旦带了 hash 或 params，就必须对得上。
        """
        if not mem:
            return False
        stored_params = mem.get("params")
        if stored_params is not None and params is not None \
                and not _cache_keys.params_equal(stored_params, params):
            if trace is not None:
                trace["cache_rejected"] = "params_mismatch"
            return False
        value = mem.get("data")
        if _envelope.value_declares_mock(value):
            if trace is not None:
                trace["mock_rejected"] = True
            return False
        verified_hash = mem.get("verified_hash")
        if verified_hash is not None:
            try:
                if verified_hash != _envelope.data_hash(value):
                    if trace is not None:
                        trace["cache_rejected"] = "memory_hash_mismatch"
                    return False
            except _envelope.EnvelopeError:
                if trace is not None:
                    trace["cache_rejected"] = "memory_hash_error"
                return False
        return True

    def _file_cache():
        """返回 (注入标注后的值, 该缓存条目的 fetched_at)；无可用缓存返回 (None, None)。

        S3-7A：文件层统一经过 `cache_envelope.read_entry()`。hash/bind 不匹配、
        Mock、未知版本、params 不符都**不返回业务值**（P1-B/P1-C）；
        只有纯时间/来源元数据不一致时，才允许降级返回并标记 untrusted。
        """
        with _CACHE_LOCK:
            raw = _load_cache().get(cache_key)
        if raw is None:
            return None, None
        result = _envelope.read_entry(raw, cache_key, params)
        if not result.usable:
            if trace is not None:
                trace["cache_rejected"] = result.status
                trace["cache_reason"] = result.reason
            return None, None
        if trace is not None and result.status == _envelope.READ_META_MISMATCH:
            trace["meta_untrusted"] = result.reason
        val, fetched_at = result.data, result.fetched_at
        if trace is not None:
            # S3-7A r2：记录**持久化的原始值**的内容指纹，供删除事务比对。
            # 不能用注入 `_asof/_stale` 之后的副本 —— 那已经不是文件里的那一份。
            trace["served_hash"] = _fingerprint(val)
            trace["served_fetched_at"] = fetched_at
        if fetched_at:
            # 重启后把落盘的抓取时间补回内存，/api/ready 与前端时间戳才有依据
            _LAST_SUCCESS.setdefault(cache_key, fetched_at)
        return _inject(val, fetched_at), fetched_at

    def _ok(v):
        """None 永远不算有效数据：宁可显示"暂无数据"，也不能把 null 存进缓存。

        S3-7A：行级 Mock 也不算有效数据 —— 不管 Provider 怎么说，Mock 不能
        进入生产响应（`meta.is_mock=false` 也不能覆盖）。
        """
        if v is None:
            return False
        if _envelope.value_declares_mock(v):
            if trace is not None:
                trace["mock_rejected"] = True
            return False
        return validate_fn is None or validate_fn(v)

    def _timed_fetch():
        """包一层计时：数据健康面板要"成功率 / 响应时间 / 最近错误"，只能在这里记。"""
        t0 = time.time()
        try:
            v = fetcher()
        except Exception as e:
            record_source(source or cache_key, False, (time.time() - t0) * 1000,
                          f"{type(e).__name__}: {str(e)[:120]}")
            raise
        good = _ok(v)
        record_source(source or cache_key, good, (time.time() - t0) * 1000,
                      "" if good else "返回空数据或未通过校验")
        return v

    def _fallback_file():
        """文件缓存兜底；`allow_file_fallback=False` 时一律视为没有旧值。"""
        if not allow_file_fallback:
            return None, None
        return _file_cache()

    # 强制刷新：跳过所有缓存层，同步拉取并写回
    if force:
        _bump("miss")
        fresh = _timed_fetch()
        if _ok(fresh):
            _mark("network", now)
            return _inject(_store(fresh), now)
        cached, cver = _fallback_file()
        if cached is not None:
            _mark("file_fallback", cver)   # 强制刷新失败 → 返回旧缓存，同样是降级
            return cached
        _mark("none", None)
        return fresh

    if is_trading:
        mem = _IN_MEMORY_CACHE.get(cache_key)
        if not _memory_usable(mem):
            if mem is not None:
                # 参数不符/行内 Mock/内容被篡改：摘掉，不能让它参与 SWR 或命中。
                _IN_MEMORY_CACHE.pop(cache_key, None)
            mem = None
        # 1) 新鲜内存 → 直接返回
        if mem and (now - mem["time"]) < ttl:
            _bump("hit")
            _mark("memory", mem["time"])
            return _inject(mem["data"], mem["time"])
        # 2) 过期内存 → SWR：先返回旧数据，后台异步重建
        if mem:
            _bump("stale_served")
            _bump("refresh")
            if meta_fn is None:
                _spawn_refresh(cache_key, _timed_fetch, validate_fn)
            else:
                _spawn_refresh(cache_key, _timed_fetch, validate_fn, meta_fn=meta_fn)
            _mark("stale", mem["time"])
            return _inject(mem["data"], mem["time"])
        # 3) 无内存 → single-flight 同步构建（并发只建一次，检查+注册原子化）
        evt, other = _inflight_acquire(cache_key)
        waiting = evt is None
        if waiting:
            evt = other
            evt.wait(5)  # 别人正在构建：最多等 5 秒
            mem = _IN_MEMORY_CACHE.get(cache_key)
            if mem and _memory_usable(mem):
                _bump("hit")
                _mark("memory", mem["time"])   # 等别人构建完再读内存 = 内存命中，不是读文件
                return _inject(mem["data"], mem["time"])
            cached, cver = _fallback_file()
            if cached is not None:
                # 等到的是"别人没建成、只剩旧文件缓存"→ 这是降级，不是休市读盘
                _mark("file_fallback", cver)
                return cached
            _mark("none", None)
            return None
        try:
            _bump("miss")
            fresh = _timed_fetch()
            if _ok(fresh):
                _mark("network", now)
                return _inject(_store(fresh), now)
            # 构建失败（含网络异常）→ 文件缓存兜底
            cached, cver = _fallback_file()
            if cached is not None:
                _mark("file_fallback", cver)
                return cached
            _mark("none", None)
            return fresh
        except Exception:
            # 抓取抛异常（超时/连接失败）不能把整个请求打成 500：
            # 有旧缓存就返回旧缓存（带 _stale），没有就返回 None 让路由给"暂无数据"
            cached, cver = _fallback_file()
            if cached is not None:
                _mark("file_fallback", cver)
            else:
                _mark("none", None)
                if trace is not None:
                    trace["fetch_failed"] = True   # 让 X-Data-Fetch-Status 如实记 failed
            return cached if cached is not None else None
        finally:
            _inflight_release(cache_key, evt)

    # 非交易时段：优先文件缓存（定格快照）
    cached, cver = _fallback_file()
    # 注意：缓存值可能是 list（板块资金流），list 没有 _stale 字段，不能直接 .get()
    if cached is not None and not (isinstance(cached, dict) and cached.get("_stale")):
        _bump("closed_served")
        _mark("file", cver)
        return cached
    # 无缓存，或缓存已经旧到不能代表"最近一次收盘"（例如停在两个月前）：
    # 先尝试抓一次；抓到就存，抓不到才退回旧缓存并保留 _stale 标记。
    try:
        fresh = fetcher()
    except Exception:
        fresh = None
    if _ok(fresh):
        _mark("network", now)
        return _inject(_store(fresh), now)
    if cached is not None:
        # 上游刷新没成功，退回的是旧快照：file_fallback（不是"休市直接读盘"）
        _mark("file_fallback", cver)
        return cached
    _mark("none", None)
    return fresh


# ==============================================================
#  腾讯行情接口（最稳定，任何时候都可用）
# ==============================================================

def _tencent_quote(code):
    """获取腾讯个股/指数行情

    V2.1 S1：真正的请求与解析搬到了 services/data/providers/tencent.py。
    这里保留原函数名与返回结构（~ 切分后的字段列表），失败依旧返回 None ——
    上层 get_stock_quote / get_market_flow 完全不用改。
    需要知道"到底为什么失败"时用 services.data.registry.call() 拿 ProviderResult。
    """
    result = _providers.call("tencent_quote", code)
    return result.data if result.ok() else None


# ==============================================================
#  1. 全市资金走向（腾讯大盘 + 模拟拆分）
# ==============================================================

MARKET_FLOW_INDICES = (
    {"name": "上证指数", "code": "000001"},     # → secid 1.000001（指数语义，不是平安银行）
    {"name": "深证成指", "code": "399001"},     # → secid 0.399001
)


def _provider_status(result):
    """ProviderResult → 请求级四态（success/partial/empty/failed/not_attempted）。

    `unavailable` 表示根本没调用（未注册/主动关闭），归入 not_attempted；
    `stale` 只应由缓存层产生，Provider 返回时按 success 处理。
    """
    if result is None:
        return "failed"
    status = getattr(result, "status", "") or "failed"
    if status == "unavailable":
        return "not_attempted"
    return status if status in ("success", "partial", "empty", "failed", "stale") else "failed"


def _asof_or_unknown(value):
    """业务日期只接受源明确给出的 8 位日期；否则 unknown，绝不拿 now() 顶替。"""
    raw = str(value or "").strip()
    if len(raw) == 8 and raw.isascii() and raw.isdigit():
        return raw
    if (len(raw) == 10 and raw[4] == "-" and raw[7] == "-"
            and raw.replace("-", "").isascii() and raw.replace("-", "").isdigit()):
        return raw.replace("-", "")
    return "unknown"


def _market_flow_meta(value, fetched_at):
    """market_flow 的 v2 元数据：只描述**这份数据本身**，不写请求状态。

    * rows = 实际可用的指数条数；total = 配置的指数个数；
    * completeness：两个指定指数都可用且中/小单齐全才是 complete；
    * missing：缺失指数以 `index:<code>` 记；
    * asof 只来自 `flow_asof`（东方财富资金数据自己的业务日期）；
      东财 ulist 没有时间戳 → unknown。**绝不**借用腾讯报价日期；
    * asof_source：provider / unknown，如实反映上面的来源；
    * fetch_status 固定 not_attempted —— 持久化条目不代表任何一次请求。
    """
    indices = value.get("indices") or []
    configured = value.get("configured_indices") or []
    coverage = value.get("configured_index_coverage") or "unknown"
    complete = (coverage == "complete" and not value.get("_flow_partial")
                and len(indices) == len(configured))
    missing = ["index:%s" % code for code in (value.get("missing_indices") or [])]
    for code in (value.get("missing_amount_indices") or []):
        item = "index:%s:amount" % code
        if item not in missing:
            missing.append(item)
    asof = _asof_or_unknown(value.get("flow_asof"))
    meta = {
        "schema": _META_SCHEMA,
        "cache_key": "market_flow",
        "source": "eastmoney_flow",
        "fetch_status": "not_attempted",
        "completeness": "complete" if complete else "partial",
        "rows": len(indices),
        "total": len(configured) or None,
        "missing": missing,
        "notes": [],
        "duplicates": int(value.get("duplicates") or 0),
        "asof": asof,
        "asof_source": "provider" if asof != "unknown" else "unknown",
        "is_mock": False,
    }
    return meta


def get_market_flow(trace=None):
    """指定指数（上证 / 深证成指）资金合计。

    口径（S2-B）：两个指数齐全只证明 `configured_index_coverage=complete`，
    不推断全市场；`full_market_coverage` 恒为 unknown。缺失指数时 total 是
    部分合计，标签由上层按 coverage 生成。
    """
    attempt = {}

    def _fetch():
        # 记录是谁执行的：只有本请求线程同步抓到的结果才能当作"本次请求状态"。
        # SWR 后台线程同样会调用 _fetch，但那是另一次请求，不能写进本次 trace。
        attempt["thread"] = threading.get_ident()

        date = ""
        index_name = MARKET_FLOW_INDICES[0]["name"]
        index_price = None
        index_change = None

        # 并行调用腾讯（大盘行情） + 东方财富（资金流向），互不阻塞。
        with ThreadPoolExecutor(max_workers=2) as pool:
            tencent_fut = pool.submit(_providers.call, "tencent_quote", "000001")
            em_fut = pool.submit(_providers.call, "eastmoney_flow",
                                 mode="market_snapshot", indices=MARKET_FLOW_INDICES)
            quote_res = tencent_fut.result()
            flow_res = em_fut.result()

        quote_status = _provider_status(quote_res)
        parts = quote_res.data if (quote_res is not None and quote_res.ok()) else None
        if parts:
            try:
                name = parts[1] if len(parts) > 1 and parts[1] else index_name
                price = float(parts[3]) if len(parts) > 3 and parts[3] else None
                change = float(parts[32]) if len(parts) > 32 and parts[32] else None
            except (TypeError, ValueError):
                name, price, change = index_name, None, None
                quote_status = "empty"
            # P1-A 防御：报价也必须是有限数，NaN/Infinity 不能进 JSON。
            if price is not None and not math.isfinite(price):
                price = None
            if change is not None and not math.isfinite(change):
                change = None
            # 价格 <= 0（停牌/空字段）不是可用报价：保留 None，绝不写 0。
            if price is None or price <= 0:
                index_price = None
                index_change = None
                quote_status = "empty"
            else:
                index_name, index_price, index_change = name, price, change
                if len(parts) > 30 and parts[30]:
                    raw_date = _asof_or_unknown(str(parts[30])[:8])
                    date = "" if raw_date == "unknown" else raw_date
        elif quote_status == "success":
            quote_status = "empty"

        flow_status = _provider_status(flow_res)
        flow_data = flow_res.data if (flow_res is not None and flow_res.ok()) else None
        if not isinstance(flow_data, dict):
            # 资金源失败/为空：不拿报价伪造 0 亿合计。
            attempt.update(flow=flow_status, quote=quote_status,
                           flow_usable=False, quote_usable=index_price is not None)
            return None
        total = flow_data.get("total")
        if not isinstance(total, dict):
            # 一个可用金额都没有（例如全部缺 f62/f66/f72）：同样不造 0。
            attempt.update(flow=flow_status, quote=quote_status,
                           flow_usable=False, quote_usable=index_price is not None)
            return None

        attempt.update(flow=flow_status, quote=quote_status,
                       flow_usable=True, quote_usable=index_price is not None)

        flow_asof = _asof_or_unknown(getattr(flow_res, "asof", ""))

        def _num(v):
            """金额必须是有限实数；NaN/Infinity/bool 一律 None，绝不进 JSON。"""
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return None
            number = float(v)
            if not math.isfinite(number):
                return None
            return round(number, 2)

        main_force = _num(total.get("main_force"))
        super_large = _num(total.get("super_large"))
        large_order = _num(total.get("large_order"))
        if main_force is None or super_large is None or large_order is None:
            # 兜底：Provider 已拒绝非法金额；这里再确认一次，绝不返回 NaN/Infinity。
            attempt.update(flow_usable=False)
            return None

        return {
            # 字段口径版本：2 = 中单/小单取 f78/f84、金额一律 元→亿。
            # 旧缓存（v1）里的中单/小单是百分比被当成亿，读到就丢弃重取。
            "_flow_fields_v": 2,
            "_flow_available": True,
            "_flow_partial": bool(flow_data.get("partial")),
            "main_force": main_force,
            "super_large": super_large,
            "large_order": large_order,
            "middle_order": _num(total.get("middle_order")),
            "small_order": _num(total.get("small_order")),
            # 旧字段：腾讯报价日期。保留兼容，但不能当作资金业务日期。
            "date": date,
            "date_source": "tencent_quote" if date else "unknown",
            # 资金数据自己的业务日期：东财没给就是 unknown（P1-B）。
            "flow_asof": flow_asof,
            "index_name": index_name,
            "index_price": index_price,
            "index_change": index_change,
            # S2-A/B：口径事实随数据一起返回（不是请求状态）
            "configured_indices": list(flow_data.get("configured_indices") or []),
            "configured_names": list(flow_data.get("configured_names") or []),
            # 逐指数明细：元数据 rows 以它为准（dict 型数据不能再用 len()）
            "indices": list(flow_data.get("indices") or []),
            "configured_index_coverage": flow_data.get("configured_index_coverage") or "unknown",
            "full_market_coverage": "unknown",
            "missing_indices": list(flow_data.get("missing") or []),
            "missing_amount_indices": list(flow_data.get("missing_amounts") or []),
            "duplicates": int(flow_data.get("duplicates") or 0),
            "unexpected_indices": list(flow_data.get("unexpected") or []),
        }

    key = _cache_keys.build("market_flow")
    out = _cached_get(key, _fetch, validate_fn=_has_valid_data,
                      trace=trace, meta_fn=_market_flow_meta)
    # 旧口径缓存（v1）自愈：里面的中单/小单是错的，不能继续展示，重取一次覆盖。
    if isinstance(out, dict) and out.get("_flow_fields_v") != 2:
        out = _cached_get(key, _fetch, validate_fn=_has_valid_data,
                          trace=trace, meta_fn=_market_flow_meta, force=True)
    # P1-A：文件回退路径不经过 validate_fn；旧缓存里的 NaN/Infinity 不能借此
    # 绕过有限性校验。这里对最终结果再验一次，无效就当没有数据。
    if isinstance(out, dict) and not _has_valid_data(out):
        if trace is not None:
            trace["cache_rejected"] = "invalid_fallback"
        out = None

    # ---- 请求级 Provider 状态（绝不落盘）----
    served = (trace or {}).get("served") or "none"
    ran_here = attempt.get("thread") == threading.get_ident()
    if ran_here:
        providers = {
            "flow": {"name": "eastmoney_flow", "status": attempt.get("flow", "failed"),
                     "usable": bool(attempt.get("flow_usable"))},
            "quote": {"name": "tencent_quote", "status": attempt.get("quote", "failed"),
                      "usable": bool(attempt.get("quote_usable"))},
            "served_from": served,
        }
    else:
        providers = {
            "flow": {"name": "eastmoney_flow", "status": "not_attempted", "usable": None},
            "quote": {"name": "tencent_quote", "status": "not_attempted", "usable": None},
            "served_from": served,
        }
    if trace is not None:
        trace["providers"] = providers

    if isinstance(out, dict):
        out = dict(out)                       # 注入只改本次返回值，不写回缓存
        out["_providers"] = providers
    return out


# ==============================================================
#  2. 板块热力图（固定板块 + 模拟涨跌）
# ==============================================================

def _num(v, default=0.0):
    """东财接口的缺值用 "-" / None / "" 表示，统一转 float。

    2026-11：get_sector_valuation 原来对整个 diff 循环套一个 try，
    只要有一行 f23（市净率）返回 "-"，float("-") 就抛异常，
    整批 60 个板块直接掉进模拟兜底——模拟一关就变成整页 500。
    现在逐字段安全转换，一行坏值只影响那一行。
    """
    if v is None or v == "" or v == "-" or v == "--":
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


SECTOR_FLOW_TTL = 60          # 板块资金流：分钟级变量，5 页抓取成本高，60s 足够
SECTOR_VALUATION_TTL = 300    # 板块估值：PE/PB 是日频基本面，5 分钟粒度已过剩

# 旧缓存一次性安全刷新：key -> 上次尝试时刻（进程内；重启后再试一次是期望行为）
_LEGACY_MIGRATION_AT = {}


def _sector_meta_from(res, value, ts, cache_key, mode):
    """把 ProviderResult 的三维度固化成可持久化的旁路元数据（S3-3B）。

    这里只记录**这次抓取的事实**（是否成功、行数 vs total、哪些页失败、
    哪些字段缺失、上游有没有给时间）。不记录"这次请求从哪读的"——
    那是 data_meta(served_from=...) 在读取时补的，属于请求维度，不落盘。
    """
    rows = len(value) if isinstance(value, (list, dict)) else None
    is_mock = isinstance(value, list) and any(
        isinstance(r, dict) and r.get("is_mock") for r in value)
    meta = {
        "schema": _META_SCHEMA,
        "cache_key": cache_key,
        "mode": mode,
        "source": (res.source if res is not None else "") or "eastmoney_sector",
        "fetch_status": "not_attempted",
        "completeness": "unknown",
        "rows": rows,
        "total": None,
        "missing_pages": [],
        "missing": [],
        "notes": [],
        "duplicates": 0,
        "fetched_at": float(ts),
        "asof": "",
        "asof_source": "unknown",
        "is_mock": bool(is_mock),
        "data_hash": _fingerprint(value),
        "written_at": time.time(),
    }
    if is_mock or res is None:
        # 模拟数据永远不标 success/complete：它只是界面演示，不是上游事实
        meta["notes"] = ["mock_fallback"] if is_mock else ["no_provider_result"]
        return meta

    extra = res.extra or {}
    dims = res.dimensions()
    completeness = extra.get("completeness") or dims.get("completeness") or "unknown"
    total = extra.get("total")
    if completeness == "complete" and (total is None or rows != total):
        # 防御：自称完整但行数对不上 total → 降级，绝不冒充完整
        completeness = "partial" if total is not None else "unknown"
    meta.update({
        "fetch_status": dims.get("fetch_status") or "unknown",
        "completeness": completeness,
        "total": total,
        "missing_pages": list(extra.get("missing_pages") or []),
        "missing": [str(m) for m in (extra.get("missing") or [])],
        "notes": [str(n) for n in (extra.get("notes") or [])],
        "duplicates": int(extra.get("duplicates") or 0),
        "asof": res.asof or "",
        "asof_source": "provider" if res.asof else "unknown",
    })
    return meta


def _needs_legacy_migration(cache_key):
    """旧缓存（无旁路元数据 / 元数据与数据对不上）是否需要一次性安全刷新。

    不用 `len(data) < N` 这种通用阈值 —— 合法的 5 行测试数据不能被当成坏缓存删掉。
    判据只有一条：**有没有与当前数据哈希绑定的可信元数据**。
    刷新失败时调用方仍会退回旧数据，只是如实标 unknown/stale（见 data_meta）。
    """
    data, fetched_at = _cache_payload(cache_key)
    if data is None:
        return False
    # r1：与 data_meta 用**同一套**可信性规则（schema + hash + fetched_at），
    # 不能只比 hash —— 否则 schema 不对/时间对不上的旧元数据会让迁移永远不触发。
    if _meta_trust(_meta_record(cache_key), data, fetched_at) == "ok":
        return False                      # 元数据可信且绑定当前数据 → 不需要迁移
    last = _LEGACY_MIGRATION_AT.get(cache_key)
    if last is not None and (time.time() - last) < LEGACY_MIGRATION_INTERVAL:
        return False                      # 冷却中：避免每个请求都打一遍 5 页上游
    return True


def _sector_provider_result(mode):
    """调用板块 Provider（registry 里已注册）；结果只作为本次请求的局部返回值。"""
    return _providers.call("eastmoney_sector", mode=mode)


def _validate_sectors(data):
    if not data or not isinstance(data, list):
        return False
    # 至少有一条数据有非零的 change 或 flow
    for s in data:
        if not isinstance(s, dict):
            continue
        if abs(s.get("change") or 0) > 0.01 or abs(s.get("flow") or 0) > 0.01:
            return True
    return False


def _has_mock_rows(value):
    """递归识别旧 mock 标记；只用于拒绝旧缓存/旧元数据，不生成任何数据。"""
    if isinstance(value, list):
        return any(isinstance(row, dict) and row.get("is_mock") for row in value)
    if isinstance(value, dict):
        if value.get("is_mock"):
            return True
        return any(_has_mock_rows(v) for v in value.values() if isinstance(v, (list, dict)))
    return False


# 旧 mock 缓存恢复协调：只记录“谁在刷新/上次刷新何时/刷新出的数据”，
# 不共享 ProviderResult，也不把一次请求的 fetch_status 冒充给另一请求。
_MOCK_REPAIR_LOCK = threading.Lock()
_MOCK_REPAIR_INFLIGHT = {}          # cache_key -> threading.Event
_MOCK_REPAIR_LAST = {}              # cache_key -> 上次强制刷新完成时刻
_MOCK_REPAIR_RESULT = {}            # cache_key -> 刷新出的真实数据（仅数据）
_MOCK_REPAIR_COOLDOWN = 30.0        # 失败后 30s 内不重复打上游
_MOCK_REPAIR_WAIT = 10.0


def _memory_verified_real(cache_key):
    """只有“成功抓取写入 + 内容未被替换 + 无 Mock 标记”的内存才可用于跳过文件 Mock。"""
    mem = _IN_MEMORY_CACHE.get(cache_key)
    if not isinstance(mem, dict) or mem.get("verified") is not True:
        return False
    value = mem.get("data")
    if value is None or _has_mock_rows(value):
        return False
    return mem.get("verified_hash") == _fingerprint(value)


def _sector_file_mock_reason(cache_key):
    """文件层为什么被判为 Mock："" / "rows"（行内标记）/ "meta"（可信元数据）。

    r2：调用方必须保留触发原因。元数据声明 Mock、而行数据没有 `is_mock` 的
    旧 v1 缓存，恢复失败时**不能**让 `_cached_get` 的 file_fallback 把旧文件
    当真实数据返回 —— 只检查行级标记会漏掉这种情况。
    """
    try:
        value, fetched_at = _cache_payload(cache_key)
    except Exception:
        return ""
    if _has_mock_rows(value):
        return "rows"
    record = _meta_record(cache_key)
    if isinstance(record, dict) and record.get("is_mock"):
        if _meta_trust(record, value, fetched_at) == "ok":
            return "meta"
    return ""


def _sector_file_meta_mock(cache_key):
    """只检查文件数据/可信元数据，供内存已验证真实时做局部判断。"""
    return bool(_sector_file_mock_reason(cache_key))


def _serve_verified_memory(cache_key, trace=None, stale=False, attempted_failed=False,
                           attempted_empty=False):
    """文件仍旧 Mock、但内存已有可验证真实数据时，按内存返回，不再打上游。"""
    mem = _IN_MEMORY_CACHE[cache_key]
    value = mem["data"]
    if isinstance(value, dict):
        value = dict(value)
        ts = mem.get("time")
        value["_asof"] = ts
        value["_asof_known"] = ts is not None
        value["_age_sec"] = round(time.time() - ts, 1) if ts else None
        value["_stale"] = bool(stale)
        value["_stale_reason"] = "内存真实数据已超过 TTL" if stale else ""
        value["_market_status"] = _market_status()[0]
        value["_source"] = "eastmoney_sector"
    if trace is not None:
        trace["served"] = "memory"
        trace["version"] = mem.get("time")
        trace["verified_memory"] = True
        if attempted_failed:
            trace["fetch_failed"] = True       # 本请求确实尝试过上游且失败
        elif attempted_empty:
            trace["fetch_empty"] = True        # 上游正常返回空，不是网络失败
        else:
            trace["fetch_not_attempted"] = True  # 本次请求没有调用 Provider
        if stale:
            trace["stale"] = True
    return value


def _sector_memory_mock_reason(cache_key):
    """内存层 Mock 判定（只看内存，不替文件层做决定）。

    r3：memory 与 file 必须分开判定。内存有行级 Mock 不等于文件层也是 Mock；
    文件回退必须服从文件层自己的检查结果。
    """
    mem = _IN_MEMORY_CACHE.get(cache_key)
    if isinstance(mem, dict) and _has_mock_rows(mem.get("data")):
        return "memory_rows"
    return ""


def _sector_cache_mock_reason(cache_key):
    """读时守卫：内存、文件数据、可信旁路元数据任一声明 Mock 即视为污染。

    返回触发原因（"" = 未污染）：
      memory_rows  内存条目自带行级 Mock
      rows         文件行数据带 Mock 标记
      meta         文件旁路元数据可信地声明 is_mock=True（行数据可能没有标记）

    例外：内存已持有“成功 Provider 写入且 hash 未被替换”的真实数据时，
    文件里的旧 Mock 不能反过来屏蔽这份真实数据；此时返回 ""，
    由 _sector_cached_get 走 _serve_verified_memory，绝不再读文件 Mock。

    注意（r3）：本函数只用于“是否需要进入恢复”。**文件是否允许回退**必须
    另读 `_sector_file_mock_reason()`，不能拿这里的返回值当文件层状态。
    """
    memory_reason = _sector_memory_mock_reason(cache_key)
    if memory_reason:
        return memory_reason
    if _memory_verified_real(cache_key):
        return ""
    return _sector_file_mock_reason(cache_key)


def _sector_cache_looks_mock(cache_key):
    """兼容旧调用：只要任一层声明 Mock 就返回 True。"""
    return bool(_sector_cache_mock_reason(cache_key))



def _sector_cached_get(cache_key, mode, ttl, trace=None):
    """板块两个接口共用的取数路径：Provider → 缓存 → 旁路元数据 → 旧缓存迁移。

    - `meta_fn` 让 metadata 与数据同一次落盘（partial 不会在缓存里变成 complete）
    - 旧缓存（无可信元数据）先做**一次**安全刷新；刷新失败仍返回旧数据，
      由 data_meta() 如实标 unknown/stale（绝不冒充完整）
    - S3-6：旧版 Mock 缓存读时拒绝；同一 key 的并发恢复只允许一个请求真正打上游，
      其余请求等待协调结果，失败则直接返回 None（不重复刷、不把旧 Mock 当数据）。
    """
    captured = {}

    def _fetch():
        res = _sector_provider_result(mode)
        captured["res"] = res
        if res.status in ("failed", "empty") or not res.data:
            return None
        return res.data

    def _meta(value, ts):
        return _sector_meta_from(captured.get("res"), value, ts, cache_key, mode)

    def _finish(out):
        """Provider 内部把异常转成 failed 状态，不会往上抛 ——
        所以"这次到底成没成"要从 ProviderResult 回填到 trace，供 Headers 使用。

        r4：即使 out 是旧文件 Mock（非 None），也必须记录本次真实的 failed/empty；
        否则 _reject_mock 会把 leader 误标成 not_attempted。
        """
        if trace is not None:
            res = captured.get("res")
            if res is not None:
                if res.status == "failed":
                    trace["fetch_failed"] = True
                elif res.status == "empty":
                    trace["fetch_empty"] = True
            # 本请求只读内存/文件，没有独立调用 Provider。
            if (out is not None and not trace.get("fetch_failed")
                    and not trace.get("fetch_empty")
                    and trace.get("served") in ("memory", "stale", "file")):
                trace["fetch_not_attempted"] = True
        return out

    def _force_refresh(allow_file_fallback=True):
        return _finish(_cached_get(cache_key, _fetch, validate_fn=_validate_sectors,
                                   source="eastmoney_sector", ttl=ttl, force=True,
                                   trace=trace, meta_fn=_meta,
                                   allow_file_fallback=allow_file_fallback))

    def _reject_mock():
        if trace is not None:
            trace["mock_rejected"] = True
            trace["served"] = "none"
            # 只有确实没有调用上游时才记 not_attempted；leader 的 failed/empty 已由
            # _finish 记录，不能被“拒绝 Mock”覆盖。
            if not trace.get("fetch_failed") and not trace.get("fetch_empty"):
                trace["fetch_not_attempted"] = True
        return None

    def _repair_mock(allow_stale_fallback=False, trigger="", file_mock_reason=""):
        """返回真实数据或 None；同一 key 同时最多一个 leader 打上游。

        allow_stale_fallback：过期已验证内存场景。失败/冷却时返回旧真实内存
        （trace.stale=True），而不是返回 None，也绝不返回旧文件 Mock。

        trigger：本次进入恢复的触发原因，仅用于诊断。

        file_mock_reason（r3）：文件层**独立**判定结果（"" / "rows" / "meta"）。
        文件回退只服从它：`meta`/`rows` 表示文件层本身是 Mock，本次恢复必须
        `allow_file_fallback=False`；只有内存 Mock 时它仍为 ""，合法真实文件
        可以按原有规则安全降级。不得再用 `trigger` 代替文件层状态。
        """
        reject_file = file_mock_reason in ("meta", "rows")
        leader = False
        evt = None
        with _MOCK_REPAIR_LOCK:
            last = _MOCK_REPAIR_LAST.get(cache_key, 0.0)
            if time.time() - last < _MOCK_REPAIR_COOLDOWN:
                if allow_stale_fallback and _memory_verified_real(cache_key):
                    return _serve_verified_memory(cache_key, trace, stale=True)
                return _reject_mock()
            evt = _MOCK_REPAIR_INFLIGHT.get(cache_key)
            if evt is None:
                evt = threading.Event()
                _MOCK_REPAIR_INFLIGHT[cache_key] = evt
                _MOCK_REPAIR_RESULT.pop(cache_key, None)
                leader = True
        if not leader:
            evt.wait(_MOCK_REPAIR_WAIT)
            recovered = _MOCK_REPAIR_RESULT.get(cache_key)
            if recovered is not None and not _has_mock_rows(recovered):
                if trace is not None:
                    trace["served"] = "memory"
                    trace["fetch_not_attempted"] = True   # follower 本身没有调 Provider
                return recovered
            if allow_stale_fallback and _memory_verified_real(cache_key):
                return _serve_verified_memory(cache_key, trace, stale=True)
            return _reject_mock()
        try:
            try:
                out = _force_refresh(allow_file_fallback=not reject_file)
            except Exception:
                out = None          # 恢复失败只拒绝本批，不让异常穿透成 500
            if out is None or _has_mock_rows(out):
                out = None
            with _MOCK_REPAIR_LOCK:
                _MOCK_REPAIR_LAST[cache_key] = time.time()
                if out is not None:
                    _MOCK_REPAIR_RESULT[cache_key] = out
            if out is not None:
                return out
            if allow_stale_fallback and _memory_verified_real(cache_key):
                if trace is not None and trace.get("fetch_empty"):
                    return _serve_verified_memory(cache_key, trace, stale=True,
                                                  attempted_empty=True)
                return _serve_verified_memory(cache_key, trace, stale=True,
                                               attempted_failed=True)
            return _reject_mock()
        finally:
            with _MOCK_REPAIR_LOCK:
                _MOCK_REPAIR_INFLIGHT.pop(cache_key, None)
                evt.set()

    file_mock_reason = _sector_file_mock_reason(cache_key)
    if _memory_verified_real(cache_key) and file_mock_reason:
        # 合法真实内存优先于旧文件 Mock；但仍必须遵守缓存 TTL。
        mem = _IN_MEMORY_CACHE[cache_key]
        ttl_eff = ttl or _IN_MEMORY_TTL
        age = max(0.0, time.time() - (mem.get("time") or 0))
        fresh = age < ttl_eff
        trading = _market_status()[1]
        if fresh or not trading:
            # TTL 内/休市：直接返回已验证内存，不读文件 Mock、不打上游。
            return _serve_verified_memory(cache_key, trace, stale=not fresh)
        # 交易中且过期：进入受控刷新，单键只允许一个 leader 打上游；
        # 失败/冷却时返回旧真实内存并标 stale，绝不返回旧 Mock。
        return _repair_mock(allow_stale_fallback=True, trigger=file_mock_reason,
                            file_mock_reason=file_mock_reason)

    memory_mock_reason = _sector_memory_mock_reason(cache_key)
    if memory_mock_reason or file_mock_reason:
        return _repair_mock(trigger=memory_mock_reason or file_mock_reason,
                            file_mock_reason=file_mock_reason)

    if _needs_legacy_migration(cache_key):
        _LEGACY_MIGRATION_AT[cache_key] = time.time()
        try:
            out = _finish(_cached_get(cache_key, _fetch, validate_fn=_validate_sectors,
                                      source="eastmoney_sector", ttl=ttl, force=True,
                                      trace=trace, meta_fn=_meta))
            if out is not None and _has_mock_rows(out):
                return _repair_mock(trigger="rows", file_mock_reason="rows")
            return out
        except Exception:
            # 一次性安全刷新失败：继续走正常路径（有旧缓存就返回旧缓存）
            if trace is not None:
                trace.pop("served", None)
            if captured.get("res") is None:
                captured.clear()
    out = _finish(_cached_get(cache_key, _fetch, validate_fn=_validate_sectors,
                              source="eastmoney_sector", ttl=ttl,
                              trace=trace, meta_fn=_meta))
    if out is not None and _has_mock_rows(out):
        return _repair_mock(trigger="rows", file_mock_reason="rows")
    return out


def get_sector_flow(trace=None):
    """行业板块资金流（全量 496：pz=100 × 5 页，按 f12 去重；60s 缓存）。

    与迁移前的区别：
      - 不再只取第 1 页 60 条（TD-17）；
      - 缺失字段给 None，不再用 0 顶替（TD-16 同源）；
      - 单页失败 → Provider 返回 partial + missing_pages，此处保留已抓到的行，
        不会把"部分成功"伪装成完整成功（异常/全失败才降级到 Mock 或 None）。

    S3-3B（旧 60 行缓存根治）：
      升级前写入的 `sector_flow` 缓存只有 60 行且没有旁路元数据。这里**不用行数阈值**
      判断好坏，只看有没有与数据哈希绑定的可信元数据：
        - 有元数据且 rows == total → complete；rows < total → partial；
        - 没有元数据 → unknown，并触发一次安全刷新（冷却 30 分钟）；
        - 刷新失败仍返回旧数据，但元数据保持 unknown/stale，不冒充完整。
      合法的 5 行测试缓存同样不会被删，只会在下一次成功刷新时被真实数据替换。
    """
    return _sector_cached_get(_cache_keys.build("sector_flow"), "flow", SECTOR_FLOW_TTL, trace=trace)


# ==============================================================
#  3. 个股行情（腾讯，最稳定）
# ==============================================================

def cache_meta(cache_key):
    """给接口层用的缓存元信息：asof 是格式化字符串，is_stale 按交易/休盘分别判定。

    list 型缓存（板块资金流）没法往数据里塞 _asof，只能从 _LAST_SUCCESS 反查。
    """
    ts = _LAST_SUCCESS.get(cache_key)
    status, trading = _market_status()
    if not ts:
        return {"asof": None, "is_stale": True, "age_sec": None,
                "reason": "没有成功的抓取记录", "market_status": status}
    age = time.time() - ts
    limit = STALE_AFTER_SEC if trading else 3 * 86400
    return {
        "asof": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
        "is_stale": age > limit,
        "age_sec": round(age, 1),
        "reason": "" if age <= limit else f"缓存已 {age/60:.0f} 分钟未更新",
        "market_status": status,
    }


# 盘中同一证券 30 秒内只打一次上游（Q5=A：盘中 30s TTL，休市走文件缓存）
QUOTE_CACHE_TTL = 30

# 每只证券最近一次**真实抓取**的结果（与"这次返回的数据来自哪里"是两件事）
_QUOTE_ATTEMPT = {}

# 每只证券最近一次调用**实际返回的数据来源**：network / memory / memory_stale / file / file_fallback / none
_QUOTE_SERVED = {}


def _note_quote_attempt(stock_code, ok, reason=""):
    # 防御：这个字典按证券代码累积，且没有过期概念。正常页面只会涉及几十只，
    # 但万一被脚本扫全市场，这里不能无限长——超过 1024 只就整体清空（只影响可观测性）。
    if len(_QUOTE_ATTEMPT) > 1024:
        _QUOTE_ATTEMPT.clear()
        _QUOTE_SERVED.clear()
    _QUOTE_ATTEMPT[stock_code] = {"ok": bool(ok), "ts": time.time(), "reason": reason}


def _served_from_trace(trace):
    """读取 _cached_get 记录的实际来源；内部用词 stale → 对外 memory_stale。"""
    where = (trace or {}).get("served") or "none"
    return "memory_stale" if where == "stale" else where


def quote_cache_meta(stock_code):
    """行情的新鲜度、来源与失败状态（不改 /api/stock-quote 的 18 字段契约）。

    刻意把两个概念分开，避免"上次抓取成功"被当成"这次仍是实时"：
      - served_from       本次返回的数据来自哪一层：
                          network（本次真抓）/ memory（T+30s 内命中内存）/
                          memory_stale（TTL 过期，SWR 先给旧值）/ file（休市读盘）/
                          file_fallback（抓取失败后退回文件缓存）/ none（无数据）
      - last_fetch_status 最近一次真实抓取的结果：ok / failed / none
      - status            对外三态：live（本次真抓）/ cached（任何缓存来源）/ unavailable（无数据）
    """
    key = _cache_keys.build("quote", code=stock_code)
    meta = cache_meta(key)
    served = _QUOTE_SERVED.get(stock_code)
    attempt = _QUOTE_ATTEMPT.get(stock_code)
    served_from = served["from"] if served else "none"
    last_status = "none" if attempt is None else ("ok" if attempt["ok"] else "failed")

    if served_from == "network":
        status = "live"
    elif served_from in ("memory", "memory_stale", "file", "file_fallback"):
        status = "cached"
    else:
        # 本次没有返回任何数据：历史 _LAST_SUCCESS（asof）不能证明"现在有缓存可用"
        status = "unavailable" if last_status == "failed" else "unknown"
    reason = ""
    if last_status == "failed" and attempt:
        reason = attempt["reason"]
    meta.update({
        "status": status,
        "served_from": served_from,
        "last_fetch_status": last_status,
        "reason": reason or meta["reason"],
    })
    return meta


def get_stock_quote(stock_code) -> dict | None:
    """个股实时行情（对外仍是 18 个字段，API 契约不变）

    S3-1 两点变化：
      1. 解析从本函数搬到 TencentQuoteProvider.parse_quote()（业务有效性判断仍留在这里）；
      2. 盘中 30 秒缓存（Q5=A）：同一证券 30 秒内连续请求只打一次上游；
         休市直接用文件缓存（定格快照），不冒充实时；缓存命中不刷新 fetched_at。

    返回的 18 个字段里不带任何元数据 —— 需要"这是不是缓存/多旧"时用 quote_cache_meta()，
    避免为了内部可观测性去改动前端 API 契约。
    """
    key = _cache_keys.build("quote", code=stock_code)
    provider = _providers.get("tencent_quote")
    trace: dict = {}                        # _cached_get 写入本次真实来源

    def _fetch():
        parts = _tencent_quote(stock_code)
        if not parts:
            _note_quote_attempt(stock_code, False, "上游无数据")
            return None
        try:
            quote = provider.parse_quote(parts, stock_code)
        except Exception as e:                      # 截断/字段不合法 → 不可用，不缓存
            _note_quote_attempt(stock_code, False, f"{type(e).__name__}: {str(e)[:120]}")
            return None
        # 价格缺失/为 0 不是"有效行情"：宁可接口失败，也别让页面显示 0.00 元
        if quote.get("price") is None or quote["price"] <= 0:
            _note_quote_attempt(stock_code, False, "价格无效（空或 <=0）")
            return None
        _note_quote_attempt(stock_code, True)
        return quote

    data = _cached_get(key, _fetch, source="tencent_quote", ttl=QUOTE_CACHE_TTL, trace=trace)
    _QUOTE_SERVED[stock_code] = {"from": _served_from_trace(trace), "ts": time.time()}

    if not isinstance(data, dict) or not data:
        return None
    # 只投影 18 个契约字段：_asof/_stale/_market_status 等缓存标注不外泄；
    # 空值保持 None（"源没给"≠0），不在这里二次补零
    return {f: data.get(f) for f in provider.QUOTE_FIELDS}


# ==============================================================
#  4. 个股资金流向（东方财富 fflow/daykline 真实数据）
#  2026-11 改造：原实现用 random.seed 按成交额编造一条"看起来像"的曲线，
#  接口又不带任何 mock 标记，等于把模拟数据当真实数据展示。现改为真实逐日资金流。
# ==============================================================

def _fflow_secid(stock_code):
    """东财 secid（兼容保留）：规则已统一到 normalizers.secid()。

    老测试仍在锁这个函数的输出，所以保留薄委托而不是删掉；
    真正的市场判断（含 000001 指数/个股歧义、未知代码报错）在 normalizers.secid()。
    """
    from services.data.normalizers import secid
    return secid(stock_code, "stock")


def get_stock_money_flow(stock_code, days=20):
    """个股近 days 个交易日资金流向（东方财富 fflow/daykline，单位：亿元）

    字段对应（东财返回，单位元）：
      f51 日期 / f52 主力净额 / f53 小单 / f54 中单 / f55 大单 / f56 超大单
    主力 = 大单 + 超大单（已对 13 只自选股逐日核对一致）
    返回 {dates, flows:{super_large,large,middle,small}, unit, is_mock}
    接口失败返回 None → 路由显示“暂无数据”，不再随机兜底

    S3-7A（P0-A）：缓存键带天数 —— `stockflow_hist_{code}_d{days}`。
    5 天与 20 天在内存/SWR/single-flight/文件/休市/force 各层都是两个独立条目，
    旧未 scoped 键 `stockflow_hist_{code}` 保留但不读取（参数未知，不猜口径）。
    """
    key = _cache_keys.build("stockflow_hist", code=stock_code, days=days)
    days = int(days)
    captured = {}

    def fetch():
        # 请求与解析都在 Provider（services/data/providers/eastmoney_flow.py）：
        # klines 列序固定（不跟随 fields2）、元→亿、只取最近 days 行；失败返回 None，不补零不编日期。
        result = _providers.call("eastmoney_flow", mode="history",
                                 code=stock_code, days=days)
        captured["res"] = result
        return result.data if result.ok() else None

    def _meta(value, ts):
        """v2 旁路元数据：只记录这次抓取的事实，不写请求级 fetch_status。"""
        res = captured.get("res")
        dates = value.get("dates") if isinstance(value, dict) else None
        rows = len(dates) if isinstance(dates, list) else None
        completeness = "unknown"
        if rows is not None:
            completeness = "complete" if rows >= days else "partial"
        asof, asof_source = "", "unknown"
        if res is not None and getattr(res, "asof", ""):
            asof, asof_source = str(res.asof), "provider"
        elif isinstance(dates, list) and dates:
            asof, asof_source = str(dates[-1]), "derived"
        return {
            "schema": _META_SCHEMA,
            "cache_key": key,
            "source": ((res.source if res is not None else "") or "eastmoney_flow"),
            "completeness": completeness,
            "rows": rows,
            "total": days,
            "missing": [],
            "missing_pages": [],
            "notes": [] if res is not None else ["no_provider_result"],
            "duplicates": 0,
            "fetched_at": float(ts),
            "asof": asof,
            "asof_source": asof_source,
            "is_mock": bool(isinstance(value, dict) and value.get("is_mock")),
        }

    return _cached_get(key, fetch,
                       validate_fn=lambda x: bool(x and x.get("dates")),
                       source="eastmoney", ttl=300, meta_fn=_meta)


# ==============================================================
#  4b. 个股当日资金净流向 + 占比（东方财富真实数据）
# ==============================================================

def get_stock_real_money_flow(stock_code):
    """个股当日资金净流向及占比（东方财富真实数据）
    返回：{main_force, super_large, large, middle, small} 均为亿元
          {main_force_pct, super_large_pct, large_pct, middle_pct, small_pct} 均为 %
    其中 large_pct 即 大单净量（大单净流入占成交额比例）
    """
    # 成交额（腾讯）仍是占比的分母：本函数口径 = 资金净额 / 成交额
    quote = get_stock_quote(stock_code)
    if not quote:
        return None
    # 成交额缺失 ≠ 0：没有分母就不给比例（None），不再用 max(..., 0.01) 造一个有效百分比。
    # 完整的"停牌 0 成交额"口径统一留给 S3-2，这里只保证空值不冒充 0。
    turnover_yi = quote.get("turnover")

    result = _providers.call("eastmoney_flow", mode="today", code=stock_code)
    if not result.ok():
        return None
    amounts = result.data["amounts_yuan"]      # 单位：元（Provider 不做四舍五入，避免占比失真）

    def yi(v):
        return round(v / 1e8, 2)

    # 分母 = **真实成交额**（亿元）。S3-2：删除 `max(turnover, 0.01)` 的下限钳制。
    #   None / 非数值 / NaN / <=0  → 占比不可计算 → None（页面显示 --）
    #   有效成交额（>0）           → 直接做分母，不抬高也不压低
    #   真实资金净额 0 且分母有效  → 0.0（真实零，不是 None）
    def valid_turnover(t):
        if isinstance(t, bool) or not isinstance(t, (int, float)):
            return None
        if not math.isfinite(t) or t <= 0:
            return None
        return float(t)

    denominator = valid_turnover(turnover_yi)

    def pct(v):
        if denominator is None:
            return None
        return round(v / (denominator * 1e8) * 100, 2)

    return {
        "main_force": yi(amounts["main_force"]),
        "super_large": yi(amounts["super_large"]),
        "large": yi(amounts["large"]),
        "middle": yi(amounts["middle"]),
        "small": yi(amounts["small"]),
        "main_force_pct": pct(amounts["main_force"]),
        "super_large_pct": pct(amounts["super_large"]),
        "large_pct": pct(amounts["large"]),       # 大单净量
        "middle_pct": pct(amounts["middle"]),
        "small_pct": pct(amounts["small"]),
    }


# ==============================================================
#  5. 估值数据（腾讯真实PE + 行业对比）
# ==============================================================

# 行业平均PE对照表（仅作 get_industry_pe 失败时的降级兜底）
INDUSTRY_PE_MAP = {
    "600519": 35, "000858": 30,  # 白酒
    "300750": 40, "002594": 45,  # 新能源
    "600036": 7, "601398": 6, "601166": 5,  # 银行
    "601318": 12, "601628": 15,  # 保险
    "000333": 15, "000651": 12,  # 家电
    "600276": 40, "300760": 45,  # 医药
    "600900": 22,  # 电力
    "300059": 35,  # 券商/金融
    "600887": 25, "600882": 20,  # 食品
    "002415": 25, "000063": 30,  # 通信
}


# ---- S3-4A r3/r4：F10 财报缓存的数值真实性与分层安全 ---------------------
# Provider 只保证"这次网络抓到的"是有限值。历史 _data_cache.json 或进程内缓存里的
# 旧条目不会再经过 normalize()：一份 eps=inf 的旧财报照样会被读出来，估值侧就会得到
# available=True、内在价值 inf、偏离度 nan，严格 JSON 序列化直接抛错。
#
# r4 修正两个边界（GPT 复审）：
#   1. 内存坏 ≠ 文件坏。旧实现"发现坏值就两层全删"，会把一份合法文件缓存一起误删。
#      现在按层判定：哪一层坏了删哪一层，另一层不动。
#   2. 过期内存坏值不能既被当 SWR 旧数据启动后台刷新、又被同步强制重抓。
#      现在进 _cached_get 之前先把明显非法的内存条目摘掉，同一轮只有一次恢复请求。
_F10_NUMERIC_FIELDS = ("eps", "bps", "revenue", "revenue_yoy",
                       "net_profit", "profit_yoy", "roe")
_FIN_LAST_DIAG = {}     # code -> 最近一次 F10 取数状态（仅供排查/S3-4B 设计参考）


def _fin_values_finite(fin):
    """财报数值有效性：None 或有限数值才算有效；bool / str / NaN / inf 一律无效。

    只读不写：不把坏值改成 0，也不删字段 —— 无效就是无效，交给调用方 reject。
    """
    if not isinstance(fin, dict):
        return False
    for field in _F10_NUMERIC_FIELDS:
        value = fin.get(field)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        if isinstance(value, float) and not math.isfinite(value):
            return False
    return True


def _fin_memory_invalid(stock_code):
    """内存里那条 F10 是否存在且非法（不存在 → False，不构成问题）。"""
    key = _cache_keys.build("fin", code=stock_code)
    entry = _IN_MEMORY_CACHE.get(key)
    if not isinstance(entry, dict):
        return False
    return not _fin_values_finite(entry.get("data"))


def _drop_fin_memory(stock_code):
    """只淘汰内存条目（含它自己的 _LAST_SUCCESS 时间）。文件缓存一个字不动。"""
    key = _cache_keys.build("fin", code=stock_code)
    with _CACHE_LOCK:
        had = _IN_MEMORY_CACHE.pop(key, None) is not None
        _LAST_SUCCESS.pop(key, None)
    return had


def _drop_fin_file(stock_code, expected_hash=None, expected_fetched_at=None):
    """只淘汰 _data_cache.json 里的 fin_{code}（及其旁路元数据）。内存不动。

    S3-7A r2：删除必须走 `_cache_delete_key()` 统一事务 —— 线程锁 + flock、
    锁内重新加载、只删除与调用方验证过的那一份相同的条目。另一进程已经写入
    的新财报（hash/时间不同）必须保留。返回是否真的删除并写盘成功。
    """
    return _cache_delete_key(_cache_keys.build("fin", code=stock_code), expected_hash,
                             expected_fetched_at)


def _fin_memory_snapshot(stock_code):
    """取内存里那条**合法**财报快照：(data, ts)；没有或非法则 (None, None)。

    只读不删，也不改时间 —— 用于"文件缓存坏了、上游又不可达"时的降级回退。
    """
    key = _cache_keys.build("fin", code=stock_code)
    entry = _IN_MEMORY_CACHE.get(key)
    if not isinstance(entry, dict):
        return None, None
    data = entry.get("data")
    if not _fin_values_finite(data):
        return None, None
    return data, entry.get("time")


def _fin_memory_fallback(stock_code, reason):
    """把合法内存快照包装成"降级数据"返回：保留原始抓取时间，显式标 stale。

    明确不是本次网络成功：`_source` 仍写来源，但 `_stale=True` + 文案说明；
    `_asof` 用内存条目自己的时间，绝不刷成 now。
    """
    data, ts = _fin_memory_snapshot(stock_code)
    if data is None:
        return None
    out = dict(data)
    out["_asof"] = ts
    out["_asof_known"] = ts is not None
    out["_age_sec"] = round(time.time() - ts, 1) if ts else None
    out["_stale"] = True
    out["_stale_reason"] = reason
    out["_market_status"] = _market_status()[0]
    out["_source"] = "eastmoney"
    out["_fallback"] = "memory"
    return out


def get_financials_diagnostic(stock_code):
    """最近一次 F10 取数状态（ok / cache_hit / empty / failed / cache_rejected）。

    ⚠️ 只是排查用的模块级最新值，不具备逐请求绑定：并发或连续调用会被后一次覆盖。
    S3-4B 做页面状态时必须按"本次请求的来源与实际返回值"现场生成，不能直接拿这个当状态源。
    """
    return dict(_FIN_LAST_DIAG.get(stock_code) or {})


_FIN_TRACE_LOCAL = threading.local()


def _fin_sync_trace():
    """当前线程正在为哪个请求做同步取数（没有 → None，例如后台 SWR 线程）。"""
    return getattr(_FIN_TRACE_LOCAL, "trace", None)


def _fin_build_status(trace, fin):
    """把一次请求的 trace 翻译成**请求级**财报状态对象（S3-4B）。

    六个事实分开说，不合并：
      fetch_status  本次有没有打上游、结果如何（success/empty/failed/not_attempted）
      served_from   这份数据从哪来（network/memory/file/file_fallback/memory_fallback/none）
      freshness     相对于数据自身抓取时间的新鲜度（fresh/stale/unknown）
      fetched_at    本次返回数据自己的抓取时间（本地时间字符串，绝不等于 report_date）
      report_date   财报报告期（来自上游 REPORT_DATE）
      cache_rejected 本次是否发生过非法缓存淘汰
    另一个 report 字段 reason 是给人和日志看的原因说明。
    """
    served = trace.get("served") or "none"
    attempts = int(trace.get("attempts") or 0)
    provider = trace.get("provider_status")
    provider_reason = trace.get("provider_reason") or ""
    rejected = bool(trace.get("cache_rejected"))

    served_from = {
        "network": "network",
        "memory": "memory", "stale": "memory",
        "file": "file",
        "file_fallback": "file_fallback",
        "memory_fallback": "memory_fallback",
    }.get(served, "none")

    # 1) 本次有没有请求上游
    if served_from == "network":
        fetch_status = "success"
    elif served_from in ("file_fallback", "memory_fallback"):
        # 回退就是回退，不能写 success；但上游到底是 empty 还是 failed 要如实保留
        fetch_status = provider if provider in ("empty", "failed") else "failed"
    elif attempts == 0:
        fetch_status = "not_attempted"   # 纯缓存命中，不继承上一轮失败
    else:
        fetch_status = provider if provider in ("success", "empty", "failed") else "failed"

    if fin is None:
        if provider in ("empty", "failed"):
            fetch_status = provider
        elif attempts == 0:
            fetch_status = "not_attempted"

    asof = fin.get("_asof") if isinstance(fin, dict) else None
    stale_flag = fin.get("_stale") if isinstance(fin, dict) else None

    # 2) 新鲜度
    if served_from == "network":
        freshness = "fresh"
    elif served_from == "memory":
        freshness = "stale" if served == "stale" else "fresh"
    elif served_from == "memory_fallback":
        freshness = "stale"
    elif served_from in ("file", "file_fallback"):
        if asof is None:
            freshness = "unknown"
        elif stale_flag or served_from == "file_fallback":
            freshness = "stale"
        else:
            freshness = "fresh"
    else:
        freshness = "unknown"

    # 3) 原因
    if trace.get("reason"):
        reason = trace["reason"]
    elif served_from == "network":
        reason = "本次抓取成功"
    elif served_from == "memory":
        reason = ("返回内存中的上一轮财报，后台正在刷新" if served == "stale"
                  else "命中内存缓存，本次未请求上游")
    elif served_from == "file":
        reason = "读取本地财报快照（本进程未请求上游）"
    elif served_from == "file_fallback":
        reason = ("本次上游未返回财报记录，回退到文件缓存（历史快照）"
                  if fetch_status == "empty" else "本次抓取失败，回退到文件缓存")
    elif served_from == "memory_fallback":
        reason = ("本次上游未返回财报记录，回退到内存中的财报快照"
                  if fetch_status == "empty" else "本次抓取失败，回退到内存中的财报快照")
    elif fetch_status == "empty":
        reason = "上游正常响应但没有财报记录"
    elif fetch_status == "failed":
        reason = provider_reason or "本次未取得财报"
    else:
        reason = "本次未请求上游，也没有可用财报"

    return {
        "fetch_status": fetch_status,
        "served_from": served_from,
        "freshness": freshness,
        "fetched_at": (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(asof)))
                       if asof else None),
        "report_date": (fin.get("report_date") if isinstance(fin, dict) else None) or None,
        "cache_rejected": rejected,
        "reason": reason,
    }


def _fin_legacy_label(status):
    """旧版排查标签（S3-4A 的 status 字段），只给 _FIN_LAST_DIAG 用。"""
    if status.get("served_from") == "memory_fallback":
        return "memory_fallback"
    fetch = status.get("fetch_status")
    if fetch == "success":
        return "ok" if status.get("served_from") == "network" else "cache_hit"
    if fetch == "empty":
        return "empty"
    if fetch == "failed":
        return "failed"
    if fetch == "not_attempted":
        return "cache_hit" if status.get("served_from") not in ("none",) else "failed"
    return "failed"


def _fin_get_with_cache(stock_code, refresh, trace):
    """真正干活的部分：缓存读取、坏缓存淘汰、有界重抓、合法回退。状态写进 trace。"""
    key = _cache_keys.build("fin", code=stock_code)
    trace.setdefault("attempts", 0)
    trace.setdefault("cache_rejected", False)

    def fetch():
        result = _providers.call("eastmoney_f10", stock_code)
        # 只把状态记给"当前线程正在服务的那个同步请求"。后台 SWR 线程在这里拿不到
        # trace（thread-local 为空），因此它抓到的新财报只会走缓存更新，
        # 绝不会把前台这次响应的 fetch_status 改成 success。
        tl = _fin_sync_trace()
        if tl is not None:
            tl["attempts"] = tl.get("attempts", 0) + 1
            tl["provider_status"] = result.status if not result.ok() else "success"
            tl["provider_reason"] = (result.error or {}).get("message", "") if not result.ok() else ""
        return result.data if result.ok() else None

    def read(force=False):
        sub = {}
        prev = getattr(_FIN_TRACE_LOCAL, "trace", None)
        _FIN_TRACE_LOCAL.trace = trace          # 只在本线程、本次同步读期间有效
        try:
            value = _cached_get(key, fetch, validate_fn=_fin_values_finite,
                                source="eastmoney", ttl=6 * 3600, force=force, trace=sub)
        finally:
            _FIN_TRACE_LOCAL.trace = prev
        trace["served"] = sub.get("served")
        if "served_hash" in sub:
            trace["served_hash"] = sub.get("served_hash")
        if "served_fetched_at" in sub:
            trace["served_fetched_at"] = sub.get("served_fetched_at")
        return value

    if _fin_memory_invalid(stock_code):
        _drop_fin_memory(stock_code)
        trace["cache_rejected"] = True
        trace["cache_reason"] = "内存缓存中的财报含 NaN/Infinity，已淘汰内存条目"

    fin = read(force=refresh)

    if fin is not None and not _fin_values_finite(fin):
        served = trace.get("served")
        if served in ("memory", "stale"):
            _drop_fin_memory(stock_code)
        else:
            _drop_fin_file(stock_code, trace.get("served_hash"),
                           trace.get("served_fetched_at"))
        trace["cache_rejected"] = True
        trace["cache_reason"] = f"缓存中的财报含 NaN/Infinity（来源 {served}），已淘汰该层"
        if served == "file_fallback":
            fb = _fin_memory_fallback(
                stock_code, "本次抓取失败、文件缓存不可用，回退到内存中的财报快照（非本次网络结果）")
            if fb is not None:
                trace["served"] = "memory_fallback"
                trace["reason"] = f"{trace['cache_reason']}；已回退到内存中的合法财报快照"
                return fb
            trace["reason"] = f"{trace['cache_reason']}；本轮上游已失败，不再重试"
            return None
        trace["cache_reason"] = f"{trace['cache_reason']}并重抓一次"
        fin = read(force=True)
        if fin is not None and not _fin_values_finite(fin):
            trace["reason"] = f"{trace['cache_reason']}；重抓后仍含 NaN/Infinity，拒绝返回"
            return None

    if fin is not None:
        if trace.get("cache_reason"):
            trace["reason"] = trace["cache_reason"]
        return fin

    fb = _fin_memory_fallback(
        stock_code, "本次未取得新的财报，回退到内存中的财报快照（非本次网络结果）")
    if fb is not None:
        trace["served"] = "memory_fallback"
        if trace.get("cache_reason"):
            trace["reason"] = f"{trace['cache_reason']}；已回退到内存中的合法财报快照"
        # 没有缓存淘汰时不要在这里写 reason：交给 _fin_build_status 按
        # empty / failed 分别生成（上游没返回财报 ≠ 抓取失败）
        return fb

    if trace.get("cache_reason"):
        trace["reason"] = (f"{trace['cache_reason']}；本次未取得财报"
                           f"（{trace.get('provider_reason') or '上游不可用'}）")
    return None


def get_latest_financials(stock_code, refresh=False, trace=None):
    """最新一期财报（东方财富 F10 主要财务指标）

    返回 {report_date, report_name, eps, bps, revenue, revenue_yoy,
          net_profit, profit_yoy, roe, notice_date} 或 None（没有可用财报）
    2026-08 新增：估值偏离需结合最新季报（净利润/营收同比、EPS）综合判断

    S3-4A：请求、市场后缀、字段解析在 `EastMoneyF10Provider`；这里只保留缓存
    （fin_{code} / 6 小时 TTL / refresh 穿透）与旧返回契约。
    原采集出处（S3-0 夹具 source_ref 指向这里，勿删）：datacenter-web.eastmoney.com
    /api/data/v1/get（RPT_F10_FINANCE_MAINFINADATA）。

    S3-4B：`trace` 是**调用方自己的**字典，本次请求结束后会多出 `trace["status"]`
    （请求级财报状态：fetch_status / served_from / freshness / fetched_at /
    report_date / cache_rejected / reason）。不传 trace 时行为和以前完全一样。
    返回值契约不变：仍是十字段 dict 或 None，状态绝不塞进财报本体。
    """
    trace = {} if trace is None else trace
    fin = None
    try:
        fin = _fin_get_with_cache(stock_code, refresh, trace)
    finally:
        trace["_closed"] = True
        trace["status"] = _fin_build_status(trace, fin)
        try:
            # 仅排查用，别拿去渲染页面：附带旧版 `status` 标签，方便对照历史日志
            _FIN_LAST_DIAG[stock_code] = dict(
                trace["status"], status=_fin_legacy_label(trace["status"]))
        except Exception:
            pass
    return fin


# ---- S3-5A：行业 PE 三步链的缓存有效性 + 最近一次诊断 ----------------------
# Provider 只保证"这次三步走完的 PE"合法；历史 _data_cache.json 或进程内存里的
# industry_pe_{code} 条目没经过新 Provider，可能是：
#   1) pe 为 NaN/Infinity（严格 JSON 序列化会炸）；
#   2) 忘了 /100 的原始 f9 —— 但只在**能证明它不是合法高 PE**时才拒绝；
#   3) 结构被改坏（pe 是字符串/布尔/None）。
#
# r2（GPT 复审三项必改）：
#   - 分层校验、分层淘汰：哪层坏删哪层，绝不再"两层一起删"；
#   - 非法内存必须在进入 _cached_get 的 SWR 之前摘掉，否则会"后台刷一次 + 同步再抓一次"；
#   - 不再用"经验上界 500"判定新抓取的数据：Provider 返回的值自带 pe_raw/f9_scale，
#     能证明它就是 f9/100，550.01 这种合法高 PE 必须原样保留。
_INDUSTRY_PE_LAST_DIAG = {}

#: 只用于**没有来源信息**的历史缓存：超过它且没有 pe_raw/f9_scale 佐证的值，
#: 无法区分"真实高 PE"和"忘了除以 100"，按可疑处理（尝试重抓，不直接当动态值）。
#: 新抓取的数据不走这个阈值 —— 它们有 pe_raw + f9_scale 可以自证。
PE_LEGACY_SUSPICIOUS = 500.0


def _industry_pe_value_ok(value):
    """形状校验：dict + pe 是有限正数（**不设上限**）。

    r3：`float(10**400)` 会抛 OverflowError（不是 ValueError），
    以前这类历史缓存会直接把异常抛到估值接口；这里一律按"非法数据"处理。
    """
    if not isinstance(value, dict):
        return False
    pe = value.get("pe")
    if isinstance(pe, bool) or not isinstance(pe, (int, float)):
        return False
    try:
        num = float(pe)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(num) and num > 0


def _industry_pe_provenance_ok(value):
    """来源字段能否证明"pe 就是 f9/100"。

    返回 True / False / None：
      True  —— 两个来源字段都在，且 scale 等于接口口径 100、pe ≈ pe_raw/100；
      False —— 有来源字段但不成立（口径错、类型错、非有限、只给了一个）；
      None  —— 两个来源字段都没有（旧格式缓存），无法证明。

    r3 修正两个口子（GPT 复现）：
      1. 只校验 `pe ≈ pe_raw/scale` 会被"自带错误 scale"自证合法：
         pe=2274、pe_raw=2274、f9_scale=1 竟然通过。口径必须**钉死**在 100；
      2. 只提供 pe_raw 或只提供 f9_scale，属于"来源信息不完整"，不能算自证通过。
    """
    has_raw, has_scale = "pe_raw" in value, "f9_scale" in value
    if not has_raw and not has_scale:
        return None
    if not (has_raw and has_scale):
        return False                      # 不完整的来源信息不是证明
    raw, scale = value.get("pe_raw"), value.get("f9_scale")
    if isinstance(raw, bool) or isinstance(scale, bool):
        return False
    try:
        raw_f, scale_f = float(raw), float(scale)
        pe = float(value.get("pe"))
    except (TypeError, ValueError, OverflowError):
        return False
    if not (math.isfinite(raw_f) and math.isfinite(scale_f) and math.isfinite(pe)):
        return False
    if scale_f != F9_SCALE:               # 唯一合法口径：f9 放大 100 倍
        return False
    if raw_f <= 0:
        return False
    expected = raw_f / F9_SCALE
    # 两位小数舍入（round(pe,2)）允许半个最小单位，再加一点浮点余量
    return abs(expected - pe) <= 0.005 + 1e-9


def _industry_pe_cache_problem(value):
    """缓存条目有什么问题：""=可用，否则返回原因码（供诊断）。"""
    if value is None:
        return "absent"
    if not _industry_pe_value_ok(value):
        return "invalid_value"
    prov = _industry_pe_provenance_ok(value)
    if prov is False:
        return "unit_mismatch"
    if prov is None and float(value["pe"]) > PE_LEGACY_SUSPICIOUS:
        return "legacy_unscaled_suspicious"
    return ""


def _industry_pe_cache_ok(value):
    """缓存/新数据通用有效性（validate_fn 用）：形状 + 单位可自证。

    注意：**没有 500 上界**。550.01 只要 pe_raw/f9_scale 自证一致就是合法值。
    """
    return _industry_pe_cache_problem(value) == ""


def _drop_industry_pe_memory(stock_code):
    """只淘汰这一只股票的内存条目（含该 key 的 _LAST_SUCCESS）。"""
    key = _cache_keys.build("industry_pe", code=stock_code)
    _IN_MEMORY_CACHE.pop(key, None)
    _LAST_SUCCESS.pop(key, None)


def _drop_industry_pe_file(stock_code, expected_hash=None, expected_fetched_at=None):
    """只淘汰 _data_cache.json 里的 industry_pe_{code}，不碰内存、不碰别的 key。

    S3-7A r2：与 fin/`_cache_update` 共用 `_cache_delete_key()` 事务；
    其它键的并发更新不得被旧快照抹掉，同键新值不得被旧删除误删。
    """
    try:
        return _cache_delete_key(_cache_keys.build("industry_pe", code=stock_code),
                                 expected_hash, expected_fetched_at)
    except Exception:
        # 与旧行为一致：清理失败不能把估值请求打成 500；但绝不报告成功。
        _note_cache_write(False, "write_failed",
                          _cache_keys.build("industry_pe", code=stock_code))
        return False


def _industry_pe_memory_snapshot(stock_code):
    """读内存条目：过校验才返回 (data, ts)，**不删、不改时间戳**。"""
    entry = _IN_MEMORY_CACHE.get(_cache_keys.build("industry_pe", code=stock_code))
    if not isinstance(entry, dict):
        return None, None
    data, ts = entry.get("data"), entry.get("time")
    if not _industry_pe_cache_ok(data):
        return None, None
    return data, ts


def _industry_pe_memory_fallback(stock_code):
    """把合法内存包装成降级数据：保留原始抓取时间，明确标 stale + 来源 memory。"""
    data, ts = _industry_pe_memory_snapshot(stock_code)
    if not data:
        return None
    out = dict(data)
    out["_asof"] = ts
    out["_asof_known"] = ts is not None
    out["_age_sec"] = round(time.time() - ts, 1) if ts else None
    out["_stale"] = True
    out["_stale_reason"] = "非本次网络结果（缓存回退）"
    out["_fallback"] = "memory"
    out["_source"] = "eastmoney"
    return out


def _industry_pe_trace_init(trace, stock_code):
    """请求级状态对象的初值（只有调用方传 trace 时才有）。"""
    trace.clear()
    trace.update({
        "stock_code": stock_code,
        "fetch_status": "not_attempted",
        "failed_step": None,
        "field": None,
        "http_status": None,
        "error_type": None,
        "served_from": "none",
        "freshness": "unknown",
        "fetched_at": None,
        "is_static": False,
        "cache_rejected": False,
        "reason": "",
        "bk_code": None,
        "industry": None,
        "pe": None,
    })


#: 三步链的原因文案 —— empty 是"没拿到"，failed 是"请求/解析出错"，两者不能混用
_IP_STEP_EMPTY = {
    1: "上游未返回行业分类（第 1 步）",
    2: "上游未匹配到行业板块（第 2 步）",
    3: "上游未返回行业 PE 数据（第 3 步）",
}
_IP_STEP_FAILED = {
    1: "行业分类查询失败（第 1 步）",
    2: "行业板块匹配失败（第 2 步）",
    3: "行业 PE 获取失败（第 3 步）",
}


def _industry_pe_step_reason(fetch_status, step):
    """按本次真实状态给原因：empty 不说"失败"，failed 不说"暂无"。"""
    try:
        step = int(step)
    except (TypeError, ValueError):
        return ""
    if fetch_status == "empty":
        return _IP_STEP_EMPTY.get(step, "")
    if fetch_status == "failed":
        return _IP_STEP_FAILED.get(step, "")
    return ""


#: 回退到旧缓存时的原因文案（S3-5B r4）：三种"本次没拿到新值"的原因不可混称。
#:   failed        本次确实请求了上游，且请求/解析失败
#:   empty         本次确实请求了上游，上游正常响应但没有数据
#:   not_attempted 本次没有主动请求上游（同股并发等待共享构建、纯缓存命中）
#: not_attempted 说"刷新失败"是诬告，说"未返回"会被误读成"已经请求过"。
_IP_FALLBACK_REASON = {
    "failed": "本次刷新失败，当前展示旧行业 PE",
    "empty": "本次未返回行业 PE，当前展示旧缓存",
    "not_attempted": "本次未单独请求上游，当前展示已有旧行业 PE",
}
_IP_FALLBACK_REASON_DEFAULT = "本次未取得新的行业 PE，当前展示已有旧行业 PE"

#: ④ 无值时的旧业务 source_label（S3-5B r4）：随本次真实 fetch_status 走，
#: 正常空返回不能写成"接口失败"。字段名、类型、存在性、对象结构均不变。
_IP_UNAVAILABLE_LABEL = {
    "failed": "行业 PE 不可用（东财接口失败，且该股票不在静态表内）",
    "empty": "行业 PE 不可用（东财接口未返回该股票行业数据，且该股票不在静态表内）",
    "not_attempted": "行业 PE 不可用（本次未单独请求东财接口，且该股票不在静态表内）",
}
_IP_UNAVAILABLE_LABEL_DEFAULT = "行业 PE 不可用（本次未取得可用行业数据，且该股票不在静态表内）"


def _industry_pe_fallback_reason(fetch_status, step_text=""):
    """回退文案按 failed / empty / not_attempted 三路分支，并附带步骤定位。"""
    reason = _IP_FALLBACK_REASON.get(fetch_status, _IP_FALLBACK_REASON_DEFAULT)
    if step_text:
        reason += f"（{step_text}）"
    return reason


def _industry_pe_fetch_status(records):
    """从"本线程"的 Provider 记录里取最近一次上游状态。

    records 里带线程 id：后台 SWR 的记录不属于本次请求，
    这样"后台先完成"也不会把前台改成 success（S3-4B 的坑）。
    """
    mine = [r for r in records if r[0] == threading.get_ident()]
    if not mine:
        return None, None
    return mine[-1][1].get("status"), mine[-1][1]


def get_industry_pe(stock_code, refresh=False, trace=None):
    """动态获取行业平均 PE（东财三步链，S3-5A 迁入 Provider）

    三步链实现见 services/data/providers/eastmoney_industry_pe.py：
      第 1 步 push2.eastmoney.com/api/qt/stock/get       secid + f57,f127 → 行业名
      第 2 步 searchapi.eastmoney.com/api/suggest/get    input=行业名 type=14 → BK 板块
      第 3 步 push2.eastmoney.com/api/qt/ulist.np/get    secids=90.BKxxxx → f9/100 = PE

    本函数只做三件事：调 Provider、沿用原 3600 s 缓存键、失败降级静态表。

    `trace`（可选 dict）是 **本次请求自己的状态**（S3-5B），返回前写好：
      fetch_status  success / empty / failed / not_attempted
      served_from   network / memory / file / memory_fallback / file_fallback / static_map / none
      freshness     fresh / stale / unknown
      fetched_at    实际返回的动态数据原始抓取时间（epoch）；静态/无数据为 None
      failed_step / field / http_status / error_type  上游失败定位（仅本次）
      is_static / cache_rejected / reason / bk_code / industry / pe
    不传 trace 时行为与 S3-5A 完全一致（模块级诊断照旧，仅排查用）。
    """
    global _INDUSTRY_PE_LAST_DIAG
    if trace is not None:
        _industry_pe_trace_init(trace, stock_code)
    # 每次业务调用从空开始：诊断只描述"这一次"，不继承上一次的 problem/layer
    _INDUSTRY_PE_LAST_DIAG = {}
    key = _cache_keys.build("industry_pe", code=stock_code)
    attempts = {"n": 0}          # 本次业务调用里真正打到 Provider 的次数（有界证明）
    records = []                 # [(thread_id, {status,error})]：区分前台/后台 SWR

    def fetch():
        global _INDUSTRY_PE_LAST_DIAG
        attempts["n"] += 1
        res = _providers.call("eastmoney_industry_pe", stock_code)
        records.append((threading.get_ident(), {
            "status": res.status, "error": res.error,
            "elapsed_ms": round(res.elapsed_ms or 0.0, 1),
        }))
        prev = _INDUSTRY_PE_LAST_DIAG or {}
        diag = {
            "stock_code": stock_code,
            "status": res.status,
            "ok": res.ok(),
            "error": res.error,
            "steps_done": (res.extra or {}).get("steps_done"),
            "notes": list(res.notes or []),
            "elapsed_ms": round(res.elapsed_ms or 0.0, 1),
            "at": time.time(),
            # 本次恢复请求成功也要保留"上一轮缓存被拒"的事实，别让成功把它冲掉
            "cache_rejected": bool(prev.get("cache_rejected")),
        }
        if prev.get("bad_pe") is not None:
            diag["bad_pe"] = prev.get("bad_pe")
        if prev.get("problem"):
            diag["problem"] = prev.get("problem")
            diag["layer"] = prev.get("layer")
        if res.status != "success" or not res.data:
            _INDUSTRY_PE_LAST_DIAG = diag
            return None
        data = dict(res.data)
        problem = _industry_pe_cache_problem(data)
        if problem:
            diag["status"] = "invalid"
            diag["reason"] = f"Provider 返回的 pe 不可用（{problem}）：{data.get('pe')!r}"
            _INDUSTRY_PE_LAST_DIAG = diag
            return None
        data.update({"source": "eastmoney",
                     "source_label": "东方财富行业板块动态 PE（实时接口）",
                     "is_static": False})
        diag["pe"] = data["pe"]
        diag["industry"] = data.get("industry")
        diag["bk_code"] = data.get("bk_code")
        _INDUSTRY_PE_LAST_DIAG = diag
        return data

    # 本次调用自己的"是否拒绝过缓存"：绝不能读模块级诊断（并发会串到别的股票）
    rejected = {"flag": False}

    # ① 进缓存层之前：非法/可疑内存必须先摘掉，避免 SWR 拿坏值当"旧数据"
    mem_entry = _IN_MEMORY_CACHE.get(key)
    prev_memory = mem_entry.get("data") if isinstance(mem_entry, dict) else None
    if not _industry_pe_cache_ok(prev_memory):
        prev_memory = None
    mem_problem = ""
    if isinstance(mem_entry, dict):
        mem_problem = _industry_pe_cache_problem(mem_entry.get("data"))
        if mem_problem:
            rejected["flag"] = True
            _drop_industry_pe_memory(stock_code)
            _INDUSTRY_PE_LAST_DIAG = {
                "stock_code": stock_code, "status": "invalid_cache",
                "cache_rejected": True, "layer": "memory", "problem": mem_problem,
                "bad_pe": (mem_entry.get("data") or {}).get("pe")
                if isinstance(mem_entry.get("data"), dict) else None,
                "reason": "内存行业 PE 缓存不可用，已在进入缓存层前摘除",
                "at": time.time(),
            }

    cache_trace = {}
    result = _cached_get(key, fetch, validate_fn=_industry_pe_cache_ok,
                         source="eastmoney", ttl=3600, force=refresh, trace=cache_trace)
    problem = _industry_pe_cache_problem(result)
    served = cache_trace.get("served")

    if problem and problem != "absent":
        rejected["flag"] = True
        # ② 只淘汰实际返回的那一层；网络刚抓到的值不删缓存（问题在解析，不在缓存）
        if served in ("memory", "stale"):
            _drop_industry_pe_memory(stock_code)
            layer = "memory"
        elif served in ("file", "file_fallback"):
            _drop_industry_pe_file(stock_code, cache_trace.get("served_hash"),
                                   cache_trace.get("served_fetched_at"))
            layer = "file"
        else:
            layer = "network" if served == "network" else "none"
        prev = _INDUSTRY_PE_LAST_DIAG or {}
        prev.update({"status": "invalid_cache", "cache_rejected": True, "layer": layer,
                     "problem": problem, "served_from": served,
                     "bad_pe": result.get("pe") if isinstance(result, dict) else None,
                     "reason": "行业 PE 缓存不可用（分层淘汰）"})
        _INDUSTRY_PE_LAST_DIAG = prev

        if layer == "file":
            # 文件坏了：内存里若还有合法值，直接安全回退，不再额外打上游
            fallback = _industry_pe_memory_fallback(stock_code)
            if fallback:
                _INDUSTRY_PE_LAST_DIAG["fallback"] = "memory"
                result = fallback
                served = "memory_fallback"
            else:
                # 只有"这次还没打过上游"时才允许一次有界重抓；否则会变成双请求
                result = None if (refresh or attempts["n"] > 0) else _cached_get(
                    key, fetch, validate_fn=_industry_pe_cache_ok,
                    source="eastmoney", ttl=3600, force=True, trace=cache_trace)
                if _industry_pe_cache_problem(result):
                    result = None
                else:
                    served = cache_trace.get("served") or "network"
        elif layer == "memory":
            # 内存坏了：已摘除；本次若已经打过上游（refresh / 同步重抓），不再二次请求
            if refresh or attempts["n"] > 0:
                result = _industry_pe_memory_fallback(stock_code)
                served = "memory_fallback" if result else "none"
            else:
                result = _cached_get(key, fetch, validate_fn=_industry_pe_cache_ok,
                                     source="eastmoney", ttl=3600, force=True, trace=cache_trace)
                if _industry_pe_cache_problem(result):
                    fallback = _industry_pe_memory_fallback(stock_code)
                    result = fallback
                    served = "memory_fallback" if fallback else "none"
                else:
                    served = cache_trace.get("served") or "network"
        else:
            result = None
            served = "none"

    # ②.5 refresh/上游失败时，合法旧内存必须能安全回退（S3-5B：
    #     "刷新失败，当前展示旧行业 PE"—— 不能因为是一次强制刷新就把旧值丢掉）
    if not _industry_pe_cache_ok(result) and prev_memory and not (
            isinstance(result, dict) and result.get("is_static")):
        status_probe, _ = _industry_pe_fetch_status(records)
        if status_probe in ("failed", "empty"):
            result = dict(prev_memory)
            # 回退必须带原始抓取时间，不能把"现在"当成这份旧数据的抓取时间
            result["_asof"] = mem_entry.get("time")
            result["_asof_known"] = result["_asof"] is not None
            result["_stale"] = True
            result["_stale_reason"] = (
                "本次未返回行业 PE，展示的是上次成功的行业 PE"
                if status_probe == "empty"
                else "本次刷新失败，展示的是上次成功的行业 PE")
            served = "memory_fallback"

    # ③ 组装请求级状态
    status_from_provider, rec = _industry_pe_fetch_status(records)
    if status_from_provider is None:
        fetch_status, err = "not_attempted", {}
    else:
        fetch_status = status_from_provider if status_from_provider in (
            "success", "empty", "failed") else "failed"
        err = rec.get("error") or {}

    step_text = _industry_pe_step_reason(fetch_status, err.get("step"))
    dynamic_ok = _industry_pe_cache_ok(result) and not (isinstance(result, dict) and result.get("is_static"))

    def _finish(payload, served_from, reason, is_static=False, fetched_at=None,
                freshness="unknown"):
        if trace is None:
            return payload
        trace.update({
            "fetch_status": fetch_status,
            "failed_step": err.get("step"),
            "field": err.get("field"),
            "http_status": err.get("http_status"),
            "error_type": err.get("type"),
            "served_from": served_from,
            "freshness": freshness,
            "fetched_at": fetched_at,
            "is_static": bool(is_static),
            # 只看本次局部事件：别的股票、上一轮请求都不能借过来
            "cache_rejected": bool(rejected["flag"]),
            "reason": reason,
            "bk_code": (payload or {}).get("bk_code") if isinstance(payload, dict) else None,
            "industry": (payload or {}).get("industry") if isinstance(payload, dict) else None,
            "pe": (payload or {}).get("pe") if isinstance(payload, dict) else None,
        })
        trace["price_source_ok"] = dynamic_ok
        return payload

    if dynamic_ok:
        asof = result.get("_asof")
        stale = bool(result.get("_stale"))
        if served == "network":
            served_from, freshness = "network", "fresh"
            reason = "本次取得东方财富行业 PE"
        elif served == "memory_fallback":
            served_from, freshness = "memory_fallback", "stale"
            reason = _industry_pe_fallback_reason(fetch_status, step_text)
        elif served == "file_fallback":
            served_from, freshness = "file_fallback", "stale"
            reason = _industry_pe_fallback_reason(fetch_status, step_text)
        elif served in ("memory", "stale"):
            served_from = "memory"
            freshness = "stale" if stale else "fresh"
            reason = "行业 PE 来自本地缓存"
        elif served == "file":
            served_from = "file"
            freshness = "stale" if stale else "fresh"
            reason = "行业 PE 来自本地缓存"
        else:
            served_from, freshness = (served or "none"), ("stale" if stale else "unknown")
            reason = "行业 PE 来自本地缓存"
        _INDUSTRY_PE_LAST_DIAG.update({
            "status": _INDUSTRY_PE_LAST_DIAG.get("status") or "cache_hit",
            "served_from": served_from, "pe": result.get("pe"),
        })
        return _finish(result, served_from, reason,
                       is_static=False, fetched_at=asof, freshness=freshness)

    # ④ 静态降级 / 不可用
    static_pe = INDUSTRY_PE_MAP.get(stock_code)
    if static_pe:
        payload = {"pe": static_pe,
                   "industry": "未知",
                   "source": "static_map",
                   "source_label": "内置静态行业 PE（人工估算，非实时，仅供参考）",
                   "is_static": True,
                   "asof": None}
        # 诊断保留上游真实状态（empty/failed），只补"这次用了静态参考"
        _INDUSTRY_PE_LAST_DIAG.update({"served_from": "static_map", "pe": static_pe,
                                       "is_static": True})
        reason = (f"{step_text}，当前展示人工静态参考 PE，非实时"
                  if step_text else "动态行业 PE 不可用，当前展示人工静态参考 PE，非实时")
        return _finish(payload, "static_map", reason, is_static=True,
                       fetched_at=None, freshness="unknown")

    payload = {"pe": None,
               "industry": "未知",
               "source": "unavailable",
               "source_label": _IP_UNAVAILABLE_LABEL.get(
                   fetch_status, _IP_UNAVAILABLE_LABEL_DEFAULT),
               "is_static": False,
               "asof": None,
               "reason": "没有真实行业 PE，不用默认倍数顶替"}
    _INDUSTRY_PE_LAST_DIAG.update({"served_from": "none", "is_static": False})
    reason = (f"{step_text}，且该股票没有静态参考值" if step_text
              else "行业 PE 不可用，且该股票没有静态参考值")
    return _finish(payload, "none", reason, is_static=False,
                   fetched_at=None, freshness="unknown")


def get_industry_pe_diagnostic():
    """最近一次行业 PE 三步链结果（**排查用**，不是请求级状态）。

    包含 status（success/empty/failed/invalid_cache）、error.step、field、http_status、
    layer（memory/file/network）与 problem。S3-5B 要把它换成请求级 trace 之后再接页面。
    """
    return dict(_INDUSTRY_PE_LAST_DIAG or {})


def get_stock_valuation(stock_code, refresh=False, trace=None,
                        industry_trace=None, industry_holder=None):
    """个股估值（refresh=True 时强制穿透行业PE/财报缓存重新拉取）

    2026-11：PE 缺失不再用行业 PE 顶替。
    原实现 pe == 0 时执行 pe = industry_pe，偏离度于是恒等于 0、结论永远"合理"——
    等于把"算不出来"伪装成"估值正常"，亏损股会被判成最健康的那一类。
    现在 PE <= 0 直接给 None + level="数据不可用" + valuation_available=False。
    """
    quote = get_stock_quote(stock_code)
    if not quote:
        return None

    pe = quote.get("pe")
    pb = quote.get("pb")
    # S3-5B：行业 PE 的状态跟着"这次实际使用的那一份"走。
    # industry_holder 让路由复用同一个 ind（避免 /api/valuation 再抓一次三步链），
    # industry_trace 只写行业 PE 自己的字段，不动财报 trace。
    ind = (get_industry_pe(stock_code, refresh=refresh, trace=industry_trace)
           if industry_trace is not None
           else get_industry_pe(stock_code, refresh=refresh))
    if industry_holder is not None:
        industry_holder["data"] = ind
        industry_holder["trace"] = industry_trace
    industry_pe = ind["pe"]
    industry_name = ind.get("industry", "未知")

    pe_missing = pe is None or pe <= 0
    if not pe_missing and industry_pe:
        deviation_pe = round((pe - industry_pe) / industry_pe * 100, 1)
        level = "偏高" if deviation_pe > 20 else ("偏低" if deviation_pe < -20 else "合理")
        reason = ""
        available = True
    else:
        deviation_pe = None
        level = "数据不可用"
        available = False
        reason = ("PE 缺失（亏损股 / 停牌 / 行情源未返回），无法计算估值偏离"
                  if pe_missing else "行业 PE 不可用（未取到实时板块 PE，且该股票不在静态表内），无法计算偏离度")

    result = {
        "pe": round(pe, 2) if not pe_missing else None,
        "pb": round(pb, 2) if pb is not None else None,
        "pe_ttm": round(pe, 2) if not pe_missing else None,
        # 腾讯行情 f39 本身就是市盈率(TTM)，与 pe 同源同口径，这里显式说明，避免被当成两个独立指标
        "pe_ttm_note": "与 PE 同源（腾讯行情 f39 = 市盈率TTM），非独立口径",
        "industry_pe": industry_pe,
        "industry_name": industry_name,
        "industry_pe_source": ind.get("source", "unknown"),
        # 静态表是人工估算、不随时间变化，必须让页面能显示"参考值"标签
        "industry_pe_source_label": ind.get("source_label", ""),
        "industry_pe_is_static": bool(ind.get("is_static")),
        "deviation_pe": deviation_pe,
        "level": level,
        "level_reason": reason,
        "valuation_available": available,
        "date": datetime.now().strftime("%Y-%m-%d"),
    }

    # 2026-08 新增：估值偏离结合最新季报财报 + 产业政策事件
    # 财报（净利润/营收同比、EPS）动态拉取；政策事件手动维护在 policy_notes.py
    # S3-4B：请求级财报状态（本次请求自己的 trace，不读模块级 _FIN_LAST_DIAG）
    fin_trace = {}
    result["financials"] = get_latest_financials(stock_code, refresh=refresh, trace=fin_trace)
    result["financials_status"] = fin_trace.get("status")
    if trace is not None:
        trace["financials_status"] = fin_trace.get("status")
    result["policy_notes"] = get_policy_notes(stock_code, result["industry_name"])
    return result


# ==============================================================
#  6. 搜索股票（东方财富）
# ==============================================================

def search_stock(keyword):
    """搜索股票（全市场: A股/港股/美股/指数/基金）
    返回 [{code, name, market, tag}, ...], A股优先排序
    market: sh/sz/bj/hk/us/idx/fund, 用于后续 K线/行情接口的前缀
    """
    url = "https://searchadapter.eastmoney.com/api/suggest/get"
    params = {
        "input": keyword, "type": 14,
        "token": "D43BF7DAA5C9D33F9AB8D13D8F05E26E8",
        "count": 15
    }
    text = _get(url, params)
    if not text:
        return None
    try:
        data = json.loads(text)
        result = []
        seen = set()
        if data.get("QuotationCodeTable") and data["QuotationCodeTable"].get("Data"):
            for item in data["QuotationCodeTable"]["Data"]:
                code = item.get("Code", "")
                name = item.get("Name", "")
                classify = item.get("Classify", "")
                mkt_num = item.get("MktNum")
                if not code or not name:
                    continue
                market, tag = _classify_market(classify, code, mkt_num)
                if market is None or code in seen:
                    continue
                seen.add(code)
                result.append({"code": code, "name": name, "market": market, "tag": tag})
        if not result:
            return None
        # A股优先, 其余按 港股 > 指数 > 基金 > 美股 排序
        order = {"sh": 0, "sz": 0, "bj": 0, "hk": 1, "idx": 2, "fund": 3, "us": 4}
        result.sort(key=lambda x: order.get(x["market"], 9))
        return result[:12]
    except:
        return None


def _classify_market(classify, code, mkt_num):
    """根据东方财富 suggest 接口的 Classify/MktNum 判断市场
    返回 (market前缀, 显示标签); 不支持的品种返回 (None, None)
    """
    if classify == "AStock":
        if code.startswith(("4", "8", "92")):
            return "bj", "北交所"
        if code.startswith("6"):
            return "sh", "A股"
        return "sz", "A股"
    if classify == "HK":
        return "hk", "港股"
    if classify == "Index":
        if str(mkt_num) == "0":
            return "sz", "指数"
        return "sh", "指数"
    if classify == "Fund":
        if code.startswith(("5", "6")):
            return "sh", "基金"
        return "sz", "基金"
    if classify == "UsStock":
        return "us", "美股"
    # 北证50等特殊指数
    if code.startswith("899"):
        return "bj", "指数"
    # 其余(BK板块/KRX韩国/OTCFUND场外基金/UniversalIndex全球指数等)不支持
    return None, None


# ==============================================================
#  7. 指数历史K线（腾讯 - 用于EMA/斐波那契计算）
# ==============================================================

def get_index_history_result(index_code, days=30):
    """指数历史 K 线结果（请求局部）：Provider 状态/时间随数据一起返回。

    S3-6：只调用一次 Provider，不做缓存、不写模块级共享状态。
    旧调用者请用 get_index_history()，它保持 list|None。
    """
    return _providers.call("tencent_kline", index_code, days)


def get_index_history(index_code, days=30):
    """获取指数历史 K 线（兼容入口）——只返回 list|None，旧调用者不变。"""
    res = get_index_history_result(index_code, days)
    return res.data if res.ok() else None


def estimate_intrinsic_value(stock_quote, trace=None, industry_trace=None):
    """估算内在价值（PE 估算法）

    内在价值 = 年化 EPS × 行业 PE × VALUATION_SAFETY_MARGIN
    ├ EPS：只认「最新财报 EPS 按报告期年化」（年报×1 / 三季报×4/3 / 中报×2 / 一季报×4）
    └ 行业 PE：东财动态板块 PE；失败退静态表；都没有 → 不算

    2026-11 整改（对应外部评审 P1-4）：
    1. 0.8 从魔法数字改成 config.VALUATION_SAFETY_MARGIN，并在 model_params 里回显
    2. price/PE 反推的 EPS 不再参与内在价值计算——那是用股价自证合理；
       改成一个独立的 pe_reference（相对 PE 参考估值），明确标注不是财报口径
    3. 行业 PE 拿不到就 available=False，不再有"默认 25 倍"
    """
    pe = stock_quote.get("pe")
    price = stock_quote.get("price")
    code = stock_quote.get("code", "")

    ind = (get_industry_pe(code, trace=industry_trace)
           if industry_trace is not None else get_industry_pe(code))
    industry_pe = ind["pe"]
    industry_name = ind.get("industry", "未知")

    # EPS：只认最新财报（按报告期年化）；亏损（EPS<=0）不适用 PE 估算法
    eps, eps_source = None, "report_missing"
    raw_eps, report_date, annual_factor = None, "", None
    fin_trace = {}
    fin = get_latest_financials(code, trace=fin_trace)
    fin_status = fin_trace.get("status")
    if trace is not None:
        trace["financials_status"] = fin_status
    if fin and fin.get("eps") not in (None, ""):
        try:
            raw_eps = float(fin["eps"])
            report_date = str(fin.get("report_date") or "")
            if raw_eps > 0:
                month = int((report_date or "12")[5:7])
                annual_factor = {3: 4, 6: 2, 9: 4 / 3, 12: 1}.get(month, 1)
                eps = round(raw_eps * annual_factor, 3)
                eps_source = "quarterly_report"
            else:
                eps_source = "report_nonpositive"
        except (TypeError, ValueError):
            eps, eps_source = None, "report_unparsable"

    model_params = {
        "formula": "年化EPS × 行业PE × safety_margin",
        "safety_margin": VALUATION_SAFETY_MARGIN,
        "eps_source_rule": "仅财报 EPS，按报告期年化；不使用 price/PE 反推值",
        # 透明化（P1-4）：财报期、原始 EPS、年化系数都回显，页面能核对
        "report_date": report_date or None,
        "raw_eps": raw_eps,
        "annual_factor": annual_factor,
        "ttm_used": False,
        "basis": ("EPS 取 %s 报告期原始值 %s，按 %s 年化；TTM 未使用"
                  % (report_date or "未知", raw_eps, annual_factor)
                  if report_date else "无可用财报期，EPS 未参与计算"),
    }

    # 相对 PE 参考：个股 PE 回归行业 PE 时的理论价，用途是"横向比较"，不是内在价值
    pe_reference = None
    if pe is not None and pe > 0 and price and industry_pe:
        pe_reference = {
            "available": True,
            "value": round(price * industry_pe / pe, 2),
            "eps_derived": round(price / pe, 3),
            "label": "相对PE参考（假设个股PE回归行业PE，非财报口径）",
            "reference_only": True,
            "industry_pe": industry_pe,
            "industry_pe_source": ind.get("source", "unknown"),
            "industry_pe_is_static": bool(ind.get("is_static")),
        }

    if not eps or not industry_pe:
        if eps_source == "report_nonpositive":
            reason = "最新财报 EPS ≤ 0（亏损），PE 估算法不适用"
        elif eps_source == "report_unparsable":
            reason = "财报 EPS 字段无法解析"
        elif eps is None:
            reason = "缺少真实财报 EPS（没有季报数据），不以内生价值口径估算（不再用股价/PE 反推）"
        else:
            reason = "行业 PE 不可用（实时板块 PE 未取到，且该股票不在静态表内）"
        return {
            "price": price, "intrinsic_value": None, "gap": None,
            "available": False, "reason": reason,
            "pe": round(pe, 2) if pe is not None and pe > 0 else None,
            "industry_pe": industry_pe, "industry_name": industry_name,
            "industry_pe_source": ind.get("source", "unknown"),
            "industry_pe_is_static": bool(ind.get("is_static")),
            "eps": None, "eps_source": eps_source,
            "pe_reference": pe_reference,
            "model_params": model_params,
            "financials": fin,
            "financials_status": fin_status,
            "industry_pe_status": dict(industry_trace) if industry_trace is not None else None,
        }

    intrinsic = round(eps * industry_pe * VALUATION_SAFETY_MARGIN, 2)
    return {
        "price": price, "intrinsic_value": intrinsic,
        "gap": round((price - intrinsic) / intrinsic * 100, 1) if intrinsic else None,
        "available": True, "reason": "",
        "pe": round(pe, 2) if pe is not None and pe > 0 else None,
        "industry_pe": industry_pe,
        "industry_name": industry_name,
        "industry_pe_source": ind.get("source", "unknown"),
        "industry_pe_is_static": bool(ind.get("is_static")),
        "eps": eps, "eps_source": eps_source,
        "pe_reference": pe_reference,
        "model_params": model_params,
        "financials": fin,
        "financials_status": fin_status,
        "industry_pe_status": dict(industry_trace) if industry_trace is not None else None,
    }


# ==============================================================
#  9. 板块估值
# ==============================================================

def get_sector_valuation(trace=None):
    """各行业板块估值（PE/PB/市值）。

    与迁移前的区别（S3-3 D3/D4）：
      - 不再 `if pe > 0` 丢掉亏损板块：496 个全返回，负 PE 保留原值；
      - `f23(PB)` 实测 496/496 为 "-" → `pb=None`（**不是 0.0**）；
      - 不可解析的字段抛格式错，不再 `except:` 吞成 Mock/None；
      - 带 300s 缓存，避免每次刷新都打 5 页。

    S3-3B：PB 全为 null 是上游真实口径（只记 notes=pb_unavailable:N），
    496 行对齐 total 时完整性仍然是 complete —— 不能因为字段缺失就把整份数据判成 partial。
    """
    return _sector_cached_get(_cache_keys.build("sector_valuation"), "valuation",
                              SECTOR_VALUATION_TTL, trace=trace)
