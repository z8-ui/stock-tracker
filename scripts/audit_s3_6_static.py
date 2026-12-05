#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S3-6 静态验收：生产代码不得再含造数/随机/旧 Mock 开关。

允许的防御性符号：`_has_mock_rows`、行级 `is_mock=False`、文案里的
`mock_rejected`。禁止的是可执行的 Mock 生成器、`random`、旧开关和假基准。
"""
import argparse
import ast
import json
import pathlib
import sys

PROD = [
    "data_service.py",
    "config.py",
    "routes.py",
    "services/data/exceptions.py",
    "services/data/providers/tencent.py",
]
FORBIDDEN_FUNCS = {"_mock_index_history", "_mock_sector_flow", "_mock_sector_valuation",
                   "_get_market_change"}
FORBIDDEN_NAMES = {"ALLOW_MOCK_FALLBACK", "SECTOR_LIST"}


def audit(path):
    src = pathlib.Path(path).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=path)
    problems = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in FORBIDDEN_FUNCS:
            problems.append(f"{path}:{node.lineno}: forbidden function {node.name}")
        if isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            problems.append(f"{path}:{node.lineno}: forbidden name {node.id}")
        if isinstance(node, ast.Attribute) and node.attr == "random":
            problems.append(f"{path}:{node.lineno}: forbidden random attribute")
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "random":
                    problems.append(f"{path}:{node.lineno}: forbidden import random")
        if isinstance(node, ast.ImportFrom) and node.module == "random":
            problems.append(f"{path}:{node.lineno}: forbidden from random import")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id == "_get_market_change":
            problems.append(f"{path}:{node.lineno}: forbidden _get_market_change call")
        # -0.5 / 默认价 2000 这类造值常量：只查数值常量，不查字符串/注释
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) \
                and isinstance(node.operand, ast.Constant) and node.operand.value == 0.5:
            problems.append(f"{path}:{node.lineno}: suspicious -0.5 default")
        if isinstance(node, ast.Constant) and type(node.value) in (int, float) \
                and node.value == 2000:
            problems.append(f"{path}:{node.lineno}: suspicious default 2000")
    return problems


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="*", default=PROD)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    files = args.files or PROD
    problems = []
    for f in files:
        problems.extend(audit(f))
    result = {"ok": not problems, "files": files, "problems": problems,
              "allowed_defensive_symbols": ["_has_mock_rows", "is_mock=False",
                                            "mock_rejected", "fetch_not_attempted"]}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("S3-6 static audit:", "PASS" if not problems else "FAIL")
        for p in problems:
            print("  -", p)
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
