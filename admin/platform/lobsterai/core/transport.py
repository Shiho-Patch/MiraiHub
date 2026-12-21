"""出站传输层：让 LobsterAI 的握手和官方客户端同栈。

## 为什么必须换掉 urllib

官方客户端的模型请求由 Electron 主进程 `net.fetch`（BoringSSL）发出，握手特征：

* ALPN 只给 `h2`、`http/1.1`，实际跑 HTTP/2；
* Chromium 的 cipher 顺序与扩展顺序（JA3/JA4 就是按这个算的）；
* 连接复用（一次 TLS 之后同一个 origin 反复走同一条 h2 连接）。

`urllib` + OpenSSL 1.1.1 的握手是另一套：TLS 1.3 扩展集合不同、没有 h2、每条请求
基本都要新建连接。**UA 写着 Electron、握手却是 Python**——在风控眼里这比不写 UA
更显眼：它同时是「伪装」和「脚本」两个标签。

`curl_cffi` 用 libcurl-impersonate 把 Chrome 的 ClientHello 与 HTTP/2 帧序一起复刻，
`chrome150` 正好对上客户端内置的 `Chrome/150.0.7871.250`。

## 开关

* 默认：装了 `curl_cffi` 就用它；
* `LOBSTERAI_TRANSPORT=urllib` 强制回退（排障用）；
* `LOBSTERAI_TLS_PROFILE=chrome131` 之类可改指纹档位。
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger("admin.platform.lobsterai.transport")

#: 与 `LobsterAI.exe` 内 `Chrome/150.0.7871.250` 对齐
DEFAULT_PROFILE = "chrome150"

try:  # 可选依赖：没装就退回 urllib，不影响平台可用性
    from curl_cffi import requests as _cffi
except Exception:  # noqa: BLE001
    _cffi = None

_SESSION = None
_ANNOUNCED = False


def enabled() -> bool:
    """默认开；`LOBSTERAI_TRANSPORT=urllib` 关掉。"""
    flag = os.environ.get("LOBSTERAI_TRANSPORT", "").strip().lower()
    if flag in ("urllib", "0", "off", "false", "no"):
        return False
    return _cffi is not None


def profile() -> str:
    return (os.environ.get("LOBSTERAI_TLS_PROFILE", "").strip()
            or DEFAULT_PROFILE)


def session():
    """进程内复用一个 Session —— 连接复用本身就是客户端特征。"""
    global _SESSION, _ANNOUNCED
    if _SESSION is None:
        _SESSION = _cffi.Session(impersonate=profile())
    if not _ANNOUNCED:
        _ANNOUNCED = True
        logger.info("LobsterAI 出站传输：curl_cffi impersonate=%s（HTTP/2 + Chromium JA3/JA4）",
                    profile())
    return _SESSION


class CurlStream:
    """把 curl_cffi 的 chunk 流适配成 urllib 那种「逐行 + close()」。

    `open_stream` / `aggregate_sse` 里都是 `for raw in response:` 再
    `response.close()`，这里保持同一套接口，两处调用点一行都不用改。
    """

    __slots__ = ("_response", "_iterator")

    def __init__(self, response):
        self._response = response
        self._iterator = self._lines()

    def _lines(self):
        buf = b""
        try:
            for chunk in self._response.iter_content():
                if not chunk:
                    continue
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    yield line + b"\n"
            if buf:
                yield buf + b"\n"
        except Exception:  # noqa: BLE001 - 断流由上层判 error/aborted
            if buf:
                yield buf + b"\n"
            raise

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._iterator)

    def close(self) -> None:
        try:
            self._response.close()
        except Exception:  # noqa: BLE001
            pass


def post_stream(url: str, headers: dict, body: bytes, timeout: float):
    """POST 并保持流。

    返回 `(status, error_text, stream)`：`status >= 400` 时 `stream is None`，
    `error_text` 是错误体（给 `_classify` 用）。异常（网络层）向上抛。
    """
    response = session().post(url, data=body, headers=headers, stream=True,
                              timeout=timeout, allow_redirects=False)
    if response.status_code >= 400:
        detail = ""
        try:
            # `stream=True` 时 `.text` 不会去拉 body，必须显式读 content，
            # 否则错误体永远是空串 —— 封禁详情（accountAccess）就丢了，
            # 上层只能看到一句「HTTP 403」。
            raw = response.content
            detail = raw.decode("utf-8", "replace") if raw else ""
        except Exception:  # noqa: BLE001
            pass
        try:
            response.close()
        except Exception:  # noqa: BLE001
            pass
        return response.status_code, detail, None
    return response.status_code, "", CurlStream(response)


def request_json(method: str, url: str, headers: dict, body: bytes | None,
                 timeout: float):
    """账号面用：返回 `(status, text)`，不抛 HTTP 错误。"""
    response = session().request(method.upper(), url, data=body, headers=headers,
                                 timeout=timeout, allow_redirects=False)
    try:
        return response.status_code, response.text or ""
    finally:
        try:
            response.close()
        except Exception:  # noqa: BLE001
            pass
