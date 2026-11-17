# -*- coding: utf-8 -*-
"""测试离线守卫：测试进程禁止访问真实网络（loopback 除外）。

S3-7A 实测背景：`_spawn_refresh` 的 SWR 后台线程如果在测试的 mock 撤销后才
完成，会真的打上游，并把它拿到的**真实行情**写进下一个用例的临时缓存文件，
表现为“Mock 守卫用例偶发返回真实数据”“文件回退用例偶发读不到快照”，
严重时线程占着缓存锁让整个套件变慢。

守卫只拦 `socket.socket.connect` 的非 loopback 目标：所有 HTTP 客户端最终都要
经过它；测试自己 patch 的 `requests.get` 等仍然照常工作（它们根本不会 connect）。

导入本模块即生效（进程级），`install()` 幂等，重复调用不会叠加 patch。
"""
import socket
from unittest import mock

_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "", None}


class NetworkBlocked(RuntimeError):
    """测试试图访问真实网络。"""


def _is_local(host):
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    if host in _LOCAL_HOSTS:
        return True
    return isinstance(host, str) and host.startswith("127.")


def _guarded_connect(original):
    def connect(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) and address else address
        if not _is_local(host):
            raise NetworkBlocked("测试禁止访问真实网络: %r" % (address,))
        return original(self, address, *args, **kwargs)
    return connect


_PATCHER = None


def install(testcase=None):
    """为当前用例启动守卫；返回 patcher。

    必须成对停止：传 testcase 时自动在其 cleanup 里停止（不要做成进程级，
    否则会误伤与缓存无关、确实需要联网的既有测试）。
    """
    global _PATCHER
    _PATCHER = mock.patch.object(socket.socket, "connect",
                                 _guarded_connect(socket.socket.connect))
    _PATCHER.start()
    if testcase is not None:
        testcase.addCleanup(_PATCHER.stop)
    return _PATCHER


def stop():
    """停止当前守卫（模块级 setUpModule/tearDownModule 用）。"""
    global _PATCHER
    if _PATCHER is not None:
        _PATCHER.stop()
        _PATCHER = None
