"""DuMate 协议层（端点 / 设备身份 / 模型目录 / wire-fix / HTTP 客户端）。

这一层**不 import `admin` 的任何业务模块**（只有 `client.py` 按需懒加载
`admin.http_keepalive`），所以离线单测可以直接跑，不需要数据库。
"""
