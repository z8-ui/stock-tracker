# S3-7B S2 — 回滚说明（r2 修订）

> 适用：基线 `9ded971` + S1-hardening `a30156b` + S2 r1 `459b825` + r2 本轮提交。
> 本轮只做本地整改，**没有**删除或迁移任何客户缓存。

## 1. 默认：只回滚代码，不碰缓存

v2 信封对旧代码兼容，回滚代码后缓存仍可读，不需要清缓存。

```bash
# 回到 S2 r1（保留 S1-hardening）
git checkout 459b825

# 或回到 S1 验收基线
git checkout 9ded971df3b40d2c19e93921a0a09ec4c8566376

# 或只撤销本轮 r2 提交
git revert --no-edit <r2-commit>
```

回滚后验证：

```bash
PYTHONPATH=/tmp/s3-7a-test-guard2 \
  python3 -m unittest tests.test_market_flow_fields tests.test_market_flow_date -q
git log --oneline -5
```

## 2. 不要直接读改写 `_data_cache.json`

**禁止**下面这种操作：

```text
读取 _data_cache.json → 删除某个键 → 把整个 JSON 写回
```

它会绕过 S3-7A 已验收的跨进程文件锁与原子替换：

- 与正在运行的请求并发时，可能把别人刚写入的键覆盖掉；
- 写一半崩溃会留下半截 JSON；
- 绕过 Mock/只读闩锁与事务边界。

## 3. 确实需要清理单个键时

只有在**停服维护**场景才允许，并且必须：

1. 先备份整个缓存文件；
2. 使用应用自己的线程锁 + `flock` + 原子保存，不手写 JSON；
3. 失败就放弃，不强行覆盖。

```bash
# 1) 停掉 web 进程后备份
cp _data_cache.json "_data_cache.json.bak-$(date +%Y%m%d%H%M%S)"
```

```python
# 2) 在项目根目录执行：复用 data_service 的事务机制
import data_service as d

with d._CACHE_LOCK:                 # 进程内锁
    with d._cache_file_lock():      # 跨进程 flock
        cache = d._load_cache()     # 损坏会抛 CacheCorrupt，不要吞掉
        if "market_flow" in cache:
            cache.pop("market_flow")
            if not d._save_cache(cache):   # 临时文件 + fsync + os.replace
                raise SystemExit("cache save failed; 原文件未动，保留备份")
```

注意：

- 这是**运维兜底**，不是本轮授权内的批量迁移；
- 不要删除整个 `_data_cache.json`，也不要遍历删除多个键；
- 若 `_load_cache()` 报 `CacheCorrupt`，按 S3-7A 的只读保护流程处理，不要覆盖。

## 4. v1 旧缓存

- v1 `market_flow` 条目不需要手工迁移；
- 下一次自然刷新会写成 v2；
- 回滚代码也不会删除 v1 或 v2 条目。

## 5. 本轮边界

- 未推送 GitHub、未合并 main、未部署；
- 未启用多 worker；
- 未修改 `cache_envelope.py`、schema、hash 或 scoped key 规则；
- 未对客户缓存做任何写操作。
