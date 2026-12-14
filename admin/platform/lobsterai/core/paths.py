"""LobsterAI 的本机路径表（平台知识，不放共享模块）。

## 实测位置（2026-12-14，`D:\\lobsterai` 安装）

    安装目录   <任意盘>\\lobsterai\\            LobsterAI.exe + resources/app.asar
    运行数据   %APPDATA%\\LobsterAI\\           ← **Electron userData，标准位置**
                 lobsterai.sqlite               ★ 凭证就在这个库的 `kv` 表里
                 dsh-profile\\                  DSH profile（bundles / sessions）
                 logs\\main-YYYY-MM-DD.log      上游 URL 与请求轨迹
                 workspaces\\  SKILLs\\  cowork\\

⚠️ 三个和别的平台不一样的地方：

1. **数据目录不是「用户主目录下的点目录」。** QuWork / Loomy 把 userData 重定向到
   `~/.xxx-desktop-dsh`，LobsterAI 用的是 Electron 默认的 `%APPDATA%\\LobsterAI`
   —— 按点目录去扫永远扫不到。
2. **凭证不在 JSON / YAML 文件里，在 SQLite 里。** `lobsterai.sqlite` 的 `kv` 表
   有一行 `auth_tokens`，值是 `{"accessToken": "eyJ…", "refreshToken": "eyJ…"}`，
   **明文 JWT**，不需要 DPAPI / safeStorage 解密。读库要用只读模式
   （`file:...?mode=ro`）—— 客户端正在跑时直接写会锁库。
3. **目录名小写 `lobsterai`，产品名 `LobsterAI`。** Windows 不区分大小写，
   但 Linux/macOS 侧要小心；本项目只在 Windows 上实测。
"""
from __future__ import annotations

import json
import os

from admin.platform import install_paths as ip

PLATFORM = "lobsterai"

#: 安装目录名（大小写不敏感，命中即停）
INSTALL_NAMES = ("lobsterai", "LobsterAI")
EXE_NAMES = ("LobsterAI.exe",)
#: 运行数据目录名（Electron userData）
DATA_NAMES = ("LobsterAI", "lobsterai")
#: 用「里面必须有什么」排除同名目录
INSTALL_REQUIRE = ("resources/app.asar",)
DATA_REQUIRE = ("lobsterai.sqlite",)

UA_PRODUCT = "LobsterAI"

#: 兜底模板（只含环境变量，不含盘符）
APP_EXE_CANDIDATES = (r"%LOCALAPPDATA%\Programs\LobsterAI\LobsterAI.exe",)
DATA_DIR_CANDIDATES = (r"%APPDATA%\LobsterAI",)


def install_dirs() -> list[str]:
    return ip.resolve(PLATFORM, kind="install_dir", names=INSTALL_NAMES,
                      require=INSTALL_REQUIRE)


def app_exe_candidates() -> list[str]:
    return ip.resolve(PLATFORM, kind="app_exe", names=INSTALL_NAMES,
                      exe_names=EXE_NAMES, require=INSTALL_REQUIRE,
                      fallback=APP_EXE_CANDIDATES)


def data_dir_candidates(*, all_matches: bool = False) -> list[str]:
    """运行数据目录。先看 `%APPDATA%`，再兜底扫全盘同名目录。"""
    return ip.resolve(PLATFORM, kind="user_data_dir", names=DATA_NAMES,
                      require=DATA_REQUIRE, fallback=DATA_DIR_CANDIDATES,
                      max_depth=2, stop_after_first=not all_matches)


# ---------------------------------------------------------------------------
# 目录内的关键文件
# ---------------------------------------------------------------------------
def sqlite_file(data_dir: str) -> str:
    """`<data>/lobsterai.sqlite` —— 凭证与配置的唯一来源。"""
    return os.path.join(str(data_dir), "lobsterai.sqlite")


def logs_dir(data_dir: str) -> str:
    return os.path.join(str(data_dir), "logs")


def profile_dir(data_dir: str) -> str:
    """DSH profile 根（bundles / sessions / storages 都在里面）。"""
    return os.path.join(str(data_dir), "dsh-profile")


def credentials_file(data_dir: str) -> str:
    """`<data>/dsh-profile/.credentials.yaml`。

    ⚠️ 这里**只有** `client-connection/browser-session` 的 grant secret，
    **不是**模型凭证。模型 accessToken 在 SQLite 的 `kv.auth_tokens` 里。
    保留这个函数只是为了 `client_probe` 能显示「本机有哪些 DSH 授权记录」。
    """
    return os.path.join(str(data_dir), "dsh-profile", ".credentials.yaml")


def loopback_state_file(data_dir: str) -> str:
    """本地代理状态：`tokenProxy / compatProxy / mcpBridge` 三个端口 + 令牌。"""
    return os.path.join(str(data_dir), "dsh-profile", "loopback-state.json")


def read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def client_version() -> str:
    """客户端版本。

    三个来源，按可信度：`<data>/.lobsterai-version`（我们自己落盘）>
    `loopback-state.json:appVersion` > 安装目录里的 `version` 文件。
    """
    for data_dir in data_dir_candidates(all_matches=True):
        state = read_json(loopback_state_file(data_dir))
        value = str(state.get("appVersion") or "").strip()
        if value:
            return value
    for install in install_dirs():
        for name in ("version", "VERSION"):
            path = os.path.join(install, name)
            try:
                if os.path.isfile(path):
                    with open(path, "r", encoding="utf-8",
                              errors="replace") as fh:
                        value = fh.read().strip()
                    if value:
                        return value
            except OSError:
                continue
        # Electron 包的 package.json
        data = read_json(os.path.join(install, "resources", "app.asar"
                                      .replace("app.asar", "package.json")))
        if data.get("version"):
            return str(data["version"])
    return ""
