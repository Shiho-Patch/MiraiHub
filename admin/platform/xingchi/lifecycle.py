import logging

logger = logging.getLogger(__name__)


def ready(done):
    try:
        from admin.platform.xingchi.services import rewards as xrewards
        if xrewards.start_startup_catchup():
            done.append("xingchi_startup_catchup_queued")
    except Exception:  # noqa: BLE001 - optional scheduling must not block readiness
        logger.exception("安排星驰启动奖励补跑失败（不影响启动）")
    try:
        from admin.platform.xingchi.services import balance as xbalance
        if xbalance.start():
            done.append("xingchi_balance_maintenance_queued")
    except Exception:  # noqa: BLE001 - optional maintenance must not block readiness
        logger.exception("安排星驰余额维护失败（不影响启动）")
    try:
        # 星驰上游健康看门狗：分层探针（dns/tls/models/generate）+ 熔断。
        # 它只读不写业务数据，失败也不该影响就绪，所以单独 try。
        from admin.platform.xingchi.services import healthcheck as xhealth
        if xhealth.start():
            done.append("xingchi_health_watchdog")
    except Exception:  # noqa: BLE001 - optional probe must not block readiness
        logger.exception("启动星驰上游健康看门狗失败（不影响启动）")


def shutdown():
    try:
        from admin.platform.xingchi.services import rewards as xrewards
        # Seal before cancelling delayed catchup. Running work keeps its job
        # lease and participates in the normal drain; joining is off-loop.
        xrewards.stop_startup_catchup(1.0)
    except Exception:  # noqa: BLE001 - retain the established shutdown sequence
        logger.exception("关闭星驰启动奖励补跑失败（继续排空）")
    try:
        from admin.platform.xingchi.services import balance as xbalance
        xbalance.stop(1.0)
    except Exception:  # noqa: BLE001 - the admitted job remains visible to drain
        logger.exception("关闭星驰余额维护失败（继续排空）")
    try:
        from admin.platform.xingchi.services import healthcheck as xhealth
        xhealth.stop(1.0)
    except Exception:  # noqa: BLE001 - 探针线程是 daemon，不 join 也能退出
        logger.exception("关闭星驰上游健康看门狗失败（继续排空）")


def after_migration():
    try:
        from admin.platform.xingchi.services import register_jobs as _xreg

        _interrupted = _xreg.mark_interrupted()
        if _interrupted:
            logger.warning("残留注册任务已标记中断：%d 条", _interrupted)
    except Exception:  # noqa: BLE001 - 失败不影响启动
        logger.debug("收口残留注册任务失败（表可能还没建）", exc_info=True)
