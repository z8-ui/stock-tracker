# -*- coding: utf-8 -*-
"""政策公告检索的「网络集成」测试（默认不跑）。

为什么单独放一个文件：
  `tests/test_policy_auto_analysis.py` 里的 API 用例已经改成打桩
  `policy_live.search_with_status()`，那条是**确定性单测**，离线必过；
  本文件测的是真实上游（东财公告/快讯）的可用性，属于环境验证，不是业务逻辑验证。

运行方式：
    RUN_NETWORK_TESTS=1 python3 -m unittest tests.test_policy_live_network -v

默认（不设 RUN_NETWORK_TESTS）会以明确原因 skip，CI 摘要里应显示
"network integration not run"，不得当成 PASS 统计。
"""
import os
import unittest

import policy_live


NETWORK_ENABLED = os.environ.get("RUN_NETWORK_TESTS") == "1"
SKIP_REASON = ("network integration not run：需要真实外网（东财公告/快讯），"
               "设置 RUN_NETWORK_TESTS=1 才执行；不计入 PR 离线测试通过数")


@unittest.skipUnless(NETWORK_ENABLED, SKIP_REASON)
class TestPolicyLiveNetwork(unittest.TestCase):
    CODE = "600519"
    NAME = "贵州茅台"
    INDUSTRY = "白酒"

    def test_search_with_status_shape(self):
        items, status, detail = policy_live.search_with_status(
            self.CODE, self.NAME, self.INDUSTRY, limit=5,
            profile={"code": self.CODE, "name": self.NAME,
                     "industry": self.INDUSTRY, "keywords": [self.INDUSTRY]})
        self.assertIsInstance(items, list)
        self.assertIn(status, ("success", "empty", "partial", "failed"))
        self.assertIsInstance(detail, dict)
        # 上游整体不可用时 status 会是 failed，这是真实结果，允许；
        # 但只要给了条目，就必须带标题，不能是空壳
        for it in items:
            self.assertTrue((it.get("title") or "").strip(), it)

    def test_search_is_bounded(self):
        items, _status, _detail = policy_live.search_with_status(
            self.CODE, self.NAME, self.INDUSTRY, limit=3,
            profile={"industry": self.INDUSTRY})
        self.assertLessEqual(len(items), 3)


if __name__ == "__main__":
    unittest.main()
