"""本机客户端（WorkBuddy / CodeBuddy）的登录态目录口径 —— 全项目只有这一份。

## 为什么单拎出来（2026-12-12，#191）

WorkBuddy **5.13** 把「当前登录态」搬了家：

    %USERPROFILE%\\.workbuddy\\auth                          ← 新（5.13+，当前登录账号）
    %LOCALAPPDATA%\\CodeBuddyExtension\\Data\\Public\\auth    ← 旧（5.12 及以前）

旧目录**不会删**，但也**不再随登录账号更新** —— 谁还在按旧路径读，看到的就是
上一个号的凭证。用户感知到的三件事其实是一处：

    · 后台「扫描本机账号」扫出旧账号（或干脆扫不到当前号）
    · 注入登录态后读回来对不上、`needs_restart` 判断失真
    · 新版加密凭证找不到客户端程序，报「未在安装目录中找到 …」

默认值原本抄在三个地方（`admin/config.py`、`client_session.auth_dir()`、
`routers/accounts.py::_client_auth_dir()`），改一处漏两处，所以统一走这里：

    from admin.client_paths import auth_dir
    auth_dir()        # Path；已展开 %VAR% / ~，已按「新 → 旧」探测

## 探测规则

1. **显式配置永远优先**：`ADMIN_CLIENT_AUTH_DIR`（或 `settings.CLIENT_AUTH_DIR`），
   并且同样做环境变量展开 —— 部署方写 `%LOCALAPPDATA%\\...` 也能用。
2. 未配置时**优先新目录**；新目录不存在才回落旧路径（还留在 5.12 的机器）。
3. 两个都不存在时返回**新目录**：报错里给出的应该是「当前版本该有的路径」，
   而不是一个已经废弃的目录，否则用户会照着它去配错的路径。

第 2 步刻意只看「目录在不在」，不看目录里有没有 `.info`：5.13 机器上旧目录里
留着的是**上一个号**的凭证，按内容挑会把旧账号又捡回来（正是本 issue 的现象）。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

#: 显式配置用的环境变量名（`admin/config.py::CLIENT_AUTH_DIR` 同一口径）
ENV_CLIENT_AUTH_DIR = "ADMIN_CLIENT_AUTH_DIR"

#: 5.13+ 的当前登录态目录（相对用户主目录）
AUTH_DIR_NEW = Path(".workbuddy") / "auth"

#: 5.12 及以前的登录态目录（相对 `%LOCALAPPDATA%`）
AUTH_DIR_LEGACY = Path("CodeBuddyExtension") / "Data" / "Public" / "auth"


def expand(raw) -> Path:
    """展开 `%VAR%` / `$VAR` / `~`，并去掉从资源管理器粘贴带上的引号。

    为什么不直接用 `os.path.expandvars`：它在 Windows 上认 `%VAR%`，
    在 Linux 上只认 `$VAR`。同一个 `.env` 想两边都能用，就得自己再扫一遍
    `%VAR%`（`wb_install.expand_path` 有同样的处理，但这里不能依赖它 ——
    这个模块要被 `admin/config.py` 在最早期导入，不能被安装发现器拖住）。
    """
    text = str(raw or "").strip().strip('"').strip("'").strip()
    text = os.path.expandvars(text)
    if "%" in text:
        text = re.sub(r"%([^%]+)%",
                      lambda m: os.getenv(m.group(1)) or m.group(0), text)
    return Path(text).expanduser()


def _home() -> Path:
    return Path(os.getenv("USERPROFILE") or os.getenv("HOME") or Path.home())


def new_auth_dir() -> Path:
    """5.13+ 的登录态目录（`%USERPROFILE%\\.workbuddy\\auth`）。"""
    return _home() / AUTH_DIR_NEW


def legacy_auth_dir() -> Path:
    """5.12 及以前的登录态目录（`%LOCALAPPDATA%\\CodeBuddyExtension\\...`）。"""
    local = os.getenv("LOCALAPPDATA") or str(_home() / "AppData" / "Local")
    return Path(local) / AUTH_DIR_LEGACY


def configured_auth_dir() -> str:
    """显式配置的目录（原样字符串，未展开）。空串 = 没配，走自动探测。

    两个来源都认：`settings.CLIENT_AUTH_DIR`（进程启动时读的环境变量快照，
    方便测试/后台改）与环境变量本身（进程启动后才 `set` 的情况）。
    """
    raw = ""
    try:
        from admin.config import settings

        raw = getattr(settings, "CLIENT_AUTH_DIR", "") or ""
    except Exception:  # noqa: BLE001 - 配置模块不可用不该让取路径失败
        raw = ""
    return str(raw).strip() or (os.getenv(ENV_CLIENT_AUTH_DIR) or "").strip()


def _is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:  # 权限不足 / 盘未就绪：当作不存在
        return False


def auth_dir() -> Path:
    """客户端登录态目录（已展开、已按新旧顺序探测）。**绝不抛异常**。"""
    configured = configured_auth_dir()
    if configured:
        return expand(configured)
    fresh = new_auth_dir()
    if _is_dir(fresh):
        return fresh
    legacy = legacy_auth_dir()
    if _is_dir(legacy):
        return legacy
    return fresh


def auth_dir_candidates() -> list[Path]:
    """按探测顺序列出登录态目录（显式配置时只有它自己）。

    给排障用：报错/日志里一次列全，比只报一个「目录不存在」好定位得多。
    """
    configured = configured_auth_dir()
    if configured:
        return [expand(configured)]
    return [new_auth_dir(), legacy_auth_dir()]


__all__ = [
    "AUTH_DIR_LEGACY",
    "AUTH_DIR_NEW",
    "ENV_CLIENT_AUTH_DIR",
    "auth_dir",
    "auth_dir_candidates",
    "configured_auth_dir",
    "expand",
    "legacy_auth_dir",
    "new_auth_dir",
]
