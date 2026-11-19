"""S3-7A Commit C：持久化并发、损坏只读与写失败可观测（X11/X12）。

X11 两个进程写不同键：flock + 读-改-写，不得 lost update，文件始终是完整 JSON
X12 损坏文件：先备份 `.corrupt-*` 再只读，原文件保留；备份失败也不写；
    锁超时不死锁，返回 False 并计数可观测
"""

import json
import multiprocessing as mp
import os
import tempfile
import time
import unittest
from unittest import mock

import data_service as d
from services.data import cache_envelope as ce


def _writer_proc(cache_file, key, mode, rounds, barrier, start_at):
    import data_service as child
    child._CACHE_FILE = cache_file
    child._CACHE_LOCK_TIMEOUT = 5.0
    child._IN_MEMORY_CACHE.clear()
    barrier.wait(20)
    for i in range(rounds):
        child._cache_update(
            key, [{"row": i, "pid": os.getpid()}], start_at,
            meta={"source": "multiproc", "completeness": "unknown",
                  "rows": 1, "total": None,
                  "asof": "2026-11-17", "asof_source": "provider"})


class MultiProcessBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_file = d._CACHE_FILE
        d._CACHE_FILE = os.path.join(self.tmp.name, "_data_cache.json")
        d.clear_cache_readonly()
        d._IN_MEMORY_CACHE.clear()
        d._LAST_SUCCESS.clear()

    def tearDown(self):
        d._CACHE_FILE = self._old_file
        d.clear_cache_readonly()
        d._IN_MEMORY_CACHE.clear()
        d._LAST_SUCCESS.clear()
        self.tmp.cleanup()

    def read_file(self):
        with open(d._CACHE_FILE, encoding="utf-8") as fh:
            return json.load(fh)


class TestX11MultiProcessDifferentKeys(MultiProcessBase):
    def test_two_processes_no_lost_update(self):
        ctx = mp.get_context("fork")
        barrier = ctx.Barrier(2)
        start_at = time.time()
        procs = [
            ctx.Process(target=_writer_proc,
                        args=(d._CACHE_FILE, "sector_flow", "flow", 25, barrier, start_at)),
            ctx.Process(target=_writer_proc,
                        args=(d._CACHE_FILE, "sector_valuation", "valuation", 25,
                              barrier, start_at)),
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join(30)
            self.assertEqual(p.exitcode, 0, "子进程写缓存失败")

        cache = self.read_file()
        self.assertIn("sector_flow", cache, "flock 读-改-写丢了另一个进程的键")
        self.assertIn("sector_valuation", cache)
        for key, mode in (("sector_flow", "flow"), ("sector_valuation", "valuation")):
            entry = cache[key]
            self.assertEqual(entry["v"], 2)
            self.assertEqual(entry["params"], {"mode": mode})
            self.assertEqual(ce.read_entry(entry, key, {"mode": mode}).status,
                             ce.READ_OK_V2)
        # 最后一次写入者的数据必须是完整的单行，不能是半截 JSON/混合值
        self.assertEqual(len(cache["sector_flow"]["__data"]), 1)
        self.assertEqual(len(cache["sector_valuation"]["__data"]), 1)

    def test_lock_file_and_unique_temp_cleanup(self):
        d._cache_update("sector_flow", [{"a": 1}], time.time(),
                        meta={"source": "t", "completeness": "unknown"})
        leftovers = [n for n in os.listdir(self.tmp.name) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [], "写完必须清理唯一临时文件")
        self.assertTrue(os.path.exists(d._CACHE_FILE + ".lock"),
                        "flock 锁文件应存在（内容无意义）")


class TestX12CorruptAndLock(MultiProcessBase):
    def _seed_corrupt(self):
        with open(d._CACHE_FILE, "w", encoding="utf-8") as fh:
            fh.write('{"sector_flow": {"__data": [1, 2')      # 半截 JSON
        with open(d._CACHE_FILE, encoding="utf-8") as fh:
            return fh.read()

    def test_corrupt_file_backs_up_and_goes_readonly(self):
        original = self._seed_corrupt()
        self.assertEqual(d._load_cache(), {})
        state = d.cache_readonly_state()
        self.assertTrue(state["enabled"])
        self.assertEqual(state["reason"], "corrupt_file")
        self.assertTrue(os.path.exists(state["backup"]), "损坏文件必须先备份")
        with open(state["backup"], encoding="utf-8") as fh:
            self.assertEqual(fh.read(), original, "备份必须是原件，不是空缓存")
        with open(d._CACHE_FILE, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), original, "原文件不得被覆盖")

        ok = d._cache_update("sector_flow", [{"a": 1}], time.time(),
                             meta={"source": "t", "completeness": "unknown"})
        self.assertFalse(ok, "只读期间必须拒绝写入")
        with open(d._CACHE_FILE, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), original, "只读期间原文件必须保持原样")
        self.assertGreaterEqual(d.cache_write_stats()["readonly"], 1)

    def test_backup_failure_still_readonly(self):
        original = self._seed_corrupt()
        with mock.patch.object(d.shutil, "copy2", side_effect=OSError("disk full")):
            self.assertEqual(d._load_cache(), {})
        state = d.cache_readonly_state()
        self.assertTrue(state["enabled"])
        self.assertEqual(state["reason"], "backup_failed", "备份失败也必须只读")
        self.assertEqual(d.cache_write_stats()["backup_failed"], 1)
        with open(d._CACHE_FILE, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), original, "备份失败不得写任何缓存")

    def test_lock_timeout_is_bounded_and_observable(self):
        d._cache_update("sector_flow", [{"a": 1}], time.time(),
                        meta={"source": "t", "completeness": "unknown"})
        before = d.cache_write_stats()
        old_timeout = d._CACHE_LOCK_TIMEOUT
        d._CACHE_LOCK_TIMEOUT = 0.05
        fd = os.open(d._lock_file_path(), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            d._fcntl.flock(fd, d._fcntl.LOCK_EX)          # 另一个“进程”持锁
            t0 = time.time()
            ok = d._cache_update("sector_flow", [{"a": 2}], time.time(),
                                 meta={"source": "t", "completeness": "unknown"})
            elapsed = time.time() - t0
        finally:
            d._fcntl.flock(fd, d._fcntl.LOCK_UN)
            os.close(fd)
            d._CACHE_LOCK_TIMEOUT = old_timeout
        self.assertFalse(ok, "锁超时不得写入")
        self.assertLess(elapsed, 2.0, "锁超时必须有界，不能死锁")
        after = d.cache_write_stats()
        self.assertEqual(after["lock_timeout"], before["lock_timeout"] + 1)
        self.assertIn("lock_timeout", after["last_reason"])

    def test_readonly_blocks_write_until_explicit_clear(self):
        self._seed_corrupt()
        d._load_cache()
        self.assertTrue(d.cache_readonly_state()["enabled"])
        # 人工恢复：修好文件后显式解除只读（普通请求不会自动解除）
        with open(d._CACHE_FILE, "w", encoding="utf-8") as fh:
            json.dump({}, fh)
        d.clear_cache_readonly()
        ok = d._cache_update("sector_flow", [{"a": 1}], time.time(),
                             meta={"source": "t", "completeness": "unknown"})
        self.assertTrue(ok, "显式解除只读后应恢复可写")


if __name__ == "__main__":
    unittest.main()


# ==============================================================
#  S3-7A r2 / P1-A：删除路径必须与写入共用跨进程事务
#
#  r1 的 _drop_fin_file / _drop_industry_pe_file 只持进程内 _CACHE_LOCK，
#  然后 _load_cache() + _save_cache() 整份覆盖：另一个进程在两者之间写入的
#  键会被旧快照抹掉（lost update）。下面用**真实子进程**复现两种交错：
#    A 已读到旧快照并暂停在写盘前；B 写入另一个键 / 同键新值。
#  r2 的删除事务持有 flock，B 会等 A 提交后再读-改-写，双方的键都保留。
# ==============================================================


def _read_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _write_json(path, payload):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)


def _slow_delete_fin_proc(cache_file, expected_hash, expected_ts, saving, go, out):
    """A：删除 fin_600519；在 _save_cache 真正落盘前停住，让 B 有机会写入。"""
    import data_service as child
    child._CACHE_FILE = cache_file
    child._CACHE_LOCK_TIMEOUT = 10.0
    child._IN_MEMORY_CACHE.clear()
    child.clear_cache_readonly()
    original = child._save_cache

    def slow_save(cache):
        saving.set()
        time.sleep(0.8)                 # 给 B 足够时间完成它的一次写入
        return original(cache)

    child._save_cache = slow_save
    go.wait(20)
    try:
        try:
            ok = child._drop_fin_file("600519", expected_hash=expected_hash,
                                      expected_fetched_at=expected_ts)
        except TypeError:               # r1 签名：没有版本参数
            ok = child._drop_fin_file("600519")
        out.put({"ok": bool(ok), "error": ""})
    except Exception as exc:
        out.put({"ok": False, "error": repr(exc)})


def _slow_delete_industry_proc(cache_file, expected_hash, expected_ts, saving, go, out):
    import data_service as child
    child._CACHE_FILE = cache_file
    child._CACHE_LOCK_TIMEOUT = 10.0
    child._IN_MEMORY_CACHE.clear()
    child.clear_cache_readonly()
    original = child._save_cache

    def slow_save(cache):
        saving.set()
        time.sleep(0.8)
        return original(cache)

    child._save_cache = slow_save
    go.wait(20)
    try:
        try:
            child._drop_industry_pe_file("600519", expected_hash=expected_hash,
                                         expected_fetched_at=expected_ts)
            ok = True
        except TypeError:
            child._drop_industry_pe_file("600519")
            ok = True
        out.put({"ok": bool(ok), "error": ""})
    except Exception as exc:
        out.put({"ok": False, "error": repr(exc)})


def _write_after_signal_proc(cache_file, key, value, meta, saving, out):
    """B：等 A 暂停在写盘前，再写一个键。r2 会等 A 释放 flock 后才提交。"""
    import data_service as child
    child._CACHE_FILE = cache_file
    child._CACHE_LOCK_TIMEOUT = 10.0
    child._IN_MEMORY_CACHE.clear()
    child.clear_cache_readonly()
    saving.wait(20)
    t0 = time.time()
    try:
        ok = child._cache_update(key, value, time.time(), meta=meta)
        out.put({"ok": bool(ok), "elapsed": round(time.time() - t0, 3),
                 "error": ""})
    except Exception as exc:
        out.put({"ok": False, "elapsed": round(time.time() - t0, 3),
                 "error": repr(exc)})


class DeleteTransactionBase(MultiProcessBase):
    def _run_pair(self, delete_proc, delete_args, key, value, meta):
        ctx = mp.get_context("fork")
        saving, go = ctx.Event(), ctx.Event()
        q = ctx.Queue()
        a = ctx.Process(target=delete_proc,
                        args=(d._CACHE_FILE,) + delete_args + (saving, go, q))
        b = ctx.Process(target=_write_after_signal_proc,
                        args=(d._CACHE_FILE, key, value, meta, saving, q))
        a.start()
        b.start()
        go.set()                       # A 开始读旧缓存
        results = {}
        for _ in range(2):
            try:
                item = q.get(timeout=30)
            except Exception:
                break
            results["delete" if "elapsed" not in item else "write"] = item
        a.join(30)
        b.join(30)
        self.assertEqual(a.exitcode, 0, "删除子进程异常")
        self.assertEqual(b.exitcode, 0, "写入子进程异常")
        self.assertIn("delete", results)
        self.assertIn("write", results)
        return results


class TestT21DeleteVersusOtherKeyWrite(DeleteTransactionBase):
    def test_delete_then_other_key_write_keeps_both(self):
        old = {"eps": 1.0, "bps": 2.0}
        ts = time.time() - 60
        _write_json(d._CACHE_FILE, {"fin_600519": {"__data": old, "fetched_at": ts}})
        expected = d._envelope.data_hash(old)
        value = [{"row": 1, "pid": os.getpid()}]
        meta = {"source": "multiproc", "completeness": "unknown", "rows": 1,
                "total": None, "asof": "2026-11-17", "asof_source": "provider"}
        res = self._run_pair(_slow_delete_fin_proc, (expected, ts),
                             "sector_flow", value, meta)
        self.assertTrue(res["delete"]["ok"], res["delete"])
        self.assertTrue(res["write"]["ok"], "B 的写入不得因锁超时失败: %r" % res["write"])
        cache = self.read_file()
        self.assertNotIn("fin_600519", cache, "A 应删除自己验证过的旧条目")
        self.assertIn("sector_flow", cache, "A 不得用旧快照抹掉 B 刚写入的键")
        self.assertEqual(cache["sector_flow"]["__data"], value)


class TestT22SameKeyRefreshVersusStaleDelete(DeleteTransactionBase):
    def test_new_valid_data_survives_old_entry_delete(self):
        old = {"eps": float("inf"), "bps": 1.0}       # 旧非法条目（非规范 JSON）
        ts = time.time() - 60
        _write_json(d._CACHE_FILE, {"fin_600519": {"__data": old, "fetched_at": ts}})
        expected = d._fingerprint(old)
        new = {"eps": 1.23, "bps": 4.56}
        res = self._run_pair(_slow_delete_fin_proc, (expected, ts),
                             "fin_600519", new, None)
        self.assertTrue(res["delete"]["ok"], res["delete"])
        self.assertTrue(res["write"]["ok"], res["write"])
        cache = self.read_file()
        self.assertIn("fin_600519", cache, "B 刚写入的合法财报被旧删除抹掉了")
        entry = cache["fin_600519"]
        self.assertEqual(entry["__data"], new)
        self.assertNotEqual(entry["__data"], old)


class TestT23IndustryPeDeleteVersusOtherKeyWrite(DeleteTransactionBase):
    def test_industry_pe_delete_does_not_erase_other_key(self):
        old = {"pe": 12.3, "pe_raw": 1230, "f9_scale": 100}
        ts = time.time() - 60
        _write_json(d._CACHE_FILE,
                    {"industry_pe_600519": {"__data": old, "fetched_at": ts}})
        expected = d._envelope.data_hash(old)
        value = [{"name": "银行", "pe": 5.6}]
        meta = {"source": "multiproc", "completeness": "unknown", "rows": 1,
                "total": None, "asof": "", "asof_source": "unknown"}
        res = self._run_pair(_slow_delete_industry_proc, (expected, ts),
                             "sector_valuation", value, meta)
        self.assertTrue(res["delete"]["ok"], res["delete"])
        self.assertTrue(res["write"]["ok"], res["write"])
        cache = self.read_file()
        self.assertNotIn("industry_pe_600519", cache)
        self.assertIn("sector_valuation", cache, "industry_pe 删除不得丢其它键的更新")
        self.assertEqual(cache["sector_valuation"]["__data"], value)


def _guarded_delete_proc(cache_file, result_path):
    """T24：真实子进程里验证只读闩锁与未知版本保护。"""
    import data_service as child
    child._CACHE_FILE = cache_file
    child._CACHE_LOCK_TIMEOUT = 5.0
    child._IN_MEMORY_CACHE.clear()
    child.clear_cache_readonly()
    out = {}
    # 1) 未知版本必须原样保留
    unknown = {"__data": [{"a": 1}], "v": 3}
    _write_json(cache_file, {"fin_600519": unknown})
    try:
        try:
            child._drop_fin_file("600519",
                                 expected_hash=child._fingerprint(unknown["__data"]),
                                 expected_fetched_at=None)
        except TypeError:
            child._drop_fin_file("600519")
        out["unknown_error"] = ""
    except Exception as exc:
        out["unknown_error"] = repr(exc)
    out["unknown_after"] = _read_json(cache_file).get("fin_600519")
    # 2) 只读状态不得删除
    old = {"pe": 99.0}
    _write_json(cache_file, {"industry_pe_600519": {"__data": old,
                                                   "fetched_at": time.time() - 5}})
    child._enter_cache_readonly("test_readonly")
    try:
        try:
            child._drop_industry_pe_file("600519",
                                         expected_hash=child._envelope.data_hash(old))
        except TypeError:
            child._drop_industry_pe_file("600519")
        out["readonly_error"] = ""
    except Exception as exc:
        out["readonly_error"] = repr(exc)
    out["readonly_enabled"] = child.cache_readonly_state()["enabled"]
    out["readonly_after"] = _read_json(cache_file).get("industry_pe_600519")
    out["readonly_stats"] = child.cache_write_stats()["readonly"]
    _write_json(result_path, out)


class TestT24ReadonlyAndUnknownVersion(MultiProcessBase):
    def test_delete_cannot_bypass_readonly_or_remove_unknown_version(self):
        result_path = os.path.join(self.tmp.name, "t24.json")
        ctx = mp.get_context("fork")
        p = ctx.Process(target=_guarded_delete_proc,
                        args=(d._CACHE_FILE, result_path))
        p.start()
        p.join(30)
        self.assertEqual(p.exitcode, 0)
        out = _read_json(result_path)
        self.assertEqual(out["unknown_error"], "")
        self.assertEqual(out["unknown_after"], {"__data": [{"a": 1}], "v": 3},
                         "未知版本条目不得被删除函数自动删除")
        self.assertEqual(out["readonly_error"], "")
        self.assertTrue(out["readonly_enabled"])
        self.assertEqual(out["readonly_after"],
                         {"__data": {"pe": 99.0},
                          "fetched_at": out["readonly_after"]["fetched_at"]},
                         "只读状态下删除函数不得写盘")
        self.assertGreaterEqual(out["readonly_stats"], 1,
                                "只读拒绝必须计入可观测统计")
