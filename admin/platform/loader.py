"""平台装配：import 各平台包，触发其 `register()`。

新增平台只需在这里追加一行 import —— 网关、控制台与选号代码都不用改。
单个平台装配失败**不得**影响主服务启动（平台目录可能被裁剪或依赖缺失），
因此这里逐项容错并记录原因，供 `/api/platforms` 暴露给控制台排障。
"""
from __future__ import annotations

import logging

logger = logging.getLogger("admin.platform")

#: 内建平台装配顺序。`workbuddy` 必须第一（默认平台，切换条首位）。
#:
#: 每个平台一个模块，模块内 `install()` 自行登记 `PlatformSpec`。
#: **新增平台只需在这里加一行** —— admin 其余代码一行不用改。
BUILTIN = (
    "admin.platform.workbuddy",
    "admin.platform.trae",
    "admin.platform.qoder",
    "admin.platform.loomy",
    "admin.platform.raccoon",
    "admin.platform.codearts",
    "admin.platform.minimax",
    "admin.platform.wps_lingxi",
    "admin.platform.marvis",
    "admin.platform.krowork",
    "admin.platform.astudio",
    "admin.platform.codar",
    "admin.platform.mobileclaw",
    "admin.platform.quwork",
    "admin.platform.xingchi",
    "admin.platform.lobsterai",
    # 2026-12-24：Bohrium 已改为**插件**（zip 安装到 plugins/bohrium），不再随仓库发布，
    # 所以这里不再登记它 —— 由 `_packages()` 从插件目录发现。
    # 2026-12-23：两条转售系上游（凭证自持，不走本机客户端登录态）
    #   dumate   百度搭子——网页 cookie 换 token，上游是标准 OpenAI
    #   qwenwork 千问办公——设备流授权 + COSY 签名，与 Qoder 同一套签名栈
    "admin.platform.dumate",
    "admin.platform.qwenwork",
    # 2026-12-25：freecode.sh 桌面客户端（DPoP + 机器身份，上游只有 Anthropic 协议）
    "admin.platform.freecode",
)

_loaded: list[str] = []
_failures: dict[str, str] = {}
_skipped: dict[str, str] = {}


def _packages() -> list[str]:
    """要装配的包：内建白名单 + 磁盘上已安装的插件（`plugins/<id>/`）。

    **同名插件覆盖内建**：`plugins/<id>` 存在时不再装配 `admin/platform/<id>`
    （仓库里的源码可以留着，改坏了也不影响线上）。这正是「改完内建源码 → 打包
    → 导入即更新」的路径；卸载插件就自动回到内建实现。
    """
    modules: list[str] = []
    overridden: set[str] = set()
    try:
        from admin.platform import plugin

        plugin.ensure_plugin_path()
        overridden = set(plugin.installed_ids())
    except Exception as exc:  # noqa: BLE001 - 插件目录不可用不能挡住内建平台
        logger.warning("扫描已安装插件失败（只装配内建平台）：%s", exc)
    for module_name in BUILTIN:
        if module_name.rsplit(".", 1)[-1] in overridden:
            logger.info("内建平台 %s 已被插件覆盖：装配 plugins/ 下的那份",
                        module_name.rsplit(".", 1)[-1])
            continue
        modules.append(module_name)
    for pid in sorted(overridden):
        module = "admin.platform.%s" % pid
        if module not in modules:
            modules.append(module)
    return modules


def load_platforms() -> dict:
    """装配全部内建平台 + 已安装插件，返回装配结果（幂等，重复调用只装配一次）。

    **被停用的插件连 import 都不会发生** —— 这是「禁用平台」第一次真正隔离代码：
    以前 `registry.get()` 不看任何开关，禁用后它的模块照样被 import、被定时任务
    调用。现在启停状态在 `platform_plugins` 表里，装配期读一次。
    """
    if _loaded or _failures:
        return status()
    import importlib

    disabled: set[str] = set()
    try:
        from admin.platform import plugin

        disabled = plugin.disabled_ids()
    except Exception as exc:  # noqa: BLE001 - 读不到状态就按全部启用
        logger.warning("读取插件启停状态失败（按全部启用处理）：%s", exc)

    for module_name in _packages():
        package_id = module_name.rsplit(".", 1)[-1]
        if package_id in disabled:
            _skipped[module_name] = "已停用"
            logger.info("插件 %s 已停用：跳过装配（不 import）", package_id)
            continue
        try:
            module = importlib.import_module(module_name)
            install = getattr(module, "install", None)
            if callable(install):
                install()
            _loaded.append(module_name)
        except Exception as exc:  # noqa: BLE001 - 平台缺失属可降级状态
            _failures[module_name] = f"{type(exc).__name__}: {exc}"
            logger.warning("平台装配失败 %s：%s", module_name, exc)
    _warn_unregistered()
    return status()


def _warn_unregistered() -> None:
    """磁盘上有平台目录、但没写进 `BUILTIN` 的，报一条 warn（不自动装配）。

    ## 为什么只告警不自动装配

    `BUILTIN` 是**这台部署启用哪些平台**的白名单：写错/写坏一个平台目录
    不该悄悄上线（它的账号池、任务、计息都会跟着生效）。但「复制了一个
    平台目录忘了登记」是很容易发生的疏忽，症状是「接口都通、控制台就是
    不显示这个平台」—— 所以这里主动喊一声，把排查从半小时压到一行日志。

    **已安装的插件不算「未登记」**：它们由 `_packages()` 从 `plugins/` 目录发现，
    不需要写进 `BUILTIN`（写进去反而会在升级时被覆盖）。

    判定：目录下 `__init__.py` 里有 `def install(` 才算平台。
    """
    try:
        import pathlib
        import pkgutil

        import admin.platform as _pkg
    except Exception:  # noqa: BLE001 - 探测失败不影响装配
        return
    registered = {name.rsplit(".", 1)[-1] for name in BUILTIN}
    try:
        from admin.platform import plugin as _plugin

        registered |= set(_plugin.installed_ids())
    except Exception:  # noqa: BLE001
        pass
    # 逐个搜索目录扫：`admin.platform` 是多目录包（内置 `admin/platform/` +
    # 插件目录 `plugins/`）。早先 `pathlib.Path(*_pkg.__path__)` 只会留下
    # 最后一段，于是内置平台目录从来没被扫到，这条告警形同不存在。
    for base in _pkg.__path__:
        root = pathlib.Path(base)
        if not root.is_dir():
            continue
        try:
            entries = list(pkgutil.iter_modules([str(root)]))
        except Exception:  # noqa: BLE001
            continue
        for info in entries:
            if (not info.ispkg or info.name.startswith("_")
                    or info.name in registered):
                continue
            init = root / info.name / "__init__.py"
            try:
                text = init.read_text(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                continue
            if "def install(" in text:
                logger.warning(
                    "平台目录 %s 未登记在 loader.BUILTIN —— "
                    "它不会被装配（接口与账号池都不会生效）。"
                    "要启用就把 \"admin.platform.%s\" 加进 BUILTIN。",
                    init.parent, info.name)


def status() -> dict:
    return {"loaded": list(_loaded), "failed": dict(_failures),
            "skipped": dict(_skipped)}


def reload_platforms() -> dict:
    """强制重新装配（测试与热修用；生产不调用）。"""
    _loaded.clear()
    _failures.clear()
    _skipped.clear()
    return load_platforms()
