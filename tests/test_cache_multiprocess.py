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
