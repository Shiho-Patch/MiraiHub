"""把账号的 accessToken 写回客户端，让 LobsterAI 以该号身份运行。

## 写的是哪一行

`lobsterai.sqlite` → `kv` 表 → `key='auth_tokens'` 的 `value`：

    {"accessToken":"eyJ…","refreshToken":"eyJ…"}

客户端启动时读它初始化登录态。所以「注入」= 替换这一行的 accessToken /
refreshToken 两个键，**其它键一律不动**（`auth_user` 也要一起换，否则面板
会显示上一个号的手机号 —— 这是最容易漏的一处）。

## 三个硬约束

1. **必须先备份。** 备份文件名 `<db>.wb2api.bak`，只备份一次（不覆盖更早的
   原始版本，否则第二次注入就把「原始状态」丢了）。
2. **客户端在跑时不要写。** SQLite 单写者：客户端持有写锁时写入会 `database
   is locked`，或更糟 —— 客户端内存态覆盖回去，用户看到「改了没生效」。
   这里用 `-wal` 文件是否长时间不变来判断「大概没在跑」，并在返回值里
   如实告诉调用方。
3. **写完要清 kv 之外的缓存键。** `startup_auth_cache_v1` 是上次的模型目录
   快照，不清的话客户端启动时可能先按旧号的目录渲染一帧。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3

logger = logging.getLogger("admin.platform.lobsterai.inject")

#: 注入时要一起更新的 kv 键（顺序即依赖）
KV_TOKENS = "auth_tokens"
KV_USER = "auth_user"
#: 上次登录的模型目录快照 —— 换号后必须清掉
KV_CACHE_KEYS = ("startup_auth_cache_v1",)


def _db_path(data_dir: str = "") -> str:
    from admin.platform.lobsterai.core import paths

    if data_dir:
        return paths.sqlite_file(data_dir)
    dirs = paths.data_dir_candidates()
    return paths.sqlite_file(dirs[0]) if dirs else ""


def _backup(path: str) -> str:
    """只备份一次：`.wb2api.bak` 存在就不再覆盖。"""
    backup = path + ".wb2api.bak"
    if os.path.isfile(backup):
        return backup
    try:
        shutil.copy2(path, backup)
    except OSError as exc:
        raise RuntimeError("备份失败：%s" % str(exc)[:120]) from exc
    return backup


def _client_running(path: str) -> bool:
    """粗略判断客户端是否在跑：`-wal` 文件在最近 10 秒内被改过。"""
    wal = path + "-wal"
    if not os.path.isfile(wal):
        return False
    try:
        import time

        return (time.time() - os.path.getmtime(wal)) < 10
    except OSError:
        return False


def inject_account(db, account, *, data_dir: str = "") -> dict:
    """把该账号的凭证写进客户端库。返回结构化结果（**不抛异常**给前端）。"""
    from admin.platform.lobsterai.services import accounts as la

    data = la.credentials_of(account)
    token = la.token_of(data)
    if not token:
        return {"ok": False, "reason": "账号没有 accessToken，无法注入"}
    path = _db_path(data_dir)
    if not path or not os.path.isfile(path):
        return {"ok": False,
                "reason": "找不到客户端数据库（%s）" % (path or "未定位")}
    if _client_running(path):
        return {"ok": False, "running": True,
                "reason": ("LobsterAI 似乎正在运行（lobsterai.sqlite-wal "
                           "刚被写过）。请先完全退出客户端再注入，"
                           "否则写入会被客户端内存态覆盖。")}
    try:
        backup = _backup(path)
    except RuntimeError as exc:
        return {"ok": False, "reason": str(exc)}

    payload = {"accessToken": token}
    refresh = la.refresh_token_of(data)
    if refresh:
        payload["refreshToken"] = refresh
    user = {}
    for source, target in (("user_id", "userId"), ("yid", "yid"),
                           ("phone", "phone"), ("nickname", "nickname"),
                           ("account_mode", "accountMode")):
        value = data.get(source)
        if value not in (None, ""):
            user[target] = str(value)

    try:
        con = sqlite3.connect(path, timeout=10)
    except sqlite3.Error as exc:
        return {"ok": False, "reason": "打开数据库失败：%s" % str(exc)[:120]}
    written: list[str] = []
    try:
        with con:
            con.execute(
                "insert into kv(key, value) values(?, ?) "
                "on conflict(key) do update set value=excluded.value",
                (KV_TOKENS, json.dumps(payload, ensure_ascii=False)))
            written.append(KV_TOKENS)
            if user:
                con.execute(
                    "insert into kv(key, value) values(?, ?) "
                    "on conflict(key) do update set value=excluded.value",
                    (KV_USER, json.dumps(user, ensure_ascii=False)))
                written.append(KV_USER)
            for key in KV_CACHE_KEYS:
                con.execute("delete from kv where key=?", (key,))
                written.append("%s(cleared)" % key)
    except sqlite3.Error as exc:
        return {"ok": False, "backup": backup,
                "reason": "写入失败：%s" % str(exc)[:160]}
    finally:
        con.close()

    logger.info("LobsterAI 注入完成 acc=%s keys=%s", account.id, written)
    return {"ok": True, "path": path, "backup": backup,
            "written": written,
            "account": account.name,
            "summary": "已写入客户端凭证（重启 LobsterAI 生效）"}
