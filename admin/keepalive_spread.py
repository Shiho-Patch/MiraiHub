"""账号级「时间摊开」—— 让遍历全池的后台任务不再是一条约等于直线的突发。

## 为什么需要

`token 保活` / `jar 重登` 这类任务都是「遍历全池、逐号打一次上游」。原实现
按 `Account.id` 升序串行，账号之间只有 `KEEPALIVE_ACCOUNT_GAP` 秒的固定间隔：
1000 个号 × 0.8 秒 ≈ 13 分钟里，每个号都在**同一相对位置**被刷新，每天 6 轮，
起点由同一条 `Schedule` 决定。

对上游来说这是一条好认的形状：时间上高度相关、节拍单调。issue #296 的现场
就是最好例证 —— 12 个号同一分钟登录，最后同一天被一起清退。

参考实现（早期面板项目的 `internal/scheduler/spread.go`）用**哈希偏移
+ 最小间距推开**解决同一件事，这里按同一套语义重写（FNV-1a 32 位，参数与
不变量对齐），只换成 Python。

## 算法

    偏移 = FNV1a32(f"{kind}|{uid}|{day}") % window
    按偏移升序排序后，后一个不足 min_gap 就往后推，越界钳到窗口末尾

两条不变量（与参考实现对齐，缺一条这个机制就退化成随机抖动）：

1. **同一天内确定性**：日期进键、进程无关。重启不会把已经错开的位置重新
   打乱 —— 否则每次重启后的第一轮又变回「一起打」。
2. **跨天必换**：`day` 进键，所以不会「每天同一时刻同一批」。固定映射只是
   把「同一秒一起打」换成「每天同一秒一起打」，一样可识别。

## 边界（别当成防封）

只解决**时间相关性**。设备指纹、出口 IP、UA 这些维度不在本模块职责内 ——
它们由 `qimei` / 出口代理各自负责。把这里当成「防封」会高估收益。

## 用法

    plan = offsets("keepalive", uids, window_seconds=2700, min_gap_seconds=25)
    deadline = started + plan.get(uid, 0.0)
    sleep_until(deadline, stop_check=_background_stopping)

`offsets()` 只算账、不打网络；睡多久由调用方决定（要能被停机打断）。
"""
from __future__ import annotations

import time

#: FNV-1a 32 位的初始值与质数（与 Go 的 `fnv.New32a()` 同参数）。
_FNV_OFFSET_BASIS = 0x811C9DC5
_FNV_PRIME = 0x01000193

#: `sleep_until` 的单步上限（秒）。睡得太整会让停机等很久，太碎又白占 CPU。
_SLEEP_STEP = 1.0


def fnv1a32(text: str) -> int:
    """FNV-1a 32 位哈希（UTF-8 字节序）。

    为什么自己实现而不 `hash()`：Python 的 `hash()` 对 str 加盐
    （`PYTHONHASHSEED`），**同一个 uid 换个进程就是另一个偏移** —— 那正好
    破坏「重启不重排」这条不变量。也不必追求与参考实现逐位一致，
    但那套实现已经跑过线上，对齐参数最省事。
    """
    value = _FNV_OFFSET_BASIS
    for byte in str(text).encode("utf-8"):
        value ^= byte
        value = (value * _FNV_PRIME) & 0xFFFFFFFF
    return value


def day_key(now: float | None = None) -> str:
    """本地时区的日期串（偏移的「当天」维度）。"""
    stamp = time.time() if now is None else now
    return time.strftime("%Y-%m-%d", time.localtime(stamp))


def offsets(kind: str, keys, *, window_seconds: int, min_gap_seconds: int = 0,
            day: str | None = None) -> dict[str, float]:
    """算出每个 key 在本轮窗口内的偏移秒数。

    参数：
        kind             任务种类（进哈希键，避免不同任务共用同一偏移）
        keys             账号标识（uid / id 都行，只要同一轮里稳定）
        window_seconds   摊开窗口（<=0 返回空 dict = 不摊开）
        min_gap_seconds  同批最小间距（0 = 只做随机）
        day              覆盖日期键（测试用）

    返回 `{key: 偏移秒}`，全部落在 `[0, window_seconds)` 内。
    """
    secs = int(window_seconds or 0)
    keys = [str(k) for k in (keys or []) if str(k or "").strip()]
    if secs <= 0 or not keys:
        return {}
    gap = max(0, int(min_gap_seconds or 0))
    stamp = day or day_key()

    # 大池子必须把间距**压到窗口容得下**。
    #
    # 否则 1000 个号 × 30 秒间距远超 20 分钟窗口，后面的号被逐个钳到窗口末尾，
    # 摊开当场退化成「几千个号在同一秒一起打」—— 比不摊开更糟。参考实现把这个
    # 情况写在注释里让运维自己调参；这里直接自适应，宁可间距小一点也要散开。
    #
    # 号数比窗口秒数还多时（3000 号 / 1200 秒）根本排不出间距，此时**放弃推开**，
    # 让哈希偏移自然重合（每个秒位平均落几个号）—— 这仍然比排成一条直线好。
    if len(keys) > 1:
        room = secs // (len(keys) - 1)
        gap = min(gap, room)

    plan: list[list] = []
    for key in keys:
        plan.append([key, fnv1a32(f"{kind}|{key}|{stamp}") % secs])
    plan.sort(key=lambda item: item[1])

    # 推开：只往后，不往前 —— 往前推会撞到前一个已经排好的号。
    for index in range(1, len(plan)):
        floor = plan[index - 1][1] + gap
        if plan[index][1] < floor:
            plan[index][1] = floor
        if plan[index][1] >= secs:
            plan[index][1] = secs - 1
    return {key: float(offset) for key, offset in plan}


def sleep_until(deadline: float, *, stop_check=None, clock=time.monotonic) -> bool:
    """睡到 `deadline`（monotonic 时刻）。返回 False 表示被 `stop_check` 打断。

    为什么分段睡：停机不该等满一个小时的摊开窗口。`stop_check()` 为真时
    立刻返回，由调用方决定是「留待下一轮」还是「直接放弃这个号」。
    """
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            return True
        if stop_check is not None and stop_check():
            return False
        time.sleep(min(_SLEEP_STEP, remaining))
