"""独立调度进程：定时任务**可选地**挪出对话进程。

## 先说结论：默认不需要它

定时任务本来就是 `wb-scheduler` 守护线程，跑在对话进程里。它拖慢对话的根因
不是"线程不够"，而是**连接池没分家** —— 两边共用同一个 `engine`
（`pool_size=20 + max_overflow=40`），一轮签到逐个账号开 session 就能占满，
对话请求卡在 `pool_timeout=30` 上等连接，前端看到的就是 SSE 首字节一直不来。

这个问题已经用**独立连接池**解决（`admin/db.py` 的 `SchedulerSessionLocal`，
默认 3+2）。所以默认部署：单进程、线程跑定时任务、**不占端口**、什么都不用改。

## 那这个文件干什么用

只有一种情况值得拆：签到批次特别重，你想让它连 GIL 都不跟对话抢。
此时跑 `python -m admin.scheduler_service`，它只连数据库，**不监听任何端口**
—— 不需要改 nginx、防火墙、反向代理，也不需要多开端口。

拆开还有两个附带好处：

1. 一轮调度会持 job 租约，`wait_empty()` 要等它；独立进程下主进程的
   `--stop` 不被它拖住。
2. 调度里的上游异常把进程拖垮时，对话不受影响。

## 怎么保证不重复执行

不需要新机制：`admin/schedule_claim.py` 已经给每个任务做了数据库 CAS 租约
（`system_settings` 里的 `schedule:claim:<id>`）。两个进程同时看到同一个到期
任务时，只有一个能认领成功，另一个本轮跳过。所以拆进程是安全的，就算哪天
配置写错、两边都在跑，签到也不会跑两遍。

## 主进程怎么让位

`write_heartbeat()` 每轮往 `system_settings` 写 `scheduler:heartbeat`
（pid + 时间戳）。主进程 `start_scheduler()` 在 auto 模式下读到新鲜心跳就
不再启进程内调度线程 —— 拆进程是显式动作，不用两边同时改配置。

## 用法

    # 前台跑（看日志方便）
    python -m admin.scheduler_service

    # 跑一轮就退（排障：确认到期任务能被正常领走）
    python -m admin.scheduler_service --once

    # 只播种不跑（新库 / 新平台接入后补默认任务）
    python -m admin.scheduler_service --seed-only

主进程侧用 `WB_SCHEDULER_INPROC` 控制：
  * 不设 / `auto` —— 有心跳就让位，没有就自己跑（默认，行为不退化）；
  * `0` —— 对话专用进程，永远不跑定时任务（配合本进程使用）；
  * `1` —— 强制进程内跑（排障用）。
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

#: 本模块已从 `admin/` 根目录迁进 `admin/jobs/`：仓库根要多上一层（`parents[2]`）。
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_logger = logging.getLogger("admin.scheduler_service")


def _setup_logging(level: str, log_file: str | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        path = Path(log_file)
        if not path.is_absolute():
            path = ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(path, encoding="utf-8"))
    logging.basicConfig(
        level=getattr(logging, str(level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        handlers=handlers,
        force=True,
    )


def _mark_lifecycle_ready(instance_id: str) -> None:
    """让本进程的 lifecycle 处于 ready。

    `jobrunner.admission_closed()` 与 `take_job_lease()` 都读这份状态：
    不置 ready，独立进程里每一轮都会被判成"已封口"，一个任务都不会跑。
    这里没有 HTTP 服务，所以直接把它标成就绪，不代表对外提供服务。
    """
    from admin.lifecycle import get_lifecycle

    lifecycle = get_lifecycle()
    lifecycle.reset(instance_id=instance_id)
    lifecycle.mark_ready()
    _logger.info("独立调度进程 lifecycle 已置 ready（instance=%s）", instance_id)


def _install_signal_handlers(stop: threading.Event, scheduler) -> None:
    """SIGINT/SIGTERM 只置停止位：让当前这一轮跑完，不硬砍在途任务。"""

    def handler(signum, _frame):
        _logger.warning("收到停止信号 %s：当前轮次跑完后退出", signum)
        stop.set()
        scheduler.request_stop()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, handler)
        except (OSError, ValueError, RuntimeError):
            continue


def run_loop(*, round_sleep: float, heartbeat_every: float) -> int:
    """主循环：一轮一轮跑到期任务，每轮更新心跳。"""
    from admin import scheduler

    if round_sleep > 0:
        scheduler._ROUND_SLEEP = float(round_sleep)
    scheduler.reset_stop()
    last_beat = 0.0
    rounds = 0
    while not scheduler.stop_requested():
        now = time.monotonic()
        if last_beat == 0.0 or now - last_beat >= heartbeat_every:
            scheduler.write_heartbeat(source="service")
            last_beat = now
        db = None
        try:
            from admin.db import SchedulerSessionLocal

            db = SchedulerSessionLocal()
            result = scheduler._scheduler_round(db)
            rounds += 1
            if result.get("dispatched"):
                _logger.info("本轮派发 %s 个到期任务（到期 %s）",
                             result.get("dispatched"), result.get("due"))
        except Exception:  # noqa: BLE001 - 单轮失败不影响下一轮
            _logger.warning("调度轮次异常，下一轮重试", exc_info=True)
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:  # noqa: BLE001
                    pass
        scheduler._stop_event.wait(max(1.0, float(round_sleep or scheduler._ROUND_SLEEP)))
    _logger.info("调度循环已退出（共 %d 轮）", rounds)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m admin.scheduler_service",
        description="独立定时任务进程（与对话进程分开，避免抢连接、拖慢 SSE）",
    )
    parser.add_argument("--round-sleep", type=float, default=0.0,
                        help="每轮间隔秒数（默认沿用调度器内建的 15 秒）")
    parser.add_argument("--heartbeat-every", type=float, default=10.0,
                        help="心跳间隔秒数（默认 10；主进程据此让位）")
    parser.add_argument("--once", action="store_true",
                        help="只跑一轮就退出（排障用）")
    parser.add_argument("--seed-only", action="store_true",
                        help="只播种 / 补种默认定时任务，不进入循环")
    parser.add_argument("--log-level", default="info")
    parser.add_argument("--log-file", default=None,
                        help="同时写文件（相对路径按仓库根解析）")
    args = parser.parse_args(argv)

    _setup_logging(args.log_level, args.log_file)

    # 独立进程没有 HTTP 服务，但 lifecycle 必须是 ready，否则每个任务都会被
    # 判成"已封口"直接跳过。
    instance = "scheduler-%d-%s" % (os.getpid(), time.strftime("%H%M%S"))
    try:
        _mark_lifecycle_ready(instance)
    except Exception:  # noqa: BLE001 - 置位失败也要继续，至少播种是有效的
        _logger.exception("置 lifecycle ready 失败（调度可能被当成已封口）")

    from admin import scheduler

    _logger.info("写入调度心跳并播种默认任务…")
    try:
        scheduler.bootstrap_schedules()
    except Exception:  # noqa: BLE001
        _logger.exception("播种失败（继续，现有任务照常调度）")
    scheduler.write_heartbeat(source="service")

    if args.seed_only:
        _logger.info("仅播种模式：已写入 %d 条到期任务的默认定义后退出",
                     _count_due())
        return 0

    stop = threading.Event()
    _install_signal_handlers(stop, scheduler)

    if args.once:
        code = _run_once()
        scheduler.clear_heartbeat()
        return code

    _logger.info("独立调度进程已启动：pid %d，间隔 %.0f 秒",
                 os.getpid(), args.round_sleep or scheduler._ROUND_SLEEP)
    try:
        code = run_loop(round_sleep=args.round_sleep,
                        heartbeat_every=max(0.0, args.heartbeat_every))
    except KeyboardInterrupt:
        code = 0
    finally:
        scheduler.clear_heartbeat()
        _logger.info("调度心跳已清理，主进程下次启动会自动接管")
    return code


def _run_once() -> int:
    """跑一轮（`--once`）。"""
    from admin import scheduler
    from admin.db import SchedulerSessionLocal

    db = None
    try:
        db = SchedulerSessionLocal()
        result = scheduler._scheduler_round(db)
        _logger.info("单轮结果：到期 %s，派发 %s，原因 %s",
                     result.get("due"), result.get("dispatched"), result.get("reason"))
        return 0
    except Exception:  # noqa: BLE001
        _logger.exception("单轮执行失败")
        return 1
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


def _count_due() -> int:
    try:
        from admin.db import SchedulerSessionLocal
        from admin.models import Schedule
        from datetime import datetime

        with SchedulerSessionLocal() as db:
            now = datetime.utcnow()
            return db.query(Schedule).filter(
                Schedule.enabled == 1,
                (Schedule.next_run_at.is_(None)) | (Schedule.next_run_at <= now)
            ).count()
    except Exception:  # noqa: BLE001
        return 0


if __name__ == "__main__":  # pragma: no cover - 进程入口
    sys.exit(main())
