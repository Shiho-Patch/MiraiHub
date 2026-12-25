"""平台路由挂载：**新增 / 下架平台不再动 `admin/server.py`**。

## 为什么要有这个文件

改造前 `admin/server.py` 里躺着 18 段长得一样的样板：

```python
try:
    from admin.platform.trae.routers import accounts as trae_accounts_router
    app.include_router(trae_accounts_router.router)
except Exception:
    logger.exception("Trae 管理接口挂载失败（其它功能不受影响）")
```

后果和这个仓库其它地方已经消灭掉的问题一模一样：

* **加平台要改 admin 的装配文件** —— 而 `gateway.py` 的职责边界写得很清楚：
  `admin` 只管渠道，平台自己的路由自己管；
* **删平台要回头删这段** —— 忘了删就是「目录没了但 server.py 还指着它」，
  启动时刷一条 `ImportError` 日志，或者更糟：换个平台占了这个名字就静默挂错；
* **18 段样板 × 每段 3 行注释** —— 光读就知道没人愿意为新平台再补一段。

现在改成：**平台包自己声明 `mount_routers()`，框架遍历注册表统一挂载。**
`admin/` 里不再出现任何平台名，平台的整目录删掉就等于连路由一起删掉。

## 平台侧的契约（都可选）

```python
def mount_routers() -> list:    # 平台的管理接口（APIRouter 列表）
    from admin.platform.<name>.routers import accounts
    return [accounts.router]

def root_routes() -> list[dict]:  # 必须挂在根路径的回调（如 /authorize）
    return [{"path": "/<callback>", "endpoint": accounts.callback,
             "methods": ["GET"], "include_in_schema": False}]
```

两条都**不该在 import 期做重活**：这个函数只在装配阶段被调用一次。

## 为什么钩子叫 `mount_routers()` 而不是 `routers()`

平台包里有个**子包**也叫 `routers/`。如果钩子叫 `routers()`，函数体里的
`from admin.platform.<pkg>.routers import accounts` 会把子包绑到父包的同名
属性上 —— 第一次调用之后 `getattr(module, "routers")` 拿到的就是模块而不是
函数，**第二次挂载会静默变成 0 条**（实测：先挂 22 条，再挂只剩 2 条）。
动词名没有这个冲突，别再改回去。

## 为什么按「包」去重

有的平台是**两个 PlatformSpec、一个包**（同一产品国内/国际两区）：迭代注册表
会拿到两条，按包名去重才能只挂一次（否则每个路由都注册两遍）。

## 失败的平台不许拖垮启动

与 `loader.load_platforms()` 同一条原则：单个平台的路由挂不上（依赖缺、
代码写坏），记一条 error 继续 —— 只影响这个平台的管理页，主服务照跑。
"""
from __future__ import annotations

import importlib
import importlib.util
import logging
import pathlib

logger = logging.getLogger("admin.platform.mount")


def package_of(spec) -> str:
    """从 PlatformSpec 反推它的包名（`admin.platform.<pkg>`）。

    取 `platform_gateway`，回落到 `gateway`：两条都是 `pkg.mod[:attr]` 形态，
    截前三段就是包。**不猜 id**：`trae-cn` 的 id 不是包名。
    """
    for target in (getattr(spec, "platform_gateway", ""),
                   getattr(spec, "gateway", "")):
        text = str(target or "").strip()
        if not text:
            continue
        module = text.split(":", 1)[0].strip()
        parts = module.split(".")
        if len(parts) >= 3 and parts[0] == "admin" and parts[1] == "platform":
            return ".".join(parts[:3])
    return ""


def package_dir(package: str) -> pathlib.Path | None:
    """平台包在磁盘上的目录；拿不到就是 None。

    ## 为什么必须问 `importlib`，不能自己拼路径

    `admin.platform` 是**多目录包**：内置目录 `admin/platform/` 之外，
    `plugin.ensure_plugin_path()` 还会把仓库根的 `plugins/` 追加进
    `admin.platform.__path__`（插件平台的落地目录）。于是：

        pathlib.Path(*admin.platform.__path__)   # 两段都是绝对路径
        # → E:\\<repo>\\plugins        ← 只剩最后一段，内置目录被整个丢掉

    症状正是 2026-12-25 报的「千问办公 / 百度搭子两张卡片图标不见了」：
    这两个平台没写进前端 `platformIcons.ts` 的显式映射，走的是
    `/api/platforms/<id>/icon` 回落，而回落路径拼到了 `plugins/qwenwork`
    （不存在）→ 404 → `<img>` 触发 @error → 前端画四宫格占位。
    反过来，凡是有显式映射的平台都正常，所以现象看起来像「只有新平台坏了」。

    只认 `importlib.util.find_spec()` 给出的真实位置：普通包取
    `__init__.py` 的父目录，命名空间包取第一个真实存在的搜索目录。
    """
    text = str(package or "").strip()
    if not text:
        return None
    try:
        spec = importlib.util.find_spec(text)
    except (ImportError, AttributeError, ValueError):
        return None
    if spec is None:
        return None
    origin = str(getattr(spec, "origin", "") or "")
    if origin.endswith("__init__.py"):
        return pathlib.Path(origin).parent
    for base in getattr(spec, "submodule_search_locations", None) or []:
        candidate = pathlib.Path(base)
        if candidate.is_dir():
            return candidate
    return None


def _call(module, name: str, *, package: str) -> list:
    """调用平台声明的 `mount_routers()` / `root_routes()`，异常不外抛。"""
    hook = getattr(module, name, None)
    if not callable(hook):
        return []
    try:
        items = hook()
    except Exception as exc:  # noqa: BLE001 - 单个平台坏了不影响其它平台
        logger.error("平台 %s 的 %s() 失败：%s: %s", package, name,
                     type(exc).__name__, exc)
        return []
    return list(items or [])


def mount_platform_routers(app) -> dict:
    """遍历注册表，把各平台声明的路由挂到 app 上。

    返回 `{"packages": [...], "routers": N, "root_routes": M, "failed": {...}}`，
    供启动日志与 `/api/platforms` 的装配信息使用（排障时能看到「谁没挂上」）。
    """
    from admin.platform import registry

    result: dict = {"packages": [], "routers": 0, "root_routes": 0,
                    "failed": {}}
    seen: set[str] = set()
    disabled: set[str] = set()
    try:
        from admin.platform import plugin

        disabled = plugin.disabled_ids()
    except Exception:  # noqa: BLE001 - 读不到启停状态就按全部启用
        disabled = set()
    for spec in registry.all_platforms(enabled_only=False):
        package = package_of(spec)
        if not package or package in seen:
            continue
        seen.add(package)
        if package.rsplit(".", 1)[-1] in disabled:
            logger.info("插件 %s 已停用：跳过其管理接口", package)
            continue
        try:
            module = importlib.import_module(package)
        except Exception as exc:  # noqa: BLE001 - 目录被裁掉属可降级状态
            result["failed"][package] = "%s: %s" % (type(exc).__name__, exc)
            logger.warning("平台包导入失败，跳过其管理接口 %s：%s", package, exc)
            continue

        mounted_here = 0
        for router in _call(module, "mount_routers", package=package):
            try:
                app.include_router(router)
                mounted_here += 1
            except Exception as exc:  # noqa: BLE001
                result["failed"]["%s.mount_routers" % package] = (
                    "%s: %s" % (type(exc).__name__, exc))
                logger.exception("平台 %s 的管理接口挂载失败（其它功能不受影响）",
                                 package)

        for route in _call(module, "root_routes", package=package):
            if not isinstance(route, dict) or "path" not in route:
                continue
            try:
                app.add_api_route(
                    route["path"], route.get("endpoint"),
                    methods=list(route.get("methods") or ["GET"]),
                    include_in_schema=bool(route.get("include_in_schema", False)))
                mounted_here += 1
                result["root_routes"] += 1
            except Exception as exc:  # noqa: BLE001
                result["failed"]["%s:%s" % (package, route.get("path"))] = (
                    "%s: %s" % (type(exc).__name__, exc))
                logger.exception("平台 %s 的根路径路由 %s 挂载失败",
                                 package, route.get("path"))

        if mounted_here:
            result["packages"].append(package)
            result["routers"] += mounted_here
        logger.debug("平台 %s 挂载 %d 个路由", package, mounted_here)
    if result["failed"]:
        logger.warning("平台路由挂载有 %d 项失败：%s", len(result["failed"]),
                       ", ".join(sorted(result["failed"])))
    return result
