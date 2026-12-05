# -*- coding: utf-8 -*-
"""S3-6 静态验收回归：生产代码不得再出现 Mock 生成/随机/旧开关。"""
import pathlib
import unittest

from scripts.audit_s3_6_static import PROD, audit

ROOT = pathlib.Path(__file__).resolve().parents[1]


class StaticAuditTest(unittest.TestCase):
    def test_production_files_have_no_forbidden_symbols(self):
        problems = []
        for rel in PROD:
            problems.extend(audit(str(ROOT / rel)))
        self.assertEqual(problems, [])

    def test_audit_catches_injected_mock(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False,
                                         encoding="utf-8") as f:
            f.write("import random\n\ndef _mock_sector_flow():\n    return random.random()\n")
            path = f.name
        try:
            problems = audit(path)
        finally:
            pathlib.Path(path).unlink()
        self.assertTrue(any("_mock_sector_flow" in p for p in problems))
        self.assertTrue(any("random" in p for p in problems))


if __name__ == "__main__":
    unittest.main()
