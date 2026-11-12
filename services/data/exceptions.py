# -*- coding: utf-8 -*-
"""统一的数据源异常。

为什么单独定义：data_service 里原来一律 `except: return None`，
失败原因、数据源、是否超时全部丢失，页面只能显示"暂无数据"，
数据健康面板也分不清"源挂了"和"源返回空"。
这里把失败分成几类，Provider 层统一转换，调用方按类型决定降级策略。
"""


class ProviderError(Exception):
    """所有数据源错误的基类：带 provider / 原因 / 请求地址，可安全序列化进日志。"""

    status = "failed"

    def __init__(self, provider, message, *, url="", cause=None):
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.message = message
        self.url = url
        self.cause = cause

    def to_error(self):
        """给 ProviderResult.error 用的结构化描述（不含堆栈，避免把内部细节吐到页面）。"""
        return {
            "type": type(self).__name__,
            "provider": self.provider,
            "message": self.message,
            "url": self.url,
            "cause": f"{type(self.cause).__name__}: {self.cause}" if self.cause else "",
        }


class ProviderTimeout(ProviderError):
    """请求超时（可能是网络慢，也可能是数据源整体不可用）。"""


class ProviderNetworkError(ProviderError):
    """连接失败 / DNS / 连接被重置等，请求根本没拿到响应。"""


class ProviderFormatError(ProviderError):
    """拿到响应但结构不对（字段缺失、报文截断、JSON 解析失败）。"""


class ProviderEmpty(ProviderError):
    """请求成功但没有数据：空报文、零条记录。与"失败"区分，用于判断是否可用缓存。"""

    status = "empty"


class ProviderUnavailable(ProviderError):
    """数据源未注册 / 主动关闭（例如模拟兜底被 ALLOW_MOCK_FALLBACK 关掉）。"""

    status = "unavailable"


class ProviderStepError(ProviderError):
    """带"第几步"定位的数据源错误（S3-5 三步链）。

    为什么单独加一个类：行业 PE 是三步链（个股→行业名→板块码→板块 PE），
    原来一句 `except Exception: return None` 会把"第一步没有 f127"和
    "第三步 HTTP 500" 混成同一个 None，页面上只能看到"行业 PE 不可用"。
    这里让错误自带 step / field / http_status，供测试和上层诊断读取。

    status 可传 "empty"：表示这一步接口正常响应，但没有需要的结果
    （例如接口明确没有返回行业、候选里没有 BK 板块）。empty 不是 failed，
    不能被当成"网络失败"去重试或降级描述。
    """

    def __init__(self, provider, message, *, step=None, field="", http_status=None,
                 url="", cause=None, status="failed", error_type="", extra=None):
        super().__init__(provider, message, url=url, cause=cause)
        self.step = step
        self.field = field
        self.http_status = http_status
        self.status = status
        self.error_type = error_type or type(self).__name__
        self.extra = dict(extra or {})

    def to_error(self):
        d = super().to_error()
        d["type"] = self.error_type
        d["step"] = self.step
        d["field"] = self.field
        d["http_status"] = self.http_status
        d.update(self.extra)
        return d
