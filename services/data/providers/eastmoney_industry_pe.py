# -*- coding: utf-8 -*-
"""东方财富行业 PE 三步链 Provider（S3-5A）。

迁移前，这条链整个躺在 `data_service.get_industry_pe()` 的 `fetch()` 闭包里：
三次 `requests.get`、三次 `.json()`、三次 `return None`，最后一句
`except Exception: return None`。结果是——不管失败发生在哪一步，上层都只看到
"没有值"，只能统一降级到静态表，页面写"行业 PE 不可用"。没人能回答
"到底是这只票没有行业、行业搜不到板块、还是板块 PE 接口 500"。

这里把三步链原样搬进 Provider，职责仍然只有请求 / 解析 / 报告来源，
缓存、静态降级、业务字段仍由 `data_service.get_industry_pe()` 负责。

## 三步链（S3-0 真实报文，tests/fixtures/s3_0/em_industry_pe_step*.raw）

```
第 1 步  个股 → 行业名
  GET https://push2.eastmoney.com/api/qt/stock/get
      secid=1.600519  fields=f57,f127
  → data.f127 = "白酒Ⅱ"        （空字符串 / 缺失 / null 都不是有效行业）

第 2 步  行业名 → 板块代码
  GET https://searchapi.eastmoney.com/api/suggest/get
      input=白酒Ⅱ  type=14  count=5
  → QuotationCodeTable.Data[].Code = "BK1277"   （只认 BK 开头的 Code）

第 3 步  板块代码 → 动态 PE
  GET https://push2.eastmoney.com/api/qt/ulist.np/get
      secids=90.BK1277  fields=f12,f14,f9
  → data.diff[0].f9 = 2274  → PE = 2274 / 100 = 22.74
```

## ⚠️ 单位：f9 在两个接口里不是一个口径

- **本 Provider（ulist.np）**：f9 是放大 100 倍的整数口径（2274 = 22.74 倍）。
  除以 100 只在这里做一次，`F9_SCALE = 100`，不在别处再除、也不漏除。
- **clist 板块估值接口**：f9 已经是 PE 倍数本身。
  两个接口的 f9 绝不能当成同一个单位，更不能互相顶替。

## 状态语义（三步链每一步都能定位）

| 事实 | 状态 | error.step | 是否降级静态表 |
| --- | --- | --- | --- |
| 三步走完且 PE 合法 | success | — | 否 |
| 某一步接口正常，但没有需要的结果 | empty | 1/2/3 | 是 |
| HTTP 非 200 / 超时 / 网络错 / JSON 坏 / 结构错 | failed | 1/2/3 | 是 |

`error` 结构（ProviderStepError.to_error）：

```python
{"type": "ProviderStepError", "provider": "eastmoney_industry_pe",
 "message": "第 3 步 HTTP 500", "step": 3, "field": "",
 "http_status": 500, "url": "...", "cause": "..."}
```

分界线的取舍（有意为之，测试锁定）：

- `data` 为 null / `{}`：**empty** —— 接口答了，但没有这个数据。
- `f127` 键存在但为 null / `""` / `"-"`：**empty** —— 行业未知，不是接口坏。
- `f127` 键整个不存在：**empty + field=f127** —— 仍然"接口正常但无行业字段"，
  不让它变成 failed，否则会把"这只票没有行业"误报成网络故障。
- `diff` 为 null / `[]`：**empty**；`diff` 不是列表、元素不是对象：**failed**（结构错）。
- 记录里**没有 f9 键**：**failed + field=f9**（报文本该有这段结构，缺了就是格式问题）。
- `f9` 为 null：**empty + field=f9**（有记录、无 PE 值）。
- `f14`/`f12` 返回的板块与请求不一致：**failed**，带 expected/actual ——
  宁可失败，也不能拿别的板块 PE 冒充。

## 不做的事

- 不做缓存：`industry_pe_{code}` / 3600 s TTL 仍在 `_cached_get`。
- 不碰静态表：`INDUSTRY_PE_MAP` 的数值、`source=static_map` / `is_static=True`
  语义完全不动；Provider 成功也不代表静态值可以标成实时。
- 不给 asof 编时间：接口不返回行业 PE 的时间，`asof` 留空字符串，
  时间由缓存层按"这次抓取时刻"标注，不在这里拿 now 顶替。
- 不做模糊匹配：第二步仍沿用旧规则（候选顺序里第一个 `BK` 开头），
  只是把"选了谁、为什么"记进 `notes`。
"""

import math

import requests

from ..base import Provider
from ..exceptions import ProviderFormatError, ProviderStepError
from ..normalizers import secid

PROVIDER_NAME = "eastmoney_industry_pe"

STEP1_URL = "https://push2.eastmoney.com/api/qt/stock/get"
STEP2_URL = "https://searchapi.eastmoney.com/api/suggest/get"
STEP3_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"

#: 第 3 步 f9 的放大倍数（2274 → 22.74）。只在这里使用一次。
F9_SCALE = 100

# 注：这里**不再**定义"行业 PE 上限"。r1 曾用 PE_SANE_MAX=500 判缓存有效性，
# 结果把合法的 550.01 也当成坏值（f9=55001）。有效性的正确做法是核对
# pe 与 pe_raw/f9_scale 的口径是否一致（见 data_service._industry_pe_provenance_ok），
# 而不是拿一个经验数字当接口合法性上界。

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"),
    "Referer": "https://quote.eastmoney.com/",
}


def _fail(step, message, *, field="", http_status=None, url="", cause=None,
          error_type="ProviderFormatError", extra=None):
    return ProviderStepError(PROVIDER_NAME, message, step=step, field=field,
                             http_status=http_status, url=url, cause=cause,
                             status="failed", error_type=error_type, extra=extra)


def _empty(step, message, *, field="", extra=None):
    """这一步正常响应，但没有需要的结果 —— empty 不是 failed。"""
    return ProviderStepError(PROVIDER_NAME, message, step=step, field=field,
                             status="empty", error_type="ProviderStepEmpty",
                             extra=extra)


def _finite_number(value, *, step, field):
    """把 f9 转成有限 float；布尔、非数字字符串、NaN/Inf/溢出全部拒绝。"""
    if isinstance(value, bool):
        raise _fail(step, f"field={field} 是布尔值：{value!r}", field=field)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise _fail(step, f"field={field} 是空字符串", field=field)
        try:
            num = float(text)
        except ValueError:
            raise _fail(step, f"field={field} 不是数值：{value!r}", field=field)
        except OverflowError:
            # "1e9999" 这类会转成 inf（下面被 isfinite 拦住）；极长数字串可能直接溢出
            raise _fail(step, f"field={field} 不是有限数值：{value!r}"[:200], field=field)
    elif isinstance(value, (int, float)):
        try:
            num = float(value)
        except OverflowError:
            # 10**400 这类整数：float() 直接抛 OverflowError，不能被当成"未知异常"逃逸，
            # 必须归因到第 3 步、field=f9
            raise _fail(step, f"field={field} 超出浮点范围（极大的整数）：{str(value)[:40]}…",
                        field=field)
    else:
        raise _fail(step, f"field={field} 类型不支持：{type(value).__name__}", field=field)
    if not math.isfinite(num):
        raise _fail(step, f"field={field} 不是有限数值：{value!r}", field=field)
    return num


# ---------------------------------------------------------------- 逐步解析
def parse_step1_stock(raw):
    """第 1 步：个股快照 → 行业名称（f127）。"""
    if not isinstance(raw, dict):
        raise _fail(1, f"响应不是 JSON 对象：{type(raw).__name__}", url=STEP1_URL)
    data = raw.get("data")
    if data is None or data == {}:
        raise _empty(1, "第 1 步接口正常响应，但 data 为空（没有返回行业信息）")
    if not isinstance(data, dict):
        raise _fail(1, f"data 不是对象：{type(data).__name__}", url=STEP1_URL)
    if "f127" not in data:
        raise _empty(1, "第 1 步响应缺少 f127 字段，无法确定所属行业",
                     field="f127", extra={"field_present": False})
    name = data.get("f127")
    if name is None:
        raise _empty(1, "f127 为 null，无法确定所属行业", field="f127")
    if not isinstance(name, str):
        raise _fail(1, f"f127 类型非法：{type(name).__name__}", field="f127")
    text = name.strip()
    if not text or text == "-":
        raise _empty(1, f"f127 为空字符串（{name!r}），不是有效行业名", field="f127")
    return text


def parse_step2_suggest(raw, industry):
    """第 2 步：suggest 搜索 → 板块代码（BKxxxx）+ 选择依据。"""
    if not isinstance(raw, dict):
        raise _fail(2, f"响应不是 JSON 对象：{type(raw).__name__}", url=STEP2_URL)
    table = raw.get("QuotationCodeTable")
    if table is None:
        raise _fail(2, "响应缺少 QuotationCodeTable 节点", url=STEP2_URL)
    if not isinstance(table, dict):
        raise _fail(2, f"QuotationCodeTable 不是对象：{type(table).__name__}", url=STEP2_URL)
    data = table.get("Data")
    if data is None:
        raise _empty(2, f"行业 {industry!r} 的候选列表为 null",
                     extra={"industry": industry, "candidates": 0})
    if not isinstance(data, list):
        raise _fail(2, f"候选列表结构非法：{type(data).__name__}", url=STEP2_URL)
    if not data:
        raise _empty(2, f"行业 {industry!r} 的候选列表为空",
                     extra={"industry": industry, "candidates": 0})
    rows = [it for it in data if isinstance(it, dict)]
    codes = [str(it.get("Code") or "") for it in rows]
    bk_rows = [it for it in rows if str(it.get("Code") or "").startswith("BK")]
    if not bk_rows:
        raise _empty(2, f"行业 {industry!r} 的 {len(rows)} 个候选中没有 BK 板块代码",
                     extra={"industry": industry, "candidates": len(rows),
                            "codes": codes[:10]})
    chosen = bk_rows[0]
    code = str(chosen.get("Code") or "").strip()
    if len(code) <= 2:
        raise _fail(2, f"BK 板块代码不完整：{code!r}", field="Code", url=STEP2_URL)
    return {
        "bk_code": code,
        "industry": industry,
        "candidates": len(rows),
        "bk_candidates": [str(it.get("Code") or "") for it in bk_rows],
        # 旧规则就是"候选顺序里第一个 BK"，这里不改匹配算法，只记录依据
        "selected_reason": "first_bk" if len(bk_rows) > 1 else "only_bk",
        "selected_name": str(chosen.get("Name") or ""),
    }


def parse_step3_ulist(raw, expected_bk):
    """第 3 步：板块列表 → 动态 PE。f9/100 只在这里做一次。"""
    if not isinstance(raw, dict):
        raise _fail(3, f"响应不是 JSON 对象：{type(raw).__name__}", url=STEP3_URL)
    data = raw.get("data")
    if data is None or data == {}:
        raise _empty(3, "第 3 步接口正常响应，但 data 为空（没有板块 PE）")
    if not isinstance(data, dict):
        raise _fail(3, f"data 不是对象：{type(data).__name__}", url=STEP3_URL)
    diff = data.get("diff")
    if diff is None:
        raise _empty(3, f"请求 {expected_bk} 时 diff 为 null")
    if not isinstance(diff, list):
        raise _fail(3, f"diff 结构非法：{type(diff).__name__}", url=STEP3_URL)
    if not diff:
        raise _empty(3, f"请求 {expected_bk} 时 diff 为空列表",
                     extra={"expected": expected_bk})
    rows = [it for it in diff if isinstance(it, dict)]
    if not rows:
        raise _fail(3, "diff 的元素不是对象", url=STEP3_URL)
    target = next((it for it in rows if str(it.get("f12") or "") == expected_bk), None)
    if target is None:
        actual = [str(it.get("f12") or "") for it in rows][:10]
        raise _fail(3, f"返回板块代码与请求不一致：请求 {expected_bk}，实际 {actual}",
                    field="f12", url=STEP3_URL,
                    extra={"expected": expected_bk, "actual": actual})
    if "f9" not in target:
        raise _fail(3, f"板块 {expected_bk} 的记录缺少 f9 字段", field="f9")
    raw_f9 = target.get("f9")
    if raw_f9 is None:
        raise _empty(3, f"板块 {expected_bk} 的 f9 为 null（没有可用 PE）", field="f9")
    value = _finite_number(raw_f9, step=3, field="f9")
    pe = value / F9_SCALE                      # ← 唯一一次单位换算
    if pe <= 0:
        raise _empty(3, f"板块 {expected_bk} 的 f9={raw_f9} 归一化后 PE={pe} 非正，按现有规则不可用",
                     field="f9", extra={"raw_f9": raw_f9, "pe": pe})
    return {
        "pe": round(pe, 2),
        "pe_raw": raw_f9,
        "f9_scale": F9_SCALE,
        "bk_code": expected_bk,
        "industry": None,                      # 由调用方补（本函数不关心上一步）
        "bk_name": str(target.get("f14") or ""),
    }


class EastMoneyIndustryPEProvider(Provider):
    """三步链 Provider：`fetch(stock_code)` → ProviderResult。

    成功时 `result.data = {pe, industry, bk_code, pe_raw, f9_scale, candidates, ...}`，
    `pe` 已按 f9/100 归一化；`asof` 为空串（接口不给时间）。
    """

    name = PROVIDER_NAME
    kind = "valuation"
    timeout = 6.0

    # ---- HTTP ----
    def _get(self, url, params, step, referer=None):
        headers = dict(HEADERS)
        if referer:
            headers["Referer"] = referer
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=self.timeout)
        except requests.Timeout as e:
            raise _fail(step, f"第 {step} 步请求超时（{self.timeout}s）", url=url,
                        cause=e, error_type="ProviderTimeout")
        except requests.RequestException as e:
            raise _fail(step, f"第 {step} 步请求失败：{type(e).__name__}", url=url,
                        cause=e, error_type="ProviderNetworkError")
        if resp.status_code != 200:
            raise _fail(step, f"第 {step} 步 HTTP {resp.status_code}",
                        http_status=resp.status_code, url=url,
                        error_type="ProviderHttpError")
        try:
            return resp.json()
        except ValueError as e:
            raise _fail(step, f"第 {step} 步 JSON 解析失败", url=url, cause=e)

    # ---- 三步编排 ----
    def request(self, stock_code):
        code = str(stock_code or "").strip()
        try:
            sid = secid(code, kind="stock")     # 市场判定唯一来源，北交所由 normalizers 负责
        except ValueError as e:
            raise ProviderFormatError(PROVIDER_NAME, f"非法股票代码：{stock_code!r}（{e}）")

        raw1 = self._get(STEP1_URL, {"secid": sid, "fields": "f57,f127"}, 1)
        industry = parse_step1_stock(raw1)

        raw2 = self._get(STEP2_URL,
                         {"input": industry, "type": "14", "count": "5"}, 2,
                         referer="https://quote.eastmoney.com/")
        step2 = parse_step2_suggest(raw2, industry)

        raw3 = self._get(STEP3_URL,
                         {"secids": f"90.{step2['bk_code']}", "fields": "f12,f14,f9"}, 3)
        return {
            "stock_code": code,
            "secid": sid,
            "step1": raw1,
            "step2": raw2,
            "step3": raw3,
            "industry": industry,
            "bk_code": step2["bk_code"],
            "candidates": step2["candidates"],
            "bk_candidates": step2["bk_candidates"],
            "selected_reason": step2["selected_reason"],
            "selected_name": step2["selected_name"],
        }

    # ---- 解析 ----
    def normalize(self, raw, stock_code=None):
        if not isinstance(raw, dict) or "step3" not in raw:
            raise ProviderFormatError(self.name, "三步链结果结构缺失（缺 step3 原始报文）")
        step3 = parse_step3_ulist(raw["step3"], raw["bk_code"])
        data = {
            "pe": step3["pe"],
            "industry": raw["industry"],
            "bk_code": step3["bk_code"],
            "bk_name": step3["bk_name"],
            "pe_raw": step3["pe_raw"],
            "f9_scale": step3["f9_scale"],
            "candidates": raw.get("candidates"),
            "selected_reason": raw.get("selected_reason"),
            "secid": raw.get("secid"),
        }
        extra = {
            "notes": [
                f"step1:{raw.get('industry')}",
                f"step2:{raw.get('bk_code')}",
                "f9_scale:100",
                f"raw_f9:{step3['pe_raw']}",
            ],
            "steps_done": 3,
        }
        return data, "", extra
