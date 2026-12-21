"""兼容壳：WebSocket 客户端已迁到 `admin/platform/cdp_ws.py`。

## 为什么留着这个文件

WebSocket 客户端现在被**两个平台共用**（星驰建号 + AStudio 本地授权网关），
而它本来长在星驰目录里 —— 那会让 `admin/platform/browser_cdp.py`（公共层）
反过来 import 一个平台目录。迁到平台层公共件之后，这里只留 re-export：

* 星驰自己的 `core/cdp.py` 与测试仍然 `from ...core.ws import WebSocket`，
  不用改一行；
* 真要删这个壳，得先把那些导入一起改掉 —— 现在没有收益，不如留着。

实现、行为、帧细节全部在 `admin/platform/cdp_ws.py`，本文件**不要**再长逻辑。
"""
from __future__ import annotations

from admin.platform.cdp_ws import WebSocket, WebSocketError

__all__ = ["WebSocket", "WebSocketError"]
