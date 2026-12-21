"""极简 WebSocket 客户端（RFC 6455 客户端侧），只服务于 CDP。

## 为什么自己写

星驰（`admin/platform/xingchi`）原本用 `playwright` 当 CDP 客户端。但引入
playwright 只为了「连并发命令、点个鼠标」，却要给主仓加一个几十 MB 的依赖，
不划算。所以这里用标准库实现了 RFC 6455 的客户端子集：

  · 握手（带 `Sec-WebSocket-Key` 校验）
  · 文本帧收发（客户端侧必须掩码，这里如实掩）
  · 分片重组（CDP 大消息会分片）
  · ping → 自动回 pong；close → 优雅收尾

不支持：二进制帧的语义解析（CDP 用文本）、扩展（permessage-deflate）、服务端角色。

## 为什么放在 `admin/platform/` 根目录而不是某个平台目录里

`admin/platform/browser_cdp.py` 要用它，而那个模块被**两个平台共用**（星驰建号、
AStudio 本地授权网关）。长在星驰目录里的话，AStudio 就成了「平台目录之间互相
import」：星驰被裁剪时 AStudio 的浏览器授权会连带失效。这个文件只依赖标准库，
和 `registry.py` / `dispatch.py` 一样属于平台层公共件，两边都只是「用一下」。

原路径 `admin/platform/xingchi/core/ws.py` 保留了一个 re-export 壳，别删 ——
星驰的 `core/cdp.py` 与测试还从那取 `WebSocket`。
"""
from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
import urllib.parse

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

_OP_CONT = 0x0
_OP_TEXT = 0x1
_OP_BIN = 0x2
_OP_CLOSE = 0x8
_OP_PING = 0x9
_OP_PONG = 0xA


class WebSocketError(RuntimeError):
    pass


class WebSocket:
    """阻塞式客户端。够用就好：CDP 的调用是一条请求一条响应。"""

    def __init__(self, url: str, *, timeout: float = 30.0):
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("ws", "wss"):
            raise WebSocketError(f"不支持的 scheme：{parsed.scheme}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        raw = socket.create_connection((host, port), timeout=timeout)
        if parsed.scheme == "wss":
            ctx = ssl.create_default_context()
            raw = ctx.wrap_socket(raw, server_hostname=host)
        self._sock = raw
        self._sock.settimeout(timeout)
        self._buf = b""
        self.closed = False
        self._handshake(host, port, path)

    # ---- 握手 ----
    def _handshake(self, host: str, port: int, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        headers = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}:{port}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
            # 故意不发 Origin：Chromium 的 DevTools 端点会拿 Origin 做 DNS-rebinding
            # 防护，带了不在白名单里的 Origin 直接回 403。浏览器/Playwright 都不发。
            "",
            "",
        ]
        self._sendall("\r\n".join(headers).encode())

        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise WebSocketError("握手期间连接被关闭")
            head += chunk
            if len(head) > 65536:
                raise WebSocketError("握手响应过大")
        header_part, self._buf = head.split(b"\r\n\r\n", 1)
        text = header_part.decode("latin-1")
        status = text.split("\r\n", 1)[0]
        if "101" not in status:
            raise WebSocketError(f"握手被拒：{status}")

        accept = ""
        for line in text.split("\r\n")[1:]:
            if line.lower().startswith("sec-websocket-accept:"):
                accept = line.split(":", 1)[1].strip()
        expect = base64.b64encode(
            hashlib.sha1((key + _GUID).encode()).digest()
        ).decode()
        if accept and accept != expect:
            raise WebSocketError("Sec-WebSocket-Accept 校验失败")

    # ---- 底层 ----
    def _sendall(self, data: bytes) -> None:
        self._sock.sendall(data)

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise WebSocketError("连接已关闭")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    # ---- 帧 ----
    def send(self, text: str) -> None:
        payload = text.encode("utf-8")
        length = len(payload)
        header = bytearray()
        header.append(0x80 | _OP_TEXT)  # FIN + text
        mask_bit = 0x80
        if length < 126:
            header.append(mask_bit | length)
        elif length < 65536:
            header.append(mask_bit | 126)
            header += struct.pack("!H", length)
        else:
            header.append(mask_bit | 127)
            header += struct.pack("!Q", length)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sendall(bytes(header) + masked)

    def _send_control(self, opcode: int, payload: bytes = b"") -> None:
        header = bytearray()
        header.append(0x80 | opcode)
        header.append(0x80 | len(payload))
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sendall(bytes(header) + masked)

    def recv(self) -> str:
        """读一条完整消息（自动重组分片、回 pong）。"""
        parts: list[bytes] = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))

            if opcode == _OP_PING:
                self._send_control(_OP_PONG, payload)
                continue
            if opcode == _OP_PONG:
                continue
            if opcode == _OP_CLOSE:
                self._send_control(_OP_CLOSE, payload[:2])
                self.closed = True
                raise WebSocketError("对端关闭了连接")
            if opcode in (_OP_TEXT, _OP_BIN, _OP_CONT):
                parts.append(payload)
                if fin:
                    return b"".join(parts).decode("utf-8", "replace")

    def close(self) -> None:
        if self.closed:
            return
        try:
            self._send_control(_OP_CLOSE)
        except Exception:  # noqa: BLE001
            pass
        try:
            self._sock.close()
        except Exception:  # noqa: BLE001
            pass
        self.closed = True
