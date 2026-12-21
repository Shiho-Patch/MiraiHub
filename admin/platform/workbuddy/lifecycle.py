import logging

logger = logging.getLogger(__name__)


from admin.config import settings


def mount(app):
    import os
    from admin import env_guard
    if os.getenv("WORKBUDDY_ANDROID") != "1" and not env_guard.IS_PROD:
        from admin.routers import app_source
        app.include_router(app_source.router)


def startup():
    try:
        from admin import wb_login
        wb_login.start_gc_thread()
    except Exception:
        logger.exception("手机号登录会话回收线程启动失败（不影响其它功能）")


def configure(done):
    from .core import wb_paths
    wb_paths.load_into_wb()
    done.append("wb_paths")


def probe_clients():
    import threading
    threading.Thread(target=_log_client_version, name="wb-client-version", daemon=True).start()


def _log_client_version() -> None:
    """客户端版本发现：只影响日志与出站 UA 的准确度，**不挡就绪**。

    它要扫盘、读 `resources/app.asar`，最坏情况还要读 22MB 的
    `cli/dist/codebuddy.js`（见 wb_install 的来源顺序）。原来直接在 startup 里
    同步跑，慢盘上等于让「就绪」等一次全盘扫描 —— 所以挪到线程里。

    顺序仍然保持「先应用后台路径覆盖、再做版本发现」：否则拿到的还是自动扫描
    结果，后台改过的安装目录要等下一次发现才生效（见 wb_install._ov 的优先级）。
    """
    try:
        from admin import wb_paths
        overrides = wb_paths.load_into_wb()
        if any(overrides.values()):
            logger.info("已应用后台路径设置：%s", overrides)
    except Exception:  # noqa: BLE001 - 数据库不可用时继续用自动扫描
        logger.debug("后台路径设置暂时套用不上（继续用自动扫描）", exc_info=True)
    try:
        from admin.platform.workbuddy.core.wb_install import WB
        logger.info("客户端版本：%s", WB.describe())
        if not WB.is_version_dynamic():
            logger.warning(
                "未找到本机 WorkBuddy 安装目录，客户端版本退化为兜底值；"
                "如需与真实客户端一致，请设置 WORKBUDDY_INSTALL_DIR "
                "或把安装盘符加进 WORKBUDDY_DRIVES"
            )
        if getattr(settings, "DEV_TOOLS", True):
            logger.info("逆向产物目录：%s（开发工具已开启，可在后台一键拆包）",
                        WB.source_dir())
    except Exception:  # noqa: BLE001
        logger.exception("客户端版本发现失败（不影响启动）")


