"""Loomy /v1/* 转发实现（供 dispatch.py 调用）。

## 三个协议都要实现

    /v1/chat/completions   OpenAI
    /v1/messages           Anthropic
    /v1/responses          Responses
    /v1/models
    /v1/balance

## 鉴权 / 选号 / 记账（本次修复）

改造前这里同样没有 Key 校验、没有账号绑定、不写用量日志、不占租约。
现在统一走 `admin.platform.shared`：

    authenticate()      鉴权 + 配额 + 哨兵暂停
    select_account()    平台 + 区域 + Key 归属 + 冷却 + 在途
    record_usage()      写带 platform 的 usage_logs

## 流式

Loomy 上游只有非流式接口。`stream: true` 时把完整结果**合成为 SSE 帧**
返回 —— 客户端按 SSE 解析不会因为收到一个 JSON 就崩掉。
"""
from __future__ import annotations

import asyncio
import contextvars
import itertools
import json
import logging
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor

from starlette.responses import JSONResponse, StreamingResponse

from admin.platform import shared
from admin.platform import protocol_bridge as bridge
from admin.platform.loomy.core import client
from admin.platform.loomy.services import accounts as loomy_accounts
from admin.platform.loomy.services import throttle

logger = logging.getLogger("admin.platform.loomy.gateway")

#: 拦截路径（dispatch 据此判断要不要转交）
PATHS = (
    "/v1/chat/completions",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/responses",
    "/v1/models",
    "/v1/balance",
)

PUBLIC = "loomy"

def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    """读整型环境变量；**非法值回落默认值，启动绝不因配置崩**。"""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


#: 换号重试预算。可用环境变量覆盖（`LOOMY_MAX_ATTEMPTS`）。
#:
#: ## 默认值从 3 提到 8（2026-11-10，两处改动合并后的结论）
#:
#: 用户反馈「当前请求的额度已用尽，网关没在尝试使用其它账号的吗」。
#: 实测当时池子里有 **32 个可选号**（余额 > 0、不在冷却），请求却仍然报
#: 额度用尽 —— 因为循环上限是 3：只要前 3 个被选中的号都回了 402，
#: 就直接把错误甩给客户端。提到 8 之后，撞上几个当日额度用尽的号也能
#: 继续往后试；上限仍有意义（每次尝试占一个号的租约）。
MAX_ATTEMPTS = _env_int("LOOMY_MAX_ATTEMPTS", 8)

#: 在途已满时**排队等租约**的上限（秒）。`LOOMY_LEASE_WAIT` 可覆盖。
#:
#: ## 为什么不是 2.0（2026-11-30 修「503 all_cooling」）
#:
#: Loomy 的池子常常**只有一个号能服务某个模型**：当天实测 11 个 active 号里
#: 只有 1 个（acc=106）的 `/models` 含 `DeepSeek-V4.1-Flash`，其余 10 个只有
#: `spark-x2.6-low` / `spark-x2.6-4b`。`_prefilter_by_model` 会把那 10 个排掉
#: （正确：不排就要被上游静默换成 spark），于是**整个模型并发上限 = 那一个号**。
#:
#: 而 Loomy 上游建连要 3~40 秒（2026-11-30 实测 42 秒），客户端光是
#: 「生成标题 + 主对话」就有 2 并发。写死 2 秒时：第二个请求在 2 秒内等不到
#: 那个号（它还在途满），`select_account` 直接返回 None → 立刻
#: `503 all_cooling`（「11 个号可用但此刻排不上」）。用户体感就是模型完全不能用。
#:
#: 15 秒的依据：够让前一个请求建连完并释放租约，又不至于长到客户端先超时。
#: 15 秒的依据：够让前一个请求建连完并释放租约，又不至于长到客户端先超时。
#:
#: 2026-11-30 调整说明：`LOOMY_MAX_IN_FLIGHT` 压到 1 之后，第二个请求要**等到
#: 第一个跑完**（单次约 35 秒）才轮得到，15 秒不够，会在排队期就返回 429。
#: 默认给 90 秒：覆盖「前一个 + 自己」两轮建连，且网关的慢路径已经会提前发
#: 心跳帧，所以排队期客户端不会判死连接。
LEASE_WAIT_SECONDS = float(_env_int("LOOMY_LEASE_WAIT", 90, minimum=0) or 90)

#: Loomy 单号并发上限（默认 1）。`LOOMY_MAX_IN_FLIGHT` 可覆盖。
#:
#: 上游对**同一账号**的并发请求是共享算力的：实测 100 token 的请求，
#: 并发 1 → 31~40 秒，并发 2 → 76~148 秒，并发 3 → 189 秒，几乎线性劣化。
#: 开并发不提升吞吐，只让每个请求都更慢、更容易被客户端判超时。
#: 详见 `_pool_base_limit` 的说明。
LOOMY_MAX_IN_FLIGHT = _env_int("LOOMY_MAX_IN_FLIGHT", 1, minimum=0)

#: 上游 5xx（`kind == "upstream_error"`）失败后的**短冷却**秒数。
#: 上游抖动期，同一个号不该被每个新请求立刻重新撞一遍。
#: 环境变量 `LOOMY_UPSTREAM_COOL_SECONDS` 可覆盖，允许 0 = 不冷却。
UPSTREAM_COOL_SECONDS = _env_int("LOOMY_UPSTREAM_COOL_SECONDS", 15, minimum=0)

#: 上游限流（429 / 业务码 6004）后的**账号短冷却**秒数。
#:
#: 8 秒的依据：Loomy 的频控窗口是按「秒级突发」算的（实测 6004 提示
#: 「使用过于频繁，请稍后再试」后 5~10 秒即恢复）。取太短等于没退让，
#: 取太长会把唯一能服务某模型的号摘掉、把 503 变成常态。
#: 真正的长期保护是 `services/throttle` 的按号并发下调。
RATE_LIMIT_COOL_SECONDS = _env_int("LOOMY_RATE_LIMIT_COOL_SECONDS", 8, minimum=0)

#: 换号前需要退避的失败类型：只覆盖上游 5xx 与网络异常；
#: auth / quota_exceeded / 4xx 的既有行为**不变**。
BACKOFF_KINDS = ("upstream_error", "network")
#: 退避基数：第 1 次失败后 0.5s，第 2 次 1.0s，第 3 次 2.0s，封顶 3.0s。
BACKOFF_BASE_SECONDS = 0.5
#: 单次退避上限（秒）。
BACKOFF_MAX_SECONDS = 3.0


def _backoff_seconds(step: int) -> float:
    """第 `step` 次（从 1 开始）上游失败后、换号前的退避秒数。

    **按失败序号算，不做累加**：0.5 → 1.0 → 2.0 → …，封顶
    `BACKOFF_MAX_SECONDS`。只对 5xx / 网络类生效（`BACKOFF_KINDS`）。

    这是**边缘抖动**那一档的旧口径（无抖动）。实际换号退避请用
    `_retry_backoff_seconds(step, kind)` —— 它还会看失败类型，堵塞档起点更高。
    """
    if step < 1:
        step = 1
    return min(BACKOFF_BASE_SECONDS * (2 ** (step - 1)), BACKOFF_MAX_SECONDS)


#: 「平台侧堵塞」的失败类型：跟账号无关，是上游 / 传输层的问题。
#:
#: `network`      —— 连接被重置、读超时、TLS 断掉（`client._guarded` 归类）；
#: `bad_response` —— SSE 头都给了却一帧不出，或干脆回空体。
#: 两者都说明**上游此刻在堵**，不是这个号坏了。
CONGESTION_KINDS = ("network", "bad_response")

#: 堵塞退避基数（秒）。0.5 秒只够边缘节点换口气 —— 堵塞期一次重试就是白撞。
CONGESTION_BACKOFF_BASE_SECONDS = 1.5
#: 堵塞退避上限（秒）。
CONGESTION_BACKOFF_MAX_SECONDS = 6.0
#: 退避抖动比例（±15%）：同一波堵塞会同时打回多个请求，齐步重试只会再次聚团。
_RETRY_JITTER = 0.15


def _retry_backoff_seconds(step: int, kind: str = "") -> float:
    """换号前的退避秒数，**按失败类型分两档**（带抖动）。

    ## 为什么不能再用同一个 0.5s（2026-12-19：Loomy 平台堵塞）

    原来所有 `BACKOFF_KINDS` 共用 `_backoff_seconds`：第一次失败后只等
    500ms（日志里那条「重试延迟：518 毫秒」就是它 + 开销）。对边缘节点
    抖动（502/503/504，实测几百毫秒就恢复）够用；但对**平台堵塞**完全不
    够 —— 上游是真的在堵，0.5 秒后重试只会再堵一次，把重试预算在几秒内
    打光，客户端看到的是「反复重试、反复失败」。

      * 边缘抖动（`upstream_error`）：0.5s 起，封顶 3s（行为不变）；
      * 平台堵塞（`network` / `bad_response`）：1.5s 起，封顶 6s。

    抖动是必需的：堵塞期多个请求在同一时刻被打回，齐步退避会以固定周期
    再次聚团，把上游打得更堵。
    """
    if kind in CONGESTION_KINDS:
        base, cap = CONGESTION_BACKOFF_BASE_SECONDS, CONGESTION_BACKOFF_MAX_SECONDS
    else:
        base, cap = BACKOFF_BASE_SECONDS, BACKOFF_MAX_SECONDS
    delay = min(base * (2 ** (max(1, step) - 1)), cap)
    return delay * (1.0 + random.uniform(-_RETRY_JITTER, _RETRY_JITTER))


#: 上游上下文窗口（token）。`LOOMY_CONTEXT_TOKENS` 可覆盖。
#:
#: 用来给 `max_tokens` 算余量：上游（火山方舟）要求
#: `prompt_tokens + max_tokens <= context_window`，长对话时把 max_tokens
#: 固定在 24K 就会超限并回 400「请求有误」。
UPSTREAM_CONTEXT_TOKENS = _env_int("LOOMY_CONTEXT_TOKENS", 131072, minimum=0)

#: 上游网关抖动时的原地重试间隔（秒）。
UPSTREAM_RETRY_DELAY_S = 0.6

#: 算「上游网关抖动」的状态码：这几个跟账号无关，值得原地重试。
UPSTREAM_TRANSIENT_STATUS = frozenset({502, 503, 504})


def _is_vendor_param_rejection(exc) -> bool:
    """上游 400 是不是「不认识我发的某个参数」。

    ## 为什么（2026-11-30 用户实报）

    同一个客户端、同一个模型，昨天好好的一直用，今天突然 `400`。
    上游 detail 里露出实现方：

        {"error":{"message":"请求有误，请重试；若多次出现请更新应用版本",
                  "type":"invalid_request_error","param":null,"code":400,
                  "metadata":{"provider_name":"volces-ark"}}}

    网关为了关掉思考链会给上游塞 `chat_template_kwargs` / `enable_thinking`
    这类 vLLM 私有字段；上游后端一旦换成火山方舟，这些字段就是多余参数，
    直接 400。**同样的请求、同样的 token，去掉这几个字段就能过。**

    只对 400 + `invalid_request_error` 生效；参数不认才剥离重试，其它 400
    （比如真的 prompt 结构错了）不要盲目重发。
    """
    if int(getattr(exc, "status", 0) or 0) != 400:
        return False
    # 只认「HTTP 400 + 上游说参数不对」这一种。客户端侧校验错误
    # （`kind=invalid_request`，是我们自己抛的）不能重试 —— 摘参数也救不了。
    if getattr(exc, "kind", "") != "http_error":
        return False
    detail = str(getattr(exc, "detail", "") or "")
    return "invalid_request_error" in detail


def _should_retry_in_place(exc, attempt_idx: int) -> bool:
    """这个错误该不该**原地重试同一个号**（而不是冷却 + 排除 + 换号）。

    ## 为什么（2026-11-30 用户实报，已用直连上游验证）

    同一个 token、同一个模型，**直连上游实测** `HTTP 200 / 1.2~4.1 秒`。
    但走网关时每隔一会儿就 `503 all_cooling`（「1 个号可用但此刻排不上」）：

      · 上游 xunfei 边缘节点偶尔回 `502 Bad Gateway`（HTML 页面，
        见 `accounts.last_err_msg`）；
      · 网关按 `upstream_error` 处理 → 冷却 15 秒 + 把该号排除；
      · 池里只有它一个能服务这个模型 → 排除后立刻 503。

    502/503/504 是**边缘节点抖动**，跟账号无关，隔几百毫秒重试大概率就过。
    这类错误：不冷却、不排除，原地重试同一个号。
    """
    if attempt_idx >= MAX_ATTEMPTS - 1:
        return False
    if getattr(exc, "kind", "") != "upstream_error":
        return False
    return int(getattr(exc, "status", 0) or 0) in UPSTREAM_TRANSIENT_STATUS


def _auth_cool_seconds(account) -> int:
    """`auth`（100002「登录已失效」）的分级冷却。

    ## 为什么不能一律 600 秒（2026-11-30 实测）

    上游**会把临时风控伪装成 100002**。当天 15:37 那次：`/models` 用同一个
    token 照常返回 7 个模型，只有 `/chat/completions` 回 100002；把冷却清掉
    立刻重试就 200 了 —— 号根本没失效，只是被上游短暂挡住。

    而池子里常常只有 **1 个号**能服务某个模型（DeepSeek-V4.1-Flash 就是）。
    一次 600 秒冷冷却 = 那个模型直接停摆 10 分钟。

    所以按连续失败次数分级：
      · 第 1 次 → 60 秒（多半是上游抖动/风控瞬时）；
      · 第 2 次 → 180 秒；
      · 第 3 次起 → 600 秒（这时才更像 session 真的过期了）。
    """
    fails = int(getattr(account, "consecutive_fails", 0) or 0)
    if fails <= 0:
        return 60
    if fails == 1:
        return 180
    return 600


def _cool_seconds(kind: str) -> int:
    """失败后的冷却秒数（0 = 不冷却，下一个请求即可选回）。

    - `auth` / `quota_exceeded`：600 秒（票坏了 / 没额度，长时间摘掉是对的）
    - `rate_limit`：`RATE_LIMIT_COOL_SECONDS`（默认 8 秒）——**2026-11-30 新增**。
      原来返回 0：429 之后不冷却，下一个请求立刻又选中同一个号、又撞一次，
      越撞越狠，最后整号被上游降级（`/models` 只剩 spark）。短冷却 + 降并发
      （`services/throttle`）两条一起做才是完整的退让。
    - `upstream_error`（上游 5xx）：`UPSTREAM_COOL_SECONDS`（默认 15 秒），
      避免上游抖动期每个新请求都撞同一个号
    - 其它（4xx 类）：0，立刻可再选
    """
    if kind in ("auth", "quota_exceeded"):
        return 600
    if kind == "rate_limit":
        return RATE_LIMIT_COOL_SECONDS
    if kind == "upstream_error":
        return UPSTREAM_COOL_SECONDS
    return 0


#: 402 且余额为正（多半是该号没有请求的模型）时的**账号级短冷却**秒数。
#:
#: 取值只为「本轮换号 + 短暂避开」：按「额度耗尽」冷却 300s 会把号池
#: 越用越少，最终真的变成「全都没额度」。本轮已由 `exclude_identity`
#: 排掉，这里只需让这个号短暂避开，下一轮换号即可。
#:
#: ⚠ 与 `MODEL_MISS_COOL_SECONDS` **不是一回事**，别合并：那个是上游
#: 静默换模型时的 (账号×模型) 级冷却（默认 3600s，见
#: `_note_model_not_served`）—— 号本身健康、只是这个模型不可用，
#: 粒度是「号×模型」，不该整号摘掉；本常量是账号级、分钟级短冷却。
QUOTA_POSITIVE_COOL_SECONDS = 60


#: 上游「账号已被停用」的业务码（2026-11-13 实测）。
#:
#: 这类号的凭证没过期、余额列看着也够（同步接口还会回正数），但对话一律回
#: `{"code":"100003","desc":"账号已被停用"}`。只冷却没用 —— 冷却到期它又会
#: 排回队首，于是每个新请求都白撞一次。直接落 `disabled`，等人工或
#: 「失效复检」任务确认后再放开。
BANNED_BIZ_CODES = frozenset({"100003"})


#: 「上游没报错但悄悄换了模型」的 (账号×模型) 冷却秒数。
#:
#: Loomy 上游对账号不可用的模型**不返回错误**，而是用默认模型冒充请求的
#: 模型回包（2026-11-14 实测：12 个活跃号里 7 个请求 DeepSeek-V4.1-Flash
#: 都被换成 spark-x2.6-low，而 `/v1/models` 照常列出该模型）。不检测的话
#: 用户拿到的是错误模型的回答；不冷却的话选号每轮先撞这些号，每个请求
#: 白耗几次网络往返 —— 用户体感就是「loomy 慢 / 卡」。
MODEL_MISS_COOL_SECONDS = _env_int("LOOMY_MODEL_MISS_COOL_SECONDS", 3600)


#: 「先回字节」策略下，等上游建连的**快路径窗口**（秒）。
#:
#: 窗口内建连完成 → 走原来的路径，错误还能用真实 HTTP 状态码表达；
#: 超过窗口 → 先把响应头 + 一帧心跳发出去，再边等边转。
#:
#: 4 秒的依据：快失败（没有可用号 / 401 / 402 / 429）实测都在 1~2 秒内
#: 出结果；上游正常首帧则普遍 >4 秒，本来就需要心跳兜住。
#: 2.5 秒是 2026-11-20 实测后的取值：404/402/无号都在 1.5 秒内返回，
#: 再长只是让「已经慢的请求」更晚看到第一帧心跳。
EARLY_OPEN_WAIT_S = float(os.getenv("LOOMY_EARLY_OPEN_WAIT", "2.5") or 2.5)


def _model_mismatch(requested: str, served: str) -> bool:
    """上游回包的模型是否与请求的不是同一个（归一 key 对比）。

    大小写差异（`DeepSeek-V4.1-Flash` vs `deepseek-v4.1-flash`）不算替换；
    只有归一 key 都对不上（如请求 DeepSeek 回 spark-x2.6-low）才算。
    """
    from admin.model_alias import canonical_key

    requested = str(requested or "").strip()
    served = str(served or "").strip()
    if not requested or not served:
        return False
    if served.lower() == requested.lower():
        return False
    return canonical_key(served) != canonical_key(requested)


def _note_model_not_served(db, account, model: str, served: str) -> None:
    """(账号×模型) 级冷却：这个号不提供该模型，选号对同模型跳过它。

    与账号级冷却**互相独立**（同 `AccountModelCooldown` 的 6004/11102
    口径）：号本身是健康的，换个模型就能用，不能整号摘掉。**不抛异常**。
    """
    if account is None or not str(model or "").strip():
        return
    try:
        from datetime import datetime, timedelta

        from admin.models import AccountModelCooldown

        now = datetime.utcnow()
        until = now + timedelta(seconds=MODEL_MISS_COOL_SECONDS)
        reason = ("上游未提供该模型（回包 %s）" % (served or "?"))[:255]
        row = (db.query(AccountModelCooldown)
               .filter(AccountModelCooldown.account_id == account.id,
                       AccountModelCooldown.model == model)
               .first())
        if row is None:
            db.add(AccountModelCooldown(
                account_id=int(account.id or 0), model=model, until=until,
                kind="model_not_served", reason=reason,
                reset_source="substituted"))
        else:
            row.until = until
            row.kind = "model_not_served"
            row.reason = reason
            row.hits = int(row.hits or 0) + 1
        # 冷却只是「一时」的，能力快照才是「一直」的：顺手把该模型从这个号
        # 的清单里划掉，下一个请求在建连**之前**就会跳过它，不用再白等一次首包。
        loomy_accounts.forget_model(account, model)
        db.commit()
    except Exception:  # noqa: BLE001 - 冷却写失败不影响响应
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def _prefilter_by_model(db, realm: str, model: str, exclude: set[int]) -> None:
    """按「账号 × 模型」能力快照把**不可能服务**的号提前排掉。

    ## 为什么必须放在建连之前

    Loomy 对「这个号没有这个模型」不报错，而是拿默认模型顶包：
    2026-11-20 实测池子里 11 个 active 号只有 1 个有 `DeepSeek-V4.1-Flash`，
    其余 10 个一律回 `spark-x2.6-low`。网关只能「连上去 → 等首帧 →
    发现回包 model 不对 → 换号」，而**每个错号的首包要 3~25 秒**。

    于是 8 次尝试 = 客户端那边几分钟零字节。用户看到的就是
    「对话发送到上游，超时、没有任何响应」—— 而账号本身是好的：
    同一个号在官方客户端里（它只会列出该号真实拥有的模型）一直能用。

    有了快照，错号在选号阶段就被排除，请求直达能服务的号；
    一个号都服务不了时直接 404 + 可用模型清单，不再让客户端干等。
    """
    from admin.model_alias import canonical_key
    from admin.models import Account

    if not model:
        return
    try:
        rows = (db.query(Account)
                .filter(Account.platform == loomy_accounts.PLATFORM,
                        Account.status == "active")
                .all())
    except Exception:  # noqa: BLE001 - 快照读失败不能影响主链路
        logger.debug("Loomy 能力快照查询失败", exc_info=True)
        return
    if not rows:
        return
    realm_cond = str(realm or "")
    if realm_cond:
        rows = [row for row in rows
                if not getattr(row, "domain", "") or row.domain == realm_cond]

    target = canonical_key(model)
    catalog: set[str] = set()
    capable: list = []
    unknown: list = []
    for row in rows:
        ids = loomy_accounts.model_ids_of(row)
        if not ids:
            unknown.append(row)
            continue
        catalog.update(ids)
        if any(canonical_key(name) == target for name in ids):
            capable.append(row)

    if not capable and not catalog:
        # 目录一次都没同步过：无从判断，保持原行为，同时后台补一次同步。
        loomy_accounts.schedule_model_sync(realm_cond)
        return

    complete = not unknown  # 所有 active 号都有目录 = 结论可信
    if not capable:
        loomy_accounts.schedule_model_sync(realm_cond)
        if complete:
            available = ", ".join(sorted(catalog)[:12]) or "（上游目录为空）"
            # 顺手说清「是没人有这个模型，还是号都被上游降级了」：
            # 2026-11-30 实测 11 个号里 10 个的 /models 只剩 spark-x2.6-*，
            # 那是被限流/降权的信号，不是「这个号本来就没有」。
            degraded = sum(
                1 for row in rows
                if loomy_accounts.catalog_health(row).get("degraded"))
            hint = ("；另有 %d 个号已被上游降级（/models 只剩 spark 系），"
                    "换模型也建议先确认号的状态" % degraded) if degraded else ""
            raise shared.PlatformRejected(
                404,
                "Loomy 上游当前没有账号提供模型 %s。可用模型：%s%s%s"
                % (model, available, hint, _catalog_mismatch_hint(db, model)),
                kind="invalid_request_error", code="model_not_found")
        # 还有号没同步过：不能断言「没有」，让请求继续试
        return

    capable_ids = {int(row.id or 0) for row in capable}
    others = [row for row in rows if int(row.id or 0) not in capable_ids]
    if capable_ids - exclude:
        # 有能服务的号：连「目录未知」的号也不试 —— 白等一次首包就是几秒到几十秒。
        for row in others:
            exclude.add(int(row.id or 0))
    else:
        # 能服务的号本轮都已被排掉（上一个请求刚失败过）：只放「目录未知」的号
        # 进来兜底，明确不服务的号仍然不碰。
        for row in others:
            if loomy_accounts.model_ids_of(row):
                exclude.add(int(row.id or 0))


def _catalog_mismatch_hint(db, model: str) -> str:
    """「模型配置里有、号的能力快照里没有」时说清原因与下一步。

    ## 为什么需要这句话（2026-12-19 线上）

    用户点了「同步模型」，控制台的模型配置里确实出现了
    `deepseek-v4.1-flash-1214`，可一调用还是 404。原因是两条数据源不同：

      * `POST /api/models/sync` 写的是 `model_configs`（**控制台列表**）；
      * 选号用的是每个号自己的 `/models` 快照（`credits_snapshot.model_ids`）。

    两者不一致时，404 只说「没有账号提供这个模型」+ 一串可用模型，
    用户会以为「同步没生效」或「模型被吞了」，完全看不出该做什么。
    这里补一句，把「配置里有 / 号里没有」这个事实直接讲出来。

    `db` 可能是测试里的假对象（只有 query().filter().all()），
    所以全程按「查不到就返回空串」处理，绝不因为提示失败影响 404 本身。
    """
    from admin.model_alias import canonical_key, model_display
    from admin.models import ModelConfig

    target = canonical_key(model)
    if not target:
        return ""
    try:
        rows = (db.query(ModelConfig)
                .filter(ModelConfig.platform == loomy_accounts.PLATFORM,
                        ModelConfig.enabled == 1).all())
    except Exception:  # noqa: BLE001 - 提示拿不到就不提示
        return ""
    for row in rows:
        mid = str(getattr(row, "model_id", "") or "")
        if not mid:
            continue
        meta = getattr(row, "upstream_metadata", None)
        if canonical_key(mid, model_display(meta)) == target:
            return ("；该模型在「模型配置」里有，但池里没有任何号的 /models 快照声明它 ——"
                    "多半是这个号没开通或被上游降级，先「同步模型目录」并确认号状态，"
                    "仍不行就换一个有该模型的号")
    return ""


def _maybe_disable(db, account, exc: "client.UpstreamError") -> bool:
    """账号被上游停用 -> 落 disabled。**不抛异常**。

    返回是否真的改了状态（调用方不需要，留给测试用）。
    """
    if account is None:
        return False
    code = str(getattr(exc, "code", "") or "")
    message = str(getattr(exc, "message", "") or "")
    banned = (code in BANNED_BIZ_CODES
              or "账号已被停用" in message
              or "已被停用" in message)
    if not banned:
        return False
    try:
        if account.status != "disabled":
            account.status = "disabled"
            account.last_err_msg = message[:255]
            db.commit()
            logger.warning("Loomy 账号 %s 已被上游停用，已落 disabled", account.id)
            return True
    except Exception:  # noqa: BLE001 - 写状态失败不能影响响应
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
    return False


#: 本网关构造「上游连不上」时回的 code（`kind == "network"`）。
#: 与「上游真的回了 5xx」区分开：前者是 *我们* 没拿到响应。
UNREACHABLE_CODE = "upstream_unreachable"

#: 可被网关合成 503 时附带的客户端重试建议（秒）。
SYNTHETIC_RETRY_AFTER = "3"


def _status_of(exc: "client.UpstreamError") -> tuple[int, bool]:
    """把上游错误映射成回给客户端的 `(HTTP 状态码, 是否可被网关合成)`。

    * 真实的 HTTP 状态（100..599）→ **原样透传**（真的 502 还是 502）；
    * `status` 为 0 / None / 越界 → 按 `kind` 合成 **503**。

    为什么用 503 而不是 504：`kind == "network"` 是超时之外的合集
    （连接被拒 / DNS / TLS 全都归进来），504 的语义太窄；而且
    `admin/platform/dispatch.py` 的 `_RETRYABLE_STATUS` 含 503，
    合成 503 才能继续跨平台换路。
    """
    try:
        raw = int(exc.status or 0)
    except (TypeError, ValueError):
        raw = 0
    if 100 <= raw <= 599:
        return raw, False
    return 503, True


async def _body_of(request) -> dict:
    """读 JSON body；GET/HEAD 无 body，直接返回空（读了会卡住）。"""
    if request.scope.get("method", "GET").upper() in ("GET", "HEAD", "OPTIONS"):
        return {}
    cached = request.scope.get("_wb_body")
    if isinstance(cached, bytes) and cached:
        try:
            data = json.loads(cached)
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _realm(request) -> str:
    _storage, realm, _spec = shared.locate(request, PUBLIC)
    return realm or "cn"


def _client_ip(request) -> str:
    try:
        from admin.client_ip import request_ip

        return request_ip(request)
    except Exception:  # noqa: BLE001
        return ""


#: 上游错误里「传输层根本没拿到 HTTP 响应」时回给客户端的错误码。
#: 与 `kind == "network"` 对应，好让面板 / 日志把「网络类失败」与
#: 「上游**真的**回了 5xx」分开 —— 两者以前都长成 `upstream_error` + 502。
UNREACHABLE_CODE = "upstream_unreachable"

#: 由本网关合成的 503 附带的客户端重试间隔（秒）。
SYNTHETIC_RETRY_AFTER = "3"


def _status_of(exc: client.UpstreamError) -> tuple[int, bool]:
    """上游错误 -> 回给客户端的 `(HTTP 状态码, 是否由本网关合成)`。

    ## 为什么要重写这段（2026-11-10 契约修复 ⑤）

    旧实现是 `status = exc.status or 502`，再来一句越界兜 `502`。
    `exc.status == 0` 的真实含义是「**传输层根本没拿到 HTTP 响应**」
    （`admin/platform/loomy/core/client.py:233` 网络失败 / `:247` 返回非
    JSON），它是 falsy，于是被兜成 **502** —— 面板上的超时 / 连接重置就
    显示成「HTTP 502」，跟上游**真的**回 502 混为一谈。

    ## 现在的规则

    * 上游真的给了 HTTP 状态（100..599）→ **原样透传**；
      上游 502 必须还是 502，不得改写。**越界值（<100 或 >599）也不再兜 502**。
    * `status` 为 0 / None / 越界 → 由 `kind` 合成 **503**：
      `network`（超时 / 连接重置 / DNS / TLS）与其它（如 `bad_response`）
      都是 503。两者的区分信息在响应体 `code` 与日志的 `kind` 里，不靠状态码。

    ## 为什么网络类选 503 而不是 504（二选一，依据）

    1. **语义**：`kind == "network"` 是超时之外的合集 —— `client.py:231-234`
       那句 `except Exception` 把连接被重置 / DNS 解析失败 / TLS 失败都归进来。
       504 的规范含义是「网关等上游响应超时」，对连接重置属于过度声明；
       503「服务暂时不可用」才是诚实的统称。
    2. **契约**：`admin/platform/dispatch.py:66`
       `_RETRYABLE_STATUS = frozenset({404, 502, 503})`（只读核对，未改）
       用它决定**跨平台换路**。503 仍会被换到下一个候选平台；
       504 **不在集合里**（`admin/platform/dispatch.py:1426`），会让网络抖动
       恰好丢掉跨平台兜底 —— 那是回归。`admin/routers/proxy.py:1907`
       也把 503 计入可重试、`:3468` 还会为它补 Retry-After。
    """
    try:
        raw = int(exc.status or 0)
    except (TypeError, ValueError):
        raw = 0
    if 100 <= raw <= 599:
        return raw, False
    return 503, True


def _fail(exc: client.UpstreamError) -> JSONResponse:
    # **把上游原始错误完整记下来**：Loomy 的 400 只回「请求失败（HTTP 400）」，
    # 看不出到底哪里不合法。detail 里是上游原文，必须落日志才排得动。
    try:
        logger.warning("Loomy 上游失败 kind=%s status=%s msg=%s detail=%s",
                       getattr(exc, "kind", ""), getattr(exc, "status", ""),
                       str(getattr(exc, "message", ""))[:200],
                       str(getattr(exc, "detail", ""))[:600])
    except Exception:  # noqa: BLE001
        pass
    status, synthetic = _status_of(exc)
    # 上游真给了 HTTP 状态就原样透传；只有传输层没拿到响应时才合成 503。
    # network 类保留 upstream_unreachable，避免与上游真 5xx 混名。
    extra = None
    if synthetic:
        extra = {"code": (UNREACHABLE_CODE if exc.kind == "network"
                          else (exc.code or "upstream_error"))}
    response = shared.upstream_error_response(
        exc, platform=PUBLIC, status=status, extra=extra,
        hint=("网关没有收到上游 HTTP 响应（网络/传输层失败）" if synthetic else ""))
    if synthetic:
        response.headers["Retry-After"] = SYNTHETIC_RETRY_AFTER
    return response


#: 上游（OpenAI 兼容 /chat/completions）接受的角色。
#: 2026-11-05 修正：官方 3065 客户端（agentApi）打同一上游端点的 498 条
#: 真实请求体里，`tool` 消息（175 条）与 assistant `tool_calls`（122 条）
#: **原样透传，490/490 全部 200** —— 之前「上游只认三种角色」的判断是错的，
#: 把 tool 转成 user 文本反而导致 call 工具调用不生效。
_UPSTREAM_ROLES = frozenset({"system", "user", "assistant", "tool"})


def normalize_messages(raw) -> list[dict]:
    """把 messages 归一成上游能接受的样子。

    ## 为什么必须做

    `developer` 是 OpenAI 较新的角色，DSH 这类 harness 在**开推理时**
    会用它承载系统提示（还把整段 system prompt 塞进去），上游不认，
    需要归一成 `system`。

    ## 归一规则（2026-11-05 起改为**结构化透传**）

    * `developer` -> `system`（它本来就是系统提示的语义）
    * `tool` -> **原样保留**（含 `tool_call_id` / `name`），上游实测接受；
      老式 `function` 角色没有 call id 结构，降级为 user 文本
    * assistant 的 `tool_calls` -> **原样保留**（不再压成 JSON 文本块）。
      之前转文本的后果：模型把上一轮调用读成「一段描述」，
      参数经常缺引号/少括号，客户端解析失败直接中断
    * 未知角色 -> 丢弃
    * `system` **全部前置**（中途出现的 system 会失去指令权重）
    * content 数组仍取文本块（上游文本协议）；assistant 工具调用消息的
      `content: null` 保留 —— 那是标准 OpenAI 形状
    """
    if not isinstance(raw, list):
        return []
    systems: list[dict] = []
    others: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        if role == "developer":
            role = "system"
        elif role == "function":
            # 老式 function 角色语义等同工具结果。PR #18 实测上游接受
            # role=tool，所以归一到 tool 并保留调用标识，不再降级成 user 文本
            # （降级会让模型把结果当成又一条用户消息，重复发起同一调用）。
            role = "tool"
        if role not in _UPSTREAM_ROLES:
            continue
        content = item.get("content")
        if isinstance(content, list):
            # 兼容 parts 数组：只取文本块
            parts = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(str(block.get("text") or ""))
                elif isinstance(block, str):
                    parts.append(block)
            content = "".join(parts)
        # content=None 只允许标准 OpenAI 形状
        # `{"role":"assistant","content":null,"tool_calls":[...]}`；
        # 其余空消息直接丢，避免上游把空输入当非法请求。
        _has_calls = isinstance(item.get("tool_calls"), list)
        if content is None and not (role == "assistant" and _has_calls):
            continue
        message = {"role": role, "content": content}
        if role == "tool":
            # 工具结果**原样透传**（含调用标识）：上游实测接受 role=tool。
            # 丢掉 tool_call_id 的话模型不知道结果对应哪次调用，会重复调用。
            _tcid = item.get("tool_call_id")
            if _tcid:
                message["tool_call_id"] = str(_tcid)
            elif item.get("name"):
                # function 角色没有 tool_call_id，用 name 兜住配对凭据
                message["tool_call_id"] = str(item["name"])
            if item.get("name"):
                message["name"] = str(item["name"])
        if role == "assistant" and isinstance(item.get("tool_calls"), list):
            # assistant 的工具调用**原样保留**（不再压成 JSON 文本块）：
            # 官方 3065 客户端就是结构化透传，实测上游全部 200。转文本会让
            # 模型把调用读成「一段描述」，参数经常缺引号/少括号。
            # 唯一例外：协议要求 arguments 是字符串；客户端传对象时序列化回去。
            calls = []
            for call in item["tool_calls"]:
                if not isinstance(call, dict):
                    continue
                c = dict(call)
                fn = c.get("function")
                if isinstance(fn, dict) and not isinstance(fn.get("arguments"), str):
                    fn = dict(fn)
                    fn["arguments"] = json.dumps(fn.get("arguments"), ensure_ascii=False)
                    c["function"] = fn
                calls.append(c)
            message["tool_calls"] = calls
        if role == "system":
            systems.append(message)
        else:
            others.append(message)
    return systems + others


def _thinking_requested(body: dict) -> str:
    """下游是否**明确要**思考；要的话返回档位（空串表示没要）。

    以前这里是无条件 `enable_thinking=False` —— 后果是用户把
    `reasoning_effort` 设成 high/xhigh/max 也照样被网关按死，面板上看
    「档位没生效」，其实是网关把请求改写成了「不要思考」。

    规则和 `shared.reasoning_effort_of` 对齐：`off/none/minimal` 视为不要，
    其余档位（含 Anthropic 的 `thinking.budget_tokens`）视为要。
    """
    from admin.platform.shared import reasoning_effort_of

    effort = reasoning_effort_of(body)
    if not effort:
        return ""
    if effort in ("off", "none", "minimal"):
        return ""
    return effort


def _apply_no_think(body: dict, *, strip_vendor: bool = False) -> dict:
    """按下游意图决定「要不要思考」，并给够输出预算。

    默认（下游没说要思考）关掉推理链 —— 上游 reasoning 模型会**无视
    max_tokens 跑满思考链**，导致 `finish_reason: length` 且 `content: ""`，
    看起来像「空回复」，其实是正文还没开始就被截断。

    但**下游明确要了档位**（`reasoning_effort` = low/medium/high/xhigh/max）
    时必须尊重：打开 `enable_thinking` 并把档位原样带给上游。否则这个参数
    在 Loomy 上就是个摆设 —— 客户端以为调高了推理强度，实际被网关抹平。

    ## `strip_vendor`（2026-11-30 修上游 400）

    `chat_template_kwargs` / `enable_thinking` 是 vLLM 系私有字段，上游换到
    火山方舟那侧（400 的 `metadata.provider_name=volces-ark`）时不一定认。
    收到 `400 invalid_request_error` 后用 `strip_vendor=True` 重试一次：
    只保留标准 OpenAI 字段，把私有字段全部摘掉。
    """
    out = dict(body)
    requested = _thinking_requested(body)
    params = dict(out.get("chat_template_kwargs") or {})
    if requested:
        params["enable_thinking"] = True
        out["enable_thinking"] = True
        # 上游认的是 OpenAI 的 `reasoning_effort`；档位名原样带过去，
        # 不支持的档位由上游决定「忽略」还是「报错」，网关不擅自降级。
        if requested.isdigit() or ":" in requested:
            # `budget:8192` / `adaptive` 这类不是上游枚举值：转成等价档位
            try:
                budget = int(requested.split(":", 1)[1])
            except (IndexError, ValueError):
                budget = 0
            if budget:
                out["reasoning_effort"] = ("low" if budget <= 2048 else
                                           "medium" if budget <= 8192 else "high")
        else:
            out["reasoning_effort"] = requested
    else:
        params.setdefault("enable_thinking", False)
        out.setdefault("enable_thinking", False)
    out["chat_template_kwargs"] = params
    if strip_vendor:
        for key in ("chat_template_kwargs", "enable_thinking", "reasoning_effort"):
            out.pop(key, None)

    # **`max_tokens` 必须放大**。
    #
    # Loomy 的 DeepSeek-V4.1-Flash 是**只能推理**的模型：
    # 实测 `enable_thinking:false`、`chat_template_kwargs`、`/no_think`
    # 三种关思考手段**全部无效**，它一定先跑完思考链才出正文。
    #
    # 后果：客户端给 `max_tokens: 32` 时，32 个 token 全被 reasoning 吃掉，
    # `finish_reason: length` 且 `content: ""` —— 看起来像「模型不回复」。
    # 实测 max_tokens=200 就正常出正文了。
    #
    # 所以给一个**思考预算下限**：客户端要得少也补到 512，
    # 但不超过 8192（避免要长文时被额外收费）。
    # **`max_tokens` 必须按输入长度动态放大**。
    #
    # Loomy 的 DeepSeek-V4.1 只能推理，先跑完思考链才出正文。实测：
    #   短提示 + max_tokens=100  -> 正文 13 字（512 下限兜住了）
    #   长提示 + max_tokens=512  -> finish_reason=length，**正文 0 字**
    #     （512 token 全被思考吃掉，usage.reasoning_tokens=512）
    #
    # 所以下限要跟输入规模挂钩：输入越长、思考越久。这里按「输入字符数的
    # 2 倍 + 512」估算思考预算，并给足正文空间。
    try:
        want = int(out.get("max_tokens") or 0)
    except (TypeError, ValueError):
        want = 0
    # 输入规模（字符数，中文按 1 算，够用）
    _chars = 0
    for _m in out.get("messages") or []:
        _c = _m.get("content")
        if isinstance(_c, str):
            _chars += len(_c)
        elif isinstance(_c, list):
            for _b in _c:
                if isinstance(_b, dict):
                    _chars += len(str(_b.get("text") or ""))
    # 思考预算：**Loomy 的思考链会吃掉几千到上万 token**。
    #
    # 实测同一段提示词：
    #   max_tokens=4000   -> finish=length，正文 0 字（全被思考吃光）
    #   max_tokens=8000   -> finish=length，正文 6402 字（还是被截）
    #   max_tokens=16000  -> finish=stop，  正文 9069 字  ✅
    #
    # 所以下限必须够大：**给 16384**（多数上游的单次输出上限），
    # 不能只给 4096 —— 那等于把慢思考模型永久截断，表现是「回复到一半停住」
    # 或「正文 0 字」，用户很难判断是模型问题还是网关问题。
    # 客户端显式要得更多时，放宽到 32768。
    _floor = 16384 + min(8192, _chars * 2)
    if want < _floor:
        target = _floor
    elif want > 32768:
        target = 32768
    else:
        target = want
    # **按上下文余量收敛**（2026-11-30 修上游 400「请求有误」）。
    #
    # 上游 `DeepSeek-V4.1-Flash` 背后是火山方舟（400 的 detail 里
    # `metadata.provider_name=volces-ark`），它要求
    # `prompt_tokens + max_tokens <= context_window`。
    # 我们上面把 max_tokens 抬到 16K~24K 是为了让思考链有空间，但**长对话**时
    # prompt 本身就十几万 token，两者一加就超了 —— 上游直接回
    # `400 请求有误，请重试`，客户端只看到一句没头没尾的 400。
    #
    # 估算：中文约 1 字 1 token、英文约 4 字符 1 token，按「字符数 / 2」保守估。
    if UPSTREAM_CONTEXT_TOKENS > 0 and _chars > 0:
        budget = UPSTREAM_CONTEXT_TOKENS - (_chars // 2) - 2048
        if budget > 0 and target > budget:
            target = max(1024, budget)
    if target != want:
        out["max_tokens"] = int(target)

    # `/no_think` 前缀对 Loomy **无效**（实测它会把这三个字当正文念出来），
    # 所以只在**确实要关思考**时才拼；用户明确要思考时拼上去等于往 prompt
    # 里塞垃圾，既污染输入，也白白拉低缓存命中。
    if not requested:
        messages = normalize_messages(out.get("messages") or [])
        # ⚠️ 归一后为空时**不要回写**。
        # normalize_messages 会丢弃无法识别的角色；全被丢光还回写，
        # 就是把空数组发给上游 -> `400 messages 不能为空`（PR #18 定位的
        # 第二个来源）。保留原始 messages，让上游看到真实输入、报错更准确。
        if messages:
            for index in range(len(messages) - 1, -1, -1):
                item = messages[index]
                if not isinstance(item, dict) or item.get("role") != "user":
                    continue
                content = item.get("content")
                # 只给真正的用户文本加前缀：空串跳过，避免生成
                # "/no_think " 这种只有前缀没有内容的消息。
                if (isinstance(content, str) and content.strip()
                        and not content.lstrip().startswith("/no_think")):
                    messages[index] = {**item, "content": "/no_think " + content}
                break
            out["messages"] = messages
    return out


def _pool_base_limit() -> int:
    """Loomy 单号在途上限（`LOOMY_MAX_IN_FLIGHT`，默认 1）。

    ## 为什么默认是 1，不是全局的 3（2026-11-30 实测延迟归因）

    拿线上 usage_logs 对同一批 100 token 请求做回归，并发数和耗时是**线性**的：

        并发 1 → 31~40 秒
        并发 2 → 76~148 秒
        并发 3 → 189 秒（3 分 09 秒）

    首字时间与总耗时**完全相等**（ttfb == latency），说明上游是非流式接口、
    要等整包返回；同时它对**同一个账号**的并发请求是**共享算力**的 ——
    开 3 个并发不会提升吞吐，只会让每一个都慢 3 倍，客户端更容易判超时。

    所以并发压到 1、让网关自己排队：第 1 路 ~35 秒出结果，第 2 路等它
    完成再走。总吞吐不变，但**每个请求的延迟不再爆炸**。
    """
    try:
        from admin.pool import POOL

        base = int(getattr(POOL, "max_in_flight", 0) or 0)
    except Exception:  # noqa: BLE001 - 观测失败按「不限」处理
        base = 0
    cap = LOOMY_MAX_IN_FLIGHT
    if cap > 0 and (base <= 0 or base > cap):
        return cap
    return base


def _lease(account) -> bool:
    """占一个在途名额；上限取「Loomy 单号上限」与「限流动态上限」的较小值。

    ## 为什么不用 `shared.lease`（2026-11-30）

    上游开始限并发后，「撞一次 429 就当没事、下个请求继续打」会把号打成
    永久降级（`/models` 只剩 spark）。`shared.lease` 只认全局上限和冷号回温，
    表达不了「这个号刚被限流，先只放它 1 个在途」。动态上限由
    `services/throttle` 维护，见那里的说明。
    """
    account_id = getattr(account, "id", None)
    if not account_id:
        return False
    base = _pool_base_limit()
    if base <= 0:
        from admin.platform import shared

        return shared.lease(account)
    cap = throttle.cap_for(account, base=base) or base
    from admin.pool import POOL

    return bool(POOL.inflight.acquire(POOL.key_for(account), cap))


def _note_rate_limited(account, exc) -> None:
    """上游限流（429 / 业务码 6004）：把该号的并发上限降一档。

    与 `_cool_seconds` 的账号冷却**互补**：短冷却负责「这几个请求别撞」，
    降并发负责「恢复后别再一口气打满」。两条都做，号才不会被越撞越狠。
    """
    limit = throttle.on_rate_limited(account, base=_pool_base_limit())
    if limit:
        logger.warning(
            "Loomy 账号 %s 被上游限流（%s），并发上限降到 %d",
            getattr(account, "id", "?"),
            str(getattr(exc, "message", "") or "")[:60] or "429", limit)


def _select_for_model(db, key, realm: str, model: str, exclude: set[int]):
    """为本模型选一个号；「忙」不等于「没号」，所以选不到时要忽略在途再选一次。

    ## 为什么必须重选一次（2026-11-30 修 503 all_cooling）

    `POOL.available()` 会把**在途已满**的号滤掉。Loomy 的池子里常常只有一个号
    能服务某个模型（见 `LEASE_WAIT_SECONDS` 的说明：11 个 active 号只有 1 个有
    `DeepSeek-V4.1-Flash`）。那个号一被占用，`select_account()` 就返回 `None`，
    调用方于是报 `503 all_cooling`「11 个号可用但此刻排不上」—— 号明明在，只是忙。

    带 `ignore_capacity=True` 再选一次，把「忙」交给调用方的 `lease()` 失败分支
    去排队（0.15s 一轮，直到 `LEASE_WAIT_SECONDS` 用完才回 429）。
    `exclude_ids` 已经把「不服务这个模型的号」排掉了，所以这里不会选到错号。
    """
    account = shared.select_account(
        db, storage=loomy_accounts.PLATFORM, realm=realm, key=key,
        model=model, exclude_ids=exclude,
        # 余额为 0 的号调用必被上游 402 打回：直接不进候选，
        # 而不是先撞一次再冷却（见 shared.select_account 的说明）。
        min_balance=0)
    if account is not None:
        return account
    return shared.select_account(
        db, storage=loomy_accounts.PLATFORM, realm=realm, key=key,
        model=model, exclude_ids=exclude, min_balance=0,
        ignore_capacity=True)


#: 唯一可服务号处于短冷却时，请求最多等多久（秒）。`LOOMY_COOL_WAIT` 可覆盖。
COOL_WAIT_MAX_SECONDS = _env_int("LOOMY_COOL_WAIT", 30, minimum=0)


def _cooling_wait(db, realm: str, model: str, exclude: set[int]) -> float:
    """能服务该模型、但**正在冷却**的号还要等多少秒（0 = 没有可等的）。

    ## 为什么必须等（2026-11-30 用户实报）

    池里只剩 1 个号能服务 `DeepSeek-V4.1-Flash` 时，它挨一发上游 502 就会
    `upstream_error` 冷却 15 秒。这 15 秒里每个请求都立刻收到
    `503 all_cooling`（「1 个号可用但此刻排不上」）—— 用户体感是
    「刚才还能用，突然就挂了」，而且**重试也没意义**（冷却还没到点）。

    把剩余时间算出来，让请求等冷却结束再选一次：体验从「直接失败」
    变成「慢十几秒但成功」。
    """
    from datetime import datetime

    from admin.model_alias import canonical_key
    from admin.models import Account

    text = str(model or "").strip()
    if not text:
        return 0.0
    now = datetime.utcnow()
    try:
        rows = (db.query(Account)
                .filter(Account.platform == loomy_accounts.PLATFORM,
                        Account.status == "active",
                        Account.cool_until.isnot(None),
                        Account.cool_until > now)
                .all())
    except Exception:  # noqa: BLE001 - 算不出来就按「没有可等的」处理
        logger.debug("Loomy 冷却剩余时间计算失败", exc_info=True)
        return 0.0
    target = canonical_key(text)
    realm_cond = str(realm or "")
    best = 0.0
    for row in rows:
        if int(row.id or 0) in exclude:
            continue
        if realm_cond and getattr(row, "domain", "") and row.domain != realm_cond:
            continue
        ids = loomy_accounts.model_ids_of(row)
        # 有目录且明确不服务该模型 -> 等它也没用
        if ids and not any(canonical_key(name) == target for name in ids):
            continue
        remain = (row.cool_until - now).total_seconds()
        if 0 < remain and (best <= 0 or remain < best):
            best = remain
    return best


def _wait_for_cooling(db, realm: str, model: str, exclude: set[int]) -> bool:
    """等冷却结束并重选一次。返回是否等到了（调用方据此决定要不要继续）。"""
    if COOL_WAIT_MAX_SECONDS <= 0:
        return False
    wait = _cooling_wait(db, realm, model, exclude)
    if wait <= 0 or wait > COOL_WAIT_MAX_SECONDS:
        return False
    logger.info("Loomy 可服务 %s 的号还在冷却，等 %.1fs 再选（避免直接 503）",
                model, wait)
    time.sleep(wait + 0.4)
    return True


def _attempt(db, request, key, body: dict, realm: str):
    """选号 + 租约 + 调上游（换号重试）。

    **必须在工作线程里执行**（见 `_forward`）：本函数从头到尾是同步的
    —— SQLAlchemy 同步会话 + `client.chat_completions` 里的 `urlopen`。
    直接跑在事件循环线程上时，一次上游卡顿会把整个单进程服务冻住
    （2026-11-05 线上「导入账号卡死」就是这么来的：`DEFAULT_TIMEOUT`
    是 600 秒，期间所有请求、控制台、同步接口全部无响应）。
    """
    model = str(body.get("model") or "")
    exclude: set[int] = set()
    # 建连之前按能力快照排号（错号只会被上游静默换成默认模型，白等首包）
    _prefilter_by_model(db, realm, model, exclude)
    last_error: client.UpstreamError | None = None
    #: 触发退避的上游失败次数（只统计 upstream_error / network），
    #: 用来算退避时长 —— **按序号算，不累加**。
    fail_step = 0
    attempt_idx = 0
    lease_deadline = time.monotonic() + LEASE_WAIT_SECONDS
    #: 全部候选号都被上游「静默替换模型」时，兜底返回最后一个替换结果
    #: （有回答总比报错强；回包里的 model 字段如实反映真正服务的模型）。
    substituted: tuple | None = None
    #: 收到上游 400 后置 True：下一次尝试只发标准字段（见 `_apply_no_think`）。
    strip_vendor = False
    while attempt_idx < MAX_ATTEMPTS:
        account = _select_for_model(db, key, realm, model, exclude)
        if account is None and _wait_for_cooling(db, realm, model, exclude):
            account = _select_for_model(db, key, realm, model, exclude)
        if account is None:
            break
        if not _lease(account):
            # 租约失败 = 这一瞬间并发满了。**不是坏号**，不能加入 exclude
            # （那会把它从整轮里抹掉，随后又报「没有号」）。逐字对齐
            # qoder/gateway.py:192-198：discard 掉 + 0.15s 退避后重选，
            # 让排队的请求自然消化。
            exclude.discard(account.id)
            if time.monotonic() >= lease_deadline:
                raise shared.PlatformRejected(
                    429, "Loomy 账号当前都在使用中，请稍后重试。",
                    kind="server_error", code="account_capacity_full",
                    headers={"Retry-After": "3"})
            time.sleep(0.15)
            continue
        attempt_idx += 1
        started = time.perf_counter()
        try:
            data = loomy_accounts.ensure_token(db, account)
            result = client.chat_completions(
                loomy_accounts.token_of(data), realm,
                _apply_no_think(body, strip_vendor=strip_vendor),
                account_id=int(account.id or 0))
            # **contextvar 只在设置它的线程上下文里可见**。这段跑在工作线程，
            # 事件循环那边的 `_bill` 读不到，必须在这里取出来随结果带回去。
            stats = {
                "ttfb_ms": int(client.LAST_TTFB_MS.get() or 0),
                "total_ms": int(client.LAST_TOTAL_MS.get() or 0),
            }
            # **静默替换检测**（2026-11-14）：Loomy 对账号不可用的模型不报
            # 错，而是用默认模型（spark-x2.6-low）冒充回包。检测到就把它
            # 当成「这个号不提供该模型」处理 —— (账号×模型) 冷却 + 换下一个
            # 号重试。号本身没坏（模型级冷却，不动账号状态）。
            served = str((result or {}).get("model") or "")
            if _model_mismatch(model, served):
                logger.info(
                    "Loomy 上游静默替换模型 acc=%s %r -> %r，换号重试",
                    account.id, model, served)
                _note_model_not_served(db, account, model, served)
                # 覆盖兜底结果前，先释放上一个被保存号的租约；
                # 最后保存的这一个**保持租约**，交由 `_forward` 的
                # `_settle` 统一释放 + 记成功（与正常成功路径同契约）。
                if substituted is not None:
                    shared.release(substituted[1])
                shared.exclude_identity(db, exclude, account)
                substituted = (result, account, started, stats)
                continue
            return result, account, started, stats
        except client.UpstreamError as exc:
            shared.release(account)
            if exc.kind == "rate_limit":
                # 上游开始限并发：先按号退让，再换号（见 services/throttle）。
                _note_rate_limited(account, exc)
            if (_is_vendor_param_rejection(exc) and not strip_vendor):
                # 400 invalid_request_error：多半是上游换了实现方（火山方舟）
                # 不认 vLLM 私有字段。摘掉 chat_template_kwargs / enable_thinking /
                # reasoning_effort，用标准字段重试同一个请求一次。
                strip_vendor = True
                logger.warning("Loomy 上游 400（%s），剥离私有参数重试",
                               str(getattr(exc, "code", "") or "400"))
                continue
            if _should_retry_in_place(exc, attempt_idx):
                # 上游网关抖动（502/503/504）：**原地重试同一个号**。
                # 不能走下面那条「冷却 + 排除该号」的路 —— 池里常常只有它一个
                # 能服务这个模型，排掉就等于当场 503（用户实报「一会可以一会不行」）。
                logger.info("Loomy 上游 %s，原地重试（acc=%s，第 %d 次）",
                            getattr(exc, "status", 0), account.id, attempt_idx)
                time.sleep(UPSTREAM_RETRY_DELAY_S)
                continue
            # 402 先复核余额再决定是否判死（见本地 68e5932）：
            # 「当日额度用尽」时 currentBalance 仍是正的，把这种号写成 0
            # 会把它永久摘出候选，可选号越用越少，最后真的变成「全都没额度」。
            cool_seconds = _cool_seconds(exc.kind)
            if exc.kind == "auth":
                # 100002 可能是上游把临时风控伪装成「登录失效」：
                # 一次就 600 秒会把唯一能服务某模型的号直接锁死 10 分钟。
                cool_seconds = _auth_cool_seconds(account)
            zero_balance = exc.kind == "quota_exceeded"
            if exc.kind == "quota_exceeded":
                try:
                    probe = loomy_accounts.sync_quota(db, account, with_models=False)
                    available = int(((probe or {}).get("quota") or {}).get("available") or 0)
                    if available > 0:
                        zero_balance = False
                        # 402 且余额为正：多半是该号**没有请求的模型**（部分号只开了
                        # spark 系列，有余额也用不了）。按「额度耗尽」冷却 300s 会把号池
                        # 越用越少，最终真的变成「全都没额度」。本轮已由 exclude_identity
                        # 排掉，这里只做短冷却，直接换下一个号即可。
                        cool_seconds = QUOTA_POSITIVE_COOL_SECONDS
                        logger.info(
                            "Loomy 402 但余额仍为 %s（疑似无 %s 模型），"
                            "短冷却 %ss 换号（acc=%s）",
                            available, model, cool_seconds, account.id)
                except Exception:  # noqa: BLE001 - 复核失败按原逻辑保守处理
                    logger.debug("Loomy 402 余额复核失败 acc=%s", account.id,
                                 exc_info=True)
            shared.note_failure(
                db, account, kind=exc.kind, detail=exc.detail or exc.message,
                status=exc.status, model=model, public_platform=PUBLIC,
                cool_seconds=cool_seconds,
                zero_balance=zero_balance,
                code=str(exc.code or ""),
                # 平台侧堵塞（连接重置 / 读超时 / 空流）不是这个号的问题：
                # 计数会进 `err_count`，进而影响选号权重与熔断 —— 让堵塞期
                # 的一波失败把整池好号记成坏号，正是「越堵越排不上」的成因。
                count_error=exc.kind not in CONGESTION_KINDS)
            # 上游明确说「账号已被停用」（`100003`）：这不是冷却能好的事，
            # 直接落 disabled，别让每个新请求都去撞一次（2026-11-13 实测
            # 21 个 active 号里 13 个是这种状态）。
            _maybe_disable(db, account, exc)
            last_error = exc
            # **额度耗尽 / 登录失效必须换号，不能把客户端晾在错误上**：
            # 这两类错都是「号坏了」而不是「请求坏了」，换下一个号就能成。
            # 它们已在上面的 note_failure 里冷却（额度号余额归零），
            # 不会死循环 —— 真没号可用时下一轮 select_account 返回 None，
            # 走 _no_account_error 的分场景文案。
            if not exc.retryable() and exc.kind not in ("auth", "quota_exceeded"):
                break
            # **400「请重试」类错误不要立刻换号**：DashScope 的瞬时 400 与
            # 账号无关，换号也一样失败，反而把唯一可用账号排除掉。
            # 先短暂退避、同账号再试一次（上游通常几百毫秒就恢复）。
            if exc.status == 400 and exc.kind != "quota_exceeded":
                time.sleep(0.8)
                continue
            # **上游 5xx / 网络类：换下一个号之前先指数退避**。
            # 上游抖动期每个号都会失败，立刻连撞等于把重试预算在几百毫秒内
            # 打光，客户端只看到 503。退避按失败序号算，**按失败类型分两档**
            # （见 `_retry_backoff_seconds`）：
            #   · 边缘抖动 502/503/504：0.5 → 1.0 → 2.0（封顶 3s）；
            #   · 平台堵塞 network/bad_response：1.5 → 3.0 → 6.0（封顶 6s）。
            # auth / quota_exceeded 已在上面的 note_failure 里冷却，不在这里等。
            if exc.kind in BACKOFF_KINDS:
                fail_step += 1
                # 末次失败后循环即结束，此时退避是纯延迟（客户端白等到 503）。
                if attempt_idx < MAX_ATTEMPTS - 1:
                    time.sleep(_retry_backoff_seconds(fail_step, getattr(exc, "kind", "") or "network"))
            shared.exclude_identity(db, exclude, account)
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.exception("Loomy 调用失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            fail_step += 1
            # 末次失败后循环即结束，此时退避是纯延迟（客户端白等到 503）。
            if attempt_idx < MAX_ATTEMPTS - 1:
                time.sleep(_retry_backoff_seconds(fail_step, getattr(exc, "kind", "") or "network"))
            shared.exclude_identity(db, exclude, account)
            continue
    if substituted is not None:
        # 所有候选号都被静默替换：有回答总比报错强，返回最后一个替换结果
        # （回包 model 字段如实反映真正服务的模型）。账号租约未释放，
        # 由 `_forward` 的 `_settle` 统一收尾。
        return substituted
    if last_error is not None:
        # 网络 / 上游 5xx 耗尽：交给 `_exhausted_rejection` 转成
        # 503 + Retry-After（dispatch 的 `_RETRYABLE_STATUS` 仍能跨平台换路）。
        rejected = _exhausted_rejection(last_error)
        if rejected is not None:
            raise rejected
        # 其余（额度 / 登录失效）耗尽：说清「试过几个号」，别只丢上游原文。
        tried = len(exclude)
        if tried >= 2:
            raise shared.PlatformRejected(
                402 if last_error.kind == "quota_exceeded" else 502,
                "Loomy 已连续尝试 %d 个账号都失败（最后一个原因：%s）。"
                "已自动跳过这些号，其它账号会在 5 分钟内回到候选。"
                % (tried, last_error.message[:80]),
                kind=last_error.kind, code="attempts_exhausted",
                headers={"Retry-After": "5"})
        raise last_error
    raise _no_account_error(db, realm, model)


def _exhausted_rejection(exc: client.UpstreamError) -> shared.PlatformRejected | None:
    """换号循环耗尽后的对外错误（`None` = 不改造，按原样抛出）。

    ## 为什么耗尽要单列（2026-11-10 契约修复 ⑥）

    循环里每个号都撞了**同一类上游 / 网络故障**（`BACKOFF_KINDS`）才可能走到
    这里，说明问题不在某一个号，而在这个平台此刻不可用。把最后一个号的原始
    状态码（多半是 502 / 0）直接甩给客户端，既不告诉它「我们已经替你换了号」，
    也让面板继续看到一个孤立的 502。改成 **503 + `Retry-After: 3`**：
    语义是「本平台暂时不可用，请稍后重试」。

    `shared.PlatformRejected` 是本仓既有机制（`admin/platform/shared.py:44`），
    `dispatch()`（本文件末尾）已经统一把它转成 OpenAI / Anthropic 两种协议的
    错误体，并且**会带上 `headers`**（`PlatformRejected.openai / anthropic`
    都把它传给了 `JSONResponse(headers=...)`）。

    上游 / 网络**以外**的失败（400 校验错、401/403 鉴权、404、429…）返回
    `None`，调用方按原样抛出 —— 不能把「你的 Key 失效了」伪装成「平台不可用」。
    """
    if exc.kind not in BACKOFF_KINDS:
        return None
    detail = str(getattr(exc, "message", "") or "").strip()[:120]
    return shared.PlatformRejected(
        503,
        "Loomy 上游连续失败（%s%s），本轮换号重试已用尽，请稍后重试。"
        % (exc.kind, "：" + detail if detail else ""),
        kind="server_error", code="upstream_unavailable",
        headers={"Retry-After": SYNTHETIC_RETRY_AFTER})


def _model_capable_count(db, realm: str, model: str) -> tuple[int, int]:
    """(能服务该模型的号数, 目录未知的号数)。

    与 `_prefilter_by_model` 同口径（能力快照 + `canonical_key` 归一），
    只用来**把错误话术说准**：「11 个号可用但此刻排不上」在 10 个号根本不支持
    这个模型时是假话 —— 真实原因是「整池只有 1 个号能服务它」。
    """
    from admin.model_alias import canonical_key
    from admin.models import Account

    text = str(model or "").strip()
    if not text:
        return (0, 0)
    try:
        rows = (db.query(Account)
                .filter(Account.platform == loomy_accounts.PLATFORM,
                        Account.status == "active")
                .all())
    except Exception:  # noqa: BLE001 - 统计失败不影响主错误
        logger.debug("Loomy 能力统计失败", exc_info=True)
        return (0, 0)
    realm_cond = str(realm or "")
    if realm_cond:
        rows = [row for row in rows
                if not getattr(row, "domain", "") or row.domain == realm_cond]
    target = canonical_key(text)
    capable = unknown = 0
    for row in rows:
        ids = loomy_accounts.model_ids_of(row)
        if not ids:
            unknown += 1
            continue
        if any(canonical_key(name) == target for name in ids):
            capable += 1
    return (capable, unknown)


def _no_account_error(db, realm: str, model: str = ""):
    """「没有可用账号」要分清三种完全不同的原因。

    原来一律回 `503 请先导入并确认状态为启用` —— 号明明有 100 个、只是全都
    额度用尽时，这句话会把人往「去检查账号状态」的死路上带。

    ## 三种原因（2026-11-09 补第三种）

    1. **确实都没额度**：`balance_remain <= 0` 且上游从没发过配额；
    2. **都在冷却 / 在途**：号是好的，此刻排不上；
    3. **余额被误清零**：`balance_remain <= 0` 但 `balance_total > 0` ——
       这类号**其实有额度**，是被历史上的一次 402 写死的。
       必须先尝试自愈重同步，再把结果如实说出来，不能笼统回「都没额度了」。
    """
    try:
        from admin.models import Account

        query = db.query(Account.id, Account.balance_remain,
                         Account.balance_total).filter(
            Account.platform == loomy_accounts.PLATFORM,
            Account.status == "active")
        if realm:
            query = query.filter(Account.domain == realm)
        rows = query.all()
    except Exception:  # noqa: BLE001 - 统计不出来就退回通用文案
        rows = []
    total = len(rows)
    empty = [rid for rid, balance, _total
             in ((r[0], r[1], r[2]) for r in rows) if int(balance or 0) <= 0]
    stale = [rid for rid, balance, granted
             in ((r[0], r[1], r[2]) for r in rows)
             if int(balance or 0) <= 0 and int(granted or 0) > 0]

    # 有「被误清零」的号就先修一批，修好了立刻让调用方重试，
    # 而不是把错误话术甩给用户。
    if stale:
        try:
            healed = loomy_accounts.heal_stale_zero(db, realm)
        except Exception:  # noqa: BLE001 - 自愈失败不能盖住原始错误
            healed = {"healed": 0}
            logger.debug("Loomy 余额自愈失败", exc_info=True)
        if int(healed.get("healed") or 0) > 0:
            raise shared.PlatformRejected(
                503,
                "Loomy 号池刚恢复 %d 个「余额被误判为 0」的账号，请立即重试。"
                % int(healed.get("healed") or 0),
                kind="server_error", code="balances_healed",
                headers={"Retry-After": "1"})

    if total and len(empty) >= total:
        # 全是 0：再区分「上游确实没给配额」与「我们没同步过」。
        if stale:
            return shared.PlatformRejected(
                402,
                "Loomy 有 %d 个账号余额显示为 0，其中 %d 个上游其实发过配额，"
                "正在重新同步余额（约 1 分钟内生效）。若仍失败，"
                "请在「账号池」里对这些号点一次「同步余额」。"
                % (total, len(stale)),
                kind="quota_exceeded", code="all_quota_exceeded_stale")
        return shared.PlatformRejected(
            402, "所有 Loomy 账号的积分都已用尽。等下一次余额同步或每日签到"
                 "刷新到额度后会自动恢复，也可以现在去「账号池」给某个号充值/签到。",
            kind="quota_exceeded", code="all_quota_exceeded")
    if total:
        # 有余额但全在冷却 / 熔断 / 在途占满：这不是"没有号"，是"此刻都不可用"。
        #
        # **先把话说准**（2026-11-30）：池子里 11 个号只有 1 个能服务
        # `DeepSeek-V4.1-Flash` 时，原文案「11 个号可用但此刻排不上」会让人
        # 以为「等一会儿就好、号很多」，实际是「整池就 1 个号能服务这个模型」。
        capable, _unknown = _model_capable_count(db, realm, model)
        if model and capable and capable < total:
            return shared.PlatformRejected(
                503,
                "模型 %s 只有 %d 个账号能服务（池里共 %d 个可用账号），"
                "这些号此刻都在冷却或被占用。请稍后重试；需要稳定并发的话，"
                "请改用池子里更多号支持的模型（见 /v1/models 的可用清单）。"
                % (model, capable, total),
                kind="server_error", code="all_cooling",
                headers={"Retry-After": "10"})
        return shared.PlatformRejected(
            503, "Loomy 账号都在冷却或用满并发，请稍后重试（%d 个号可用但此刻排不上）"
                 % total,
            kind="server_error", code="all_cooling",
            headers={"Retry-After": "10"})
    return shared.PlatformRejected(
        503, "Loomy 没有可用账号（请先在控制台导入并确认状态为启用）",
        kind="server_error", code="no_available_account",
        headers={"Retry-After": "3"})


def _bill(key, account, model, result, *, request, started=None, error="",
          stats: dict | None = None):
    try:
        from admin.db import SessionLocal

        usage = (result or {}).get("usage") or {}
        elapsed = int((time.perf_counter() - started) * 1000) if started else None
        # **分段耗时**：`client._request` 在 `urlopen` 返回处记了首字节时间，
        # 那里才是真正「开始有响应」的时刻。之前把 ttfb 和 latency 都写成
        # 总耗时，`latency - ttfb = 0`，TPS 只能退回整段计算 —— 于是
        # 真实 214 tok/s 被算成 44 tok/s（差一个量级）。
        # **优先用调用方显式传入的 stats**：`_bill` 在流结束后的另一个
        # 协程里跑，contextvar 在这里读不到生成器里设的值（这正是之前
        # `ttfb == latency`、TPS 永远算不出来的原因）。
        ttfb = total = 0
        if isinstance(stats, dict):
            ttfb = int(stats.get("ttfb_ms") or 0)
            total = int(stats.get("total_ms") or 0)
        if not ttfb and not total:
            try:
                ttfb = int(client.LAST_TTFB_MS.get() or 0)
                total = int(client.LAST_TOTAL_MS.get() or 0)
            except Exception:  # noqa: BLE001
                ttfb = total = 0
        if not (0 < ttfb <= (total or elapsed or 0)):
            ttfb = 0
        latency = max(total, elapsed or 0) or None
        # 改成**真流式**后，`ttfb`（首帧到达）与 `latency`（最后一帧）
        # 天然有区分度，`latency - ttfb` 就是真实的纯解码耗时，
        # TPS 可以直接算。不再需要「只记 ttfb」那种回避做法。
        if not ttfb:
            ttfb = latency
        with SessionLocal() as db:
            shared.record_usage(
                db,
                key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(getattr(account, "id", 0) or 0),
                model=model or str((result or {}).get("model") or ""),
                usage=usage, public_platform=PUBLIC,
                storage=loomy_accounts.PLATFORM,
                error_kind=error, client_ip=_client_ip(request),
                use_case="loomy-chat", seq=1,
                ttfb_ms=ttfb, latency_ms=latency,
                reasoning_effort=shared.reasoning_effort_of_request(request))
    except Exception:  # noqa: BLE001
        logger.exception("Loomy 记账失败")


def _settle(db, account) -> None:
    """释放租约 + 记成功 + 提交（同步 DB，跟着工作线程一起跑）。"""
    shared.release(account)
    shared.note_success(account)
    # 成功一次就往「撤销限流退让」走一步（惩罚窗口内不加，见 services/throttle）。
    throttle.on_success(account, base=_pool_base_limit())
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()


async def _forward(body: dict, request, *, usage=None) -> JSONResponse:
    """鉴权 -> 选号 -> 上游 -> 记账。

    ## 为什么每一步都要 `to_thread`

    `admin.server` 是**单进程单 worker** 的 uvicorn。`shared.authenticate`
    与 `_attempt` 都是纯同步实现（SQLAlchemy 同步会话 + `urlopen`），
    直接 `await` 之外的地方调用就等于把事件循环钉死：一次上游卡顿会让
    控制台、导入账号、同步接口全部失去响应，且 `DEFAULT_TIMEOUT=600`
    意味着最坏要等 10 分钟。2026-11-05 线上事故即此。

    放进工作线程后，阻塞只占一个线程，事件循环照常服务其它请求。
    """
    from admin.db import SessionLocal

    realm = _realm(request)
    db = SessionLocal()
    try:
        key = await asyncio.to_thread(
            shared.authenticate, db, request, platform=_public(request))
        try:
            result, account, started, stats = await asyncio.to_thread(
                _attempt, db, request, key, body, realm)
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            return _fail(exc)
        await asyncio.to_thread(_settle, db, account)
        await asyncio.to_thread(
            _bill, key, account, str(body.get("model") or ""), result,
            request=request, started=started, stats=stats)
        return JSONResponse(result)
    finally:
        db.close()


def _public(request) -> str:
    return shared.public_platform_of(request, PUBLIC)


async def chat_completions(request):
    """对话入口：**流式请求走真流式转发**。

    ## 历史坑（已修）

    这里原来是「伪流式」：先发非流式请求拿到**完整结果**，再切块合成 SSE。
    注释写的理由是「上游只有非流式」，但那是错的 —— 实测上游 `stream: true`
    返回 `text/event-stream`，首帧 1.6 秒就到。

    伪流式的代价：
      · 客户端先干等几十秒（等于把 TTFT 变成整个生成时间），
        再一瞬间收完整篇 —— 完全不像是流式，长任务还会撞网关总时限；
      · `ttfb` 与 `latency` 天然相等，TPS 算不出来（只能记「—」）；
      · 观感是「卡住了」，实际是上游早就开始吐字了。

    现在：`client.chat_stream` 逐帧读上游、`_sse_from_chunks` 逐帧转协议、
    `StreamingResponse` 逐帧下发 —— 与直连上游的时序基本一致。
    """
    body = await _body_of(request)
    if not body.get("stream"):
        return await _forward(body, request)
    return await _forward_stream(body, request)


class _PeekedStream:
    """Replay peeked chunks while retaining explicit ownership of the source."""
    def __init__(self, prefix, source):
        self.iterator = itertools.chain(prefix, source)
        self.source = source
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self):
        if self.closed:
            raise StopIteration
        return next(self.iterator)

    def close(self):
        if not self.closed:
            self.closed = True
            close = getattr(self.source, "close", None)
            if close is not None:
                close()


def _close_chunks(chunks):
    try:
        close = getattr(chunks, "close", None)
        if close is not None:
            close()
    except Exception:  # Cleanup must not hide the original upstream failure.
        logger.warning("Loomy 流关闭失败", exc_info=True)


def _open_stream(db, request, key, body: dict, realm: str, stats: dict,
                 model: str):
    """选号 + 租约 + 上游建连（**同步阻塞，必须跑在工作线程里**）。

    `client.chat_stream` 里那句 `opener.open(...)` 会一直阻塞到**响应头**
    到达才返回，因此这一步和 `_attempt` 一样不能待在事件循环上。

    返回 `(chunks, account, last_error, started)`：`chunks` 为 None 表示
    没拿到可用账号，调用方据此返回上游错误或 503。
    """
    exclude: set[int] = set()
    # **建连之前**按能力快照排号：错号连上去也只会被上游静默换成默认模型，
    # 而每个错号要先等一次首包（实测 3~25 秒）。
    _prefilter_by_model(db, realm, model, exclude)
    account = None
    chunks = None
    last_error = None
    #: 上游真正服务的模型（首帧回包里的 model 字段；「」= 未能判定）。
    served_model = ""
    started = time.perf_counter()
    #: 同 _attempt：触发退避的上游失败次数（按序号算退避，不累加）。
    fail_step = 0
    attempt_idx = 0
    lease_deadline = time.monotonic() + LEASE_WAIT_SECONDS
    #: 收到上游 400 后置 True：下一次尝试只发标准字段（见 `_apply_no_think`）。
    strip_vendor = False
    while attempt_idx < MAX_ATTEMPTS:
        account = _select_for_model(db, key, realm, model, exclude)
        if account is None and _wait_for_cooling(db, realm, model, exclude):
            account = _select_for_model(db, key, realm, model, exclude)
        if account is None:
            break
        if not _lease(account):
            # 同 _attempt：租约满 ≠ 坏号，逐字对齐 qoder/gateway.py:192-198。
            exclude.discard(account.id)
            if time.monotonic() >= lease_deadline:
                raise shared.PlatformRejected(
                    429, "Loomy 账号当前都在使用中，请稍后重试。",
                    kind="server_error", code="account_capacity_full",
                    headers={"Retry-After": "3"})
            time.sleep(0.15)
            continue
        attempt_idx += 1
        try:
            data = loomy_accounts.ensure_token(db, account)
            chunks = client.chat_stream(
                loomy_accounts.token_of(data), realm,
                _apply_no_think(body, strip_vendor=strip_vendor),
                account_id=int(account.id or 0), stats=stats)
            # **静默替换检测（流式）**：必须在响应开始前判定 —— 一旦开始
            # yield 就没法换号了。上游 chunk 首帧就带 `model` 字段，窥视
            # 最多 5 帧（有的上游先发空帧）；判定不了就按原样放行。
            # `next()` 抛的 UpstreamError 交给下面的既有换号分支处理。
            peeked: list = []
            served = ""
            try:
                for _ in range(5):
                    chunk = next(chunks)
                    peeked.append(chunk)
                    if isinstance(chunk, dict) and chunk.get("model"):
                        served = str(chunk["model"])
                        break
            except StopIteration:
                pass  # 流在窥视窗口内就结束：按原样放行（帧照常回放）
            if _model_mismatch(model, served):
                logger.info(
                    "Loomy 上游静默替换模型（流式）acc=%s %r -> %r，换号重试",
                    account.id, model, served)
                chunks.close()
                _note_model_not_served(db, account, model, served)
                shared.release(account)
                shared.exclude_identity(db, exclude, account)
                chunks = None
                continue
            if peeked:
                chunks = _PeekedStream(peeked, chunks)
            served_model = served
            break
        except client.UpstreamError as exc:
            _close_chunks(chunks)
            chunks = None
            shared.release(account)
            if exc.kind == "rate_limit":
                # 同 `_attempt`：上游限并发先按号退让。
                _note_rate_limited(account, exc)
            if (_is_vendor_param_rejection(exc) and not strip_vendor):
                # 同 `_attempt`：400 参数不认 -> 摘掉私有字段重试。
                strip_vendor = True
                logger.warning("Loomy 上游 400（流式，%s），剥离私有参数重试",
                               str(getattr(exc, "code", "") or "400"))
                continue
            if _should_retry_in_place(exc, attempt_idx):
                time.sleep(UPSTREAM_RETRY_DELAY_S)
                continue
            # 与 `_attempt` 同口径：402 先复核余额，别把「当日额度用尽」判死。
            zero_balance = exc.kind == "quota_exceeded"
            cool_seconds = _cool_seconds(exc.kind)
            if exc.kind == "auth":
                # 100002 可能是上游把临时风控伪装成「登录失效」：
                # 一次就 600 秒会把唯一能服务某模型的号直接锁死 10 分钟。
                cool_seconds = _auth_cool_seconds(account)
            if exc.kind == "quota_exceeded":
                try:
                    probe = loomy_accounts.sync_quota(db, account, with_models=False)
                    available = int(((probe or {}).get("quota") or {}).get("available") or 0)
                    if available > 0:
                        zero_balance = False
                        # 402 且余额为正：多半是该号**没有请求的模型**（部分号只开了
                        # spark 系列，有余额也用不了）。按「额度耗尽」冷却 300s 会把号池
                        # 越用越少，最终真的变成「全都没额度」。本轮已由 exclude_identity
                        # 排掉，这里只做短冷却，直接换下一个号即可。
                        cool_seconds = QUOTA_POSITIVE_COOL_SECONDS
                        logger.info(
                            "Loomy 流式 402 但余额仍为 %s（疑似无 %s 模型），"
                            "短冷却 %ss 换号（acc=%s）",
                            available, model, cool_seconds, account.id)
                except Exception:  # noqa: BLE001
                    logger.debug("流式 402 余额复核失败 acc=%s", account.id,
                                 exc_info=True)
            shared.note_failure(
                db, account, kind=exc.kind, detail=exc.detail or exc.message,
                status=exc.status, model=model, public_platform=PUBLIC,
                cool_seconds=cool_seconds,
                zero_balance=zero_balance,
                code=str(exc.code or ""),
                # 同 `_attempt`：堵塞类失败不记在该账号头上。
                count_error=exc.kind not in CONGESTION_KINDS)
            _maybe_disable(db, account, exc)
            last_error = exc
            shared.exclude_identity(db, exclude, account)
            # 额度耗尽 / 登录失效：号坏了不是请求坏了，换下一个号
            # （与非流式 `_attempt` 同口径，见那里的注释）。
            if (not exc.retryable()
                    and exc.kind not in ("auth", "quota_exceeded")):
                break
            # **上游 5xx / 网络类：换下一个号之前先指数退避**（与非流式
            # `_attempt` 同口径）。这里原来任何错误都直接换号、零等待。
            if exc.kind in BACKOFF_KINDS:
                fail_step += 1
                # 末次失败后循环即结束，此时退避是纯延迟（客户端白等到 503）。
                if attempt_idx < MAX_ATTEMPTS - 1:
                    time.sleep(_retry_backoff_seconds(fail_step, getattr(exc, "kind", "") or "network"))
        except Exception as exc:  # noqa: BLE001
            _close_chunks(chunks)
            chunks = None
            shared.release(account)
            logger.exception("Loomy 流式调用失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            fail_step += 1
            # 末次失败后循环即结束，此时退避是纯延迟（客户端白等到 503）。
            if attempt_idx < MAX_ATTEMPTS - 1:
                time.sleep(_retry_backoff_seconds(fail_step, getattr(exc, "kind", "") or "network"))
            shared.exclude_identity(db, exclude, account)
    return chunks, account, last_error, started, served_model


def _terminal_frames(model: str, *, message: str = "", kind: str = "",
                     usage: dict | None = None) -> bytes:
    """合成一段**合法收尾**：可选 error 帧 + `finish_reason=stop` + usage + `[DONE]`。

    ## 为什么必须有它（2026-12-19：Loomy 平台堵塞）

    严格解析的客户端（DSH / Codex / Claude Code / Cherry Studio）判定「本轮
    正常结束」的唯一依据是**非空的 `finish_reason`**。流因为上游堵塞、连接
    重置、读超时而中断时，响应头已经发出去了 —— 既改不了状态码，也换不了号，
    唯一还能做的就是**把流收干净**。

    只发 `[DONE]` 是不够的：不少客户端把它当成「服务器提前中止」，照样报
    `Stream ended without finish_reason` 并自动重试。所以这里三样一起补齐：

      * error 帧（带真实原因，客户端能显示「上游流中断」而不是莫名结束）；
      * `finish_reason=stop` 的空 delta 帧；
      * usage 帧（`choices: []`，与官方末尾 usage 帧同形）与 `[DONE]`。
    """
    out: list[bytes] = []
    if message or kind:
        out.append(("data: %s\n\n" % json.dumps(
            {"error": {"message": message or kind,
                       "type": kind or "upstream_error"}},
            ensure_ascii=False)).encode())
    out.append(("data: %s\n\n" % json.dumps(
        {"id": "chatcmpl-loomy", "object": "chat.completion.chunk",
         "created": int(time.time()), "model": model or "",
         "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ensure_ascii=False)).encode())
    if usage:
        out.append(("data: %s\n\n" % json.dumps(
            {"id": "chatcmpl-loomy", "object": "chat.completion.chunk",
             "created": int(time.time()), "model": model or "",
             "choices": [], "usage": usage},
            ensure_ascii=False)).encode())
    out.append(b"data: [DONE]\n\n")
    return b"".join(out)


class _StreamLease:
    """One worker owns the session, synchronous reads, and final cleanup.

    A running urllib read cannot be cancelled by cancelling an asyncio task.
    Cleanup is queued behind that read, so it never closes a generator or DB
    while the worker is still using it. The upstream read timeout still bounds
    a blocked read; heartbeats wait on the same future without reading ahead.
    """
    def __init__(self, body, request):
        self.body, self.request = body, request
        self.model = str(body.get("model") or "")
        self.realm = _realm(request)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loomy-stream")
        self.db = self.key = self.account = self.chunks = self.frames = None
        self.started = None
        self.served_model = ""
        self.stats, self.holder = {}, {}
        self.finished = False
        #: 已经发过终止帧：后续 read() 直接返回 end，不再碰已死亡的生成器。
        self.terminated = False
        self.closing = False
        self.close_future = None
        self.end = object()

    def submit(self, function):
        context = contextvars.copy_context()
        pending = asyncio.get_running_loop().run_in_executor(self.executor, context.run, function)
        # Cancelling a shielded consumer can leave a late open/read failure
        # unclaimed. Observe it without changing what an awaiting caller gets.
        pending.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return pending

    def open(self):
        from admin.db import SessionLocal

        self.db = SessionLocal()
        self.key = shared.authenticate(self.db, self.request, platform=_public(self.request))
        (self.chunks, account, last_error, self.started,
         self.served_model) = _open_stream(
            self.db, self.request, self.key, self.body, self.realm, self.stats, self.model)
        if self.chunks is None:
            if last_error is None:
                raise _no_account_error(self.db, self.realm, self.model)
            rejected = _exhausted_rejection(last_error)
            if rejected is not None:
                raise rejected
            return _fail(last_error)
        self.account = account
        self.frames = _sse_from_chunks(self.chunks, self.served_model or self.model, self.holder)
        return None

    def read(self):
        if self.closing or self.terminated:
            return self.end
        try:
            piece = next(self.frames, self.end)
        except client.UpstreamError as exc:
            self.holder["error"] = exc.kind or "upstream_error"
            self.terminated = True
            self.finished = True
            return _terminal_frames(self.model, message=exc.message,
                                    kind=exc.kind, usage=self.holder.get("usage"))
        except Exception as exc:  # noqa: BLE001 - 只兜普通异常，取消/退出照常上抛
            # 兜底网：`_sse_from_chunks` 已经会自己收尾（见那里的说明），
            # 走到这里说明异常出在更外层（DB、计费、工具调用合并…）。
            # 同样不能让它穿到 ASGI 层 —— 那正是「Stream ended without
            # finish_reason」的另一条来路。
            self.holder["error"] = "stream_interrupted"
            self.terminated = True
            self.finished = True
            logger.warning("Loomy 流式生成器异常 model=%s %s: %s",
                           self.model, type(exc).__name__, exc)
            return _terminal_frames(self.model, message="上游流中断",
                                    kind="stream_interrupted",
                                    usage=self.holder.get("usage"))
        except BaseException:
            self.holder["error"] = "stream_interrupted"
            raise
        if piece is self.end:
            self.finished = True
        return piece

    async def stream(self):
        while not self.closing:
            pending = self.submit(self.read)
            while True:
                done, _ = await asyncio.wait({pending}, timeout=max(0.05, bridge.PING_INTERVAL_S))
                if done:
                    break
                yield bridge.CHAT_PING
            piece = pending.result()
            if piece is self.end or self.closing:
                return
            yield piece

    def finish(self):
        try:
            _close_chunks(self.frames)
            _close_chunks(self.chunks)
            if self.account is not None:
                error = str(self.holder.get("error") or ("" if self.finished else "client_disconnected"))
                try:
                    shared.release(self.account)
                    if not error:
                        shared.note_success(self.account)
                        # 与非流式 `_settle` 同口径：成功一次撤销一档限流退让。
                        throttle.on_success(self.account, base=_pool_base_limit())
                    self.db.commit()
                except Exception:
                    try:
                        self.db.rollback()
                    except Exception:
                        pass
                _bill(self.key, self.account, self.model,
                      {"usage": self.holder.get("usage") or {}},
                      request=self.request, started=self.started, stats=self.stats, error=error)
        finally:
            try:
                if self.db is not None:
                    self.db.close()
            finally:
                self.executor.shutdown(wait=False)

    async def aclose(self):
        if self.close_future is None:
            self.closing = True
            self.close_future = self.submit(self.finish)
        await asyncio.shield(self.close_future)


async def _forward_stream(body: dict, request):
    """Forward SSE with explicit ownership before its first byte is consumed.

    ## 建连窗口也必须吐字节（2026-11-25 实测）

    原实现 `await owner.submit(owner.open)` 要等**上游响应头**到达才返回，
    这之前一个字节都发不出去。实测 `spark-x2.6-low`：

        响应头到达 52.91s → 首个字节 52.92s → 客户端 53 秒零字节

    `_StreamLease.stream()` 里的心跳（`with_pings` / `PING_INTERVAL_S`）
    是**读帧阶段**的心跳，`owner.open()` 没返回它根本没机会跑。于是
    「上游慢」直接退化成「客户端超时」。

    修法：给 `open()` 加一个 `EARLY_OPEN_WAIT_S` 窗口。

      · 窗口内建连完成 → 与原来完全一致（错误还能用真实 HTTP 状态码表达）；
      · 超窗口 → 先把响应头 + 一帧心跳发出去，再边心跳边等 —— 客户端从
        第一秒起就能收到字节，idle 计时器不会把它掐掉。
    """

    # **强制要 usage 尾帧**：客户端没带 `stream_options.include_usage` 时
    # 上游不发 usage —— `_bill` 记到 0 token，客户端的「消耗积分」
    # 也永远是空。这是「积分不显示」的直接根因之一。
    if body.get("stream") and not isinstance(
            (body.get("stream_options") or {}).get("include_usage"), bool):
        body = {**body, "stream_options": {"include_usage": True}}

    owner = _StreamLease(body, request)
    resp_headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    try:
        pending = owner.submit(owner.open)
        done, _ = await asyncio.wait({pending}, timeout=EARLY_OPEN_WAIT_S)
        if done:
            failure = pending.result()
            if failure is not None:
                await owner.aclose()
                return failure
            if owner.served_model and _model_mismatch(owner.model, owner.served_model):
                # 替换幸存（所有号都不提供该模型）：响应头明示真正服务的模型。
                resp_headers["x-upstream-substituted-model"] = owner.served_model
            return bridge.owned_stream_response(
                owner.stream(), owner, headers=resp_headers)

        # ---- 慢路径：立刻回字节，边心跳边等上游 ----
        #
        # `owner.stream()` 第一步就是 `self.submit(self.read)`，而 `read()`
        # 依赖 `open()` 填好的 `self.frames`。所以这里不能直接用它 —— 先发
        # 心跳，等 `pending` 落地后再把 owner.stream() 接进来。
        #
        # 注意 `bridge.with_pings` 是**同步**生成器（服务同步迭代器），
        # 这里流是异步的，心跳得自己写：与 `_StreamLease.stream()`
        # 同一个节拍（`bridge.PING_INTERVAL_S`），行为保持一致。
        async def heartbeat_then_stream():
            beats = 0
            while True:
                try:
                    done, _ = await asyncio.wait(
                        {pending}, timeout=max(0.05, bridge.PING_INTERVAL_S))
                except asyncio.CancelledError:
                    raise
                if done:
                    break
                beats += 1
                yield bridge.CHAT_PING
            if beats:
                logger.info("Loomy 慢路径建连完成（建连期发了 %d 帧心跳）", beats)
            failure = pending.result()
            if failure is not None:
                # 响应头已经发出去了，只能表达成流内错误帧 —— 而且必须
                # **带 finish_reason**：只发 error + [DONE] 的时候，客户端
                # 照样报 `Stream ended without finish_reason` 并自动重试。
                yield _terminal_frames(owner.model or "",
                                       message="上游建连失败",
                                       kind="upstream_error")
                await owner.aclose()
                return
            if owner.served_model and _model_mismatch(owner.model, owner.served_model):
                logger.info("Loomy 慢路径替换模型 acc=%s %r -> %r",
                            owner.account.id if owner.account else "?",
                            owner.model, owner.served_model)
            async for piece in owner.stream():
                yield piece

        # 第一帧**立刻**发（不能等一个心跳周期）：客户端的第一秒就要有字节。
        return StreamingResponse(
            _prepend_ping(heartbeat_then_stream()),
            media_type="text/event-stream",
            headers=resp_headers)
    except BaseException as original:
        try:
            await owner.aclose()
        except BaseException as cleanup:
            raise original from cleanup
        raise


async def _prepend_ping(source):
    """先吐一帧心跳，再接上 `source`。

    慢路径下响应头刚刚定下来，客户端还没收到任何字节；先给一帧是让它
    立刻知道「链路活着」，而不是等满一个 `PING_INTERVAL_S` 周期。
    """
    yield bridge.CHAT_PING
    async for piece in source:
        yield piece


def _sse_from_chunks(chunks, model: str, holder: dict):
    """把上游 chunk 逐帧转成 OpenAI SSE 并产出**字节**。

    `holder['usage']` 收集最后一帧的 usage（含积分），供收尾记账与
    「客户端显示消耗积分」共用。
    """
    chunk_id = "chatcmpl-loomy"
    created = int(time.time())
    saw_reasoning = False

    def frame(delta: dict, finish=None, usage: dict | None = None) -> bytes:
        payload = {
            "id": chunk_id, "object": "chat.completion.chunk",
            "created": created, "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        if usage is not None:
            payload["usage"] = usage
            payload["choices"] = []
        return ("data: %s\n\n" % json.dumps(payload, ensure_ascii=False)).encode()

    usage_acc: dict = {}
    # **工具调用的协议完整性**（客户端跑任务时中断就出在这里）：
    #   1. `tool_calls[].index` 必须存在且连续 —— 上游偶尔省略 index，
    #      客户端按 index 拼 arguments 会错位，拼出来的 JSON 是坏的；
    #   2. `finish_reason` 必须与**最后一个 tool_calls 分片同一帧**发出。
    #      原来先发一个空 delta 帧、再单独发 finish_reason，严格解析的客户端
    #      （DSH / Codex / VS Code 系）会认为工具调用不完整 → 直接中断任务；
    #   3. `arguments` 必须是能 json.loads 的完整串。上游截断时给半截
    #      `{"path": "/tm`，客户端一解析就抛错 —— 这里补成 `{}` 并记日志，
    #      让流程能继续（宁可少一个参数，也不要整个任务崩掉）。
    #
    # 合并所有 tool_calls 分片，等流结束再一次性发出：工具调用本来就不是
    # 增量消费的，客户端要的是「完整调用 + finish_reason」，不是逐字流。
    pending_calls: dict[int, dict] = {}
    saw_tool_call = False
    finish_out = None

    interrupted: BaseException | None = None

    def _guarded_source():
        """把「读上游 chunk 时的任何异常」收成 `interrupted`，不再向外抛。

        ## 为什么（2026-12-19 线上：Loomy 平台堵塞）

        堵塞期上游会在流中间直接断掉（连接重置 / 读超时 / 空流）。原来这里
        让异常直接穿出生成器，一路抛到 ASGI 层：响应体迭代器中断，响应头早已
        发出、收不回来，客户端只看到 `Stream ended without finish_reason`，
        然后自己按退避重试 —— 又撞上同一波堵塞，看起来就是「一直重试」。

        流式一旦开始就无法换号重试，这里唯一正确的处置是**把流合法收尾**：
        错误帧（客户端能显示原因）+ `finish_reason=stop` + usage + `[DONE]`。
        """
        nonlocal interrupted
        try:
            for chunk in chunks:
                yield chunk
        except Exception as exc:  # noqa: BLE001 - 传输层什么都可能抛
            interrupted = exc

    for chunk in _guarded_source():
        if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
            usage_acc.update(chunk["usage"])
            holder["usage"] = dict(usage_acc)
        # **流内错误帧**（2026-11-13）：上游会把审核 / 风控 / 停用这类错误
        # 塞进 HTTP 200 的 SSE 里，形如
        #   data: {"error":{"message":"内容可能包含敏感信息，无法处理",
        #                   "type":"data_inspection_failed","code":403}}
        # 这一帧没有 `choices`，以前被完全忽略 → 上层照常发 usage + [DONE]，
        # 客户端只看到「流结束了但没有 finish_reason」。这里明确转成一帧
        # `error` 事件并把 finish_reason 补成 `stop`，让客户端能显示原因。
        error = chunk.get("error") if isinstance(chunk.get("error"), dict) else None
        if error is None and isinstance(chunk.get("code"), str) \
                and str(chunk.get("code")) not in ("", "0", "200", "000000"):
            error = {"message": str(chunk.get("desc") or chunk.get("message")
                                    or "上游业务错误"),
                     "type": str(chunk.get("code"))}
        if error is not None:
            message = str(error.get("message") or "上游拒绝处理本次请求")
            holder["error"] = message
            yield ("data: %s\n\n" % json.dumps(
                {"error": {"message": message,
                           "type": str(error.get("type") or "upstream_error"),
                           "code": error.get("code")}},
                ensure_ascii=False)).encode()
            holder["usage"] = _usage_with_credit(usage_acc, model)
            # ⚠️ `frame(..., usage=...)` 会把 `choices` 置空（那样客户端拿不到
            # finish_reason），所以先发 finish 帧，再单独发 usage 帧。
            yield frame({}, "stop")
            yield frame({}, None, usage=holder["usage"])
            yield b"data: [DONE]\n\n"
            return
        for choice in (chunk.get("choices") or []):
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            out: dict = {}
            if delta.get("reasoning_content"):
                out["reasoning_content"] = delta["reasoning_content"]
                saw_reasoning = True
            if delta.get("content"):
                out["content"] = delta["content"]
            for tc in (delta.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                saw_tool_call = True
                idx = tc.get("index")
                if not isinstance(idx, int):
                    idx = len(pending_calls)
                slot = pending_calls.setdefault(
                    idx, {"id": None, "name": None, "arguments": ""})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                if fn.get("name"):
                    slot["name"] = (slot["name"] or "") + str(fn["name"])
                if fn.get("arguments"):
                    slot["arguments"] += str(fn["arguments"])
            if choice.get("finish_reason"):
                finish_out = str(choice["finish_reason"])
            # 有正文/思考就逐帧发；工具调用留到最后合并发（见上）
            if out:
                yield frame(out)

    if interrupted is not None:
        kind = str(getattr(interrupted, "kind", "") or "stream_interrupted")
        message = str(getattr(interrupted, "message", "") or interrupted)
        holder["error"] = kind
        holder["error_message"] = message
        if not isinstance(interrupted, client.UpstreamError):
            logger.warning("Loomy 流式读中断 model=%s %s: %s",
                           model, type(interrupted).__name__, interrupted)
        yield ("data: %s\n\n" % json.dumps(
            {"error": {"message": message, "type": kind}},
            ensure_ascii=False)).encode()
        # 此时 tool_calls 可能只收到半截参数：宁可发 `stop` 让客户端收尾，
        # 也不要让它去执行一个不完整的调用。
        yield frame({}, "stop")
    elif saw_tool_call:
        # index 归一成 0..n-1，保证连续（客户端按它顺序建数组）
        merged = []
        for new_idx, idx in enumerate(sorted(pending_calls)):
            slot = pending_calls[idx]
            args = slot["arguments"] or "{}"
            try:
                json.loads(args)
            except Exception:  # noqa: BLE001 - 上游截断/拼错，兜成空对象
                import logging
                logging.getLogger("loomy").warning(
                    "tool_call arguments 不是合法 JSON，已兜底: %r", args[:200])
                args = "{}"
            merged.append({
                "index": new_idx,
                "id": slot["id"] or ("call_%d_%s" % (new_idx, int(time.time() * 1000))),
                "type": "function",
                "function": {"name": slot["name"] or "unknown", "arguments": args},
            })
        # **finish_reason 与 tool_calls 同一帧**（关键修复）
        yield frame({"tool_calls": merged}, "tool_calls")
        finish_out = "tool_calls"
    elif finish_out:
        yield frame({}, finish_out)
    else:
        # **上游没给 finish_reason 也必须补一帧**（2026-11-13）。
        # 严格解析的客户端（DSH / Codex / Claude Code）把「流结束但没
        # finish_reason」当成传输中断：报 `Stream ended without finish_reason`
        # 并自动重试，重试再撞同一个敏感内容审核就形成死循环。
        # 这里补 `stop`，让本轮正常落定（错误帧分支已单独 return）。
        yield frame({}, "stop")

    # 收尾：带上整合好的 usage + 积分（客户端底部显示消耗要用）
    final_usage = _usage_with_credit(usage_acc, model)
    holder["usage"] = final_usage
    yield frame({}, None, usage=final_usage)
    yield b"data: [DONE]\n\n"


def _usage_with_credit(usage: dict, model: str) -> dict:
    """usage 里补齐 `credit` / `credits` / `cost` 三个同义键。

    ⚠️ **必须以原始 usage 为底**，不能只挑 prompt/completion/total 重造：
    那样 `cached_tokens` / `prompt_tokens_details` / `cache_read_input_tokens`
    会被整段丢掉，客户端与面板的「缓存命中」恒为 0（这就是 Loomy 命中率为 0
    的真正原因，与有没有账号无关）。
    """
    src = usage if isinstance(usage, dict) else {}
    out = dict(src)                      # 原样保留所有字段（含缓存）
    out["prompt_tokens"] = int(src.get("prompt_tokens") or 0)
    out["completion_tokens"] = int(src.get("completion_tokens") or 0)
    out["total_tokens"] = int(src.get("total_tokens") or 0)
    # 缓存命中补齐成各家客户端认的写法（幂等；源里没有就一个都不加）
    try:
        from upstream_compat import normalize_usage_cache

        normalize_usage_cache(out)
    except Exception:  # noqa: BLE001 - 补齐失败不影响主流程
        pass
    credit = 0.0
    try:
        # 优先用**上游真实计费**：Loomy 的 usage 里带 `points_consumed`
        # （官方客户端就从 `usage.points_consumed` 读每轮消耗）。
        # 之前只认 `credit` 键 —— 上游明明报了真实消耗，我们却忽略它，
        # 转头按倍率估算，客户端显示的「消耗积分」和流水全对不上。
        for key in ("credit", "credits", "cost", "points_consumed", "points"):
            raw = (usage or {}).get(key)
            if isinstance(raw, (int, float)) and float(raw) > 0:
                credit = float(raw)
                break
    except (TypeError, ValueError):
        credit = 0.0
    if credit <= 0:
        try:
            from admin.db import SessionLocal as _SL
            from admin.platform.shared import credits_for as _cf

            toks = out["total_tokens"] or out["completion_tokens"]
            with _SL() as _db:
                credit = _cf(_db, loomy_accounts.PLATFORM, model, toks)
        except Exception:  # noqa: BLE001
            credit = 0.0
    if credit:
        out.update({"credit": credit, "credits": credit, "cost": credit})
    return out


def _sse_from_chat(result: dict):
    chunk_id = str(result.get("id") or "chatcmpl-loomy")
    model = str(result.get("model") or "")
    created = int(result.get("created") or time.time())
    choice = (result.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    text = str(message.get("content") or "")
    reasoning = str(message.get("reasoning_content") or "")

    # 终点帧要带 usage：客户端底部显示「消耗 N 积分」读的就是它，
    # 不带的话 Loomy 的对话永远显示不出消耗。
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    credit = 0.0
    try:
        credit = float(usage.get("credit") or usage.get("credits") or 0)
    except (TypeError, ValueError):
        credit = 0.0
    if credit <= 0:
        # 上游没算积分时按倍率补一个（`_bill` 里已算过同样的值）
        try:
            from admin.db import SessionLocal
            from admin.platform.shared import credits_for

            toks = (usage.get("total_tokens")
                    or usage.get("completion_tokens") or 0)
            with SessionLocal() as _db:
                credit = credits_for(_db, loomy_accounts.PLATFORM, model, toks)
        except Exception:  # noqa: BLE001
            credit = 0.0

    def frame(delta: dict, finish=None, with_usage: bool = False):
        payload = {
            "id": chunk_id, "object": "chat.completion.chunk",
            "created": created, "model": model,
            "choices": [{"index": 0, "delta": delta,
                         "finish_reason": finish}]}
        if with_usage:
            # 同样保留上游原始字段（缓存命中在这条路径上也不能丢）
            _u = dict(usage) if isinstance(usage, dict) else {}
            _u["prompt_tokens"] = int(_u.get("prompt_tokens") or 0)
            _u["completion_tokens"] = int(_u.get("completion_tokens") or 0)
            _u["total_tokens"] = int(_u.get("total_tokens") or 0)
            _u["credit"] = _u["credits"] = _u["cost"] = credit
            try:
                from upstream_compat import normalize_usage_cache

                normalize_usage_cache(_u)
            except Exception:  # noqa: BLE001
                pass
            payload["usage"] = _u
        return ("data: %s\n\n" % json.dumps(payload, ensure_ascii=False)).encode()

    yield frame({"role": "assistant"})
    if reasoning:
        yield frame({"reasoning_content": reasoning})

    # **tool_calls 必须转发且协议完整**：harness 客户端靠它决定下一步做什么。
    #
    # 这条是 Loomy 的**真实路径**（上游只有非流式，网关自己合成 SSE），
    # 所以这里的坑最要命。原来有三个问题：
    #   1. `tool_calls` 与 `finish_reason` **分成两帧**发 —— 严格客户端
    #      （DSH / Codex / VS Code 系）要求两者同帧，否则判定调用不完整，
    #      直接中断任务（这正是「跑任务经常报错中断」的主因）；
    #   2. 原样透传上游的 `tool_calls`，**补 `index`** 缺失时客户端按 index
    #      拼参数会错位，拼出来的 JSON 是坏的；
    #   3. 不校验 `arguments` 是否合法 JSON —— 上游给半截串就直接抛错。
    #
    # 现在：归一 index、校验参数（坏则兜成 {}）、与 finish_reason 同帧。
    raw_calls = message.get("tool_calls")
    merged_calls = []
    if isinstance(raw_calls, list):
        for i, tc in enumerate(raw_calls):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            args = fn.get("arguments")
            if isinstance(args, dict):
                args = json.dumps(args, ensure_ascii=False)
            if not isinstance(args, str) or not args.strip():
                args = "{}"
            try:
                json.loads(args)
            except Exception:  # noqa: BLE001 - 上游截断/拼错
                import logging
                logging.getLogger("loomy").warning(
                    "upstream tool_call arguments 非法，已兜底: %r", args[:200])
                args = "{}"
            merged_calls.append({
                "index": i,
                "id": tc.get("id") or ("call_%d_%s" % (i, int(time.time() * 1000))),
                "type": "function",
                "function": {"name": (fn.get("name") or "unknown"), "arguments": args},
            })

    if text:
        yield frame({"content": text})
    if merged_calls:
        # **finish_reason 与 tool_calls 同一帧**
        yield frame({"tool_calls": merged_calls}, "tool_calls")
    else:
        yield frame({}, str(choice.get("finish_reason") or "stop"))
    # **始终补一个 usage 终点帧**（带积分），客户端据此显示「消耗 N 积分」。
    # 原来只在 `result["usage"]` 非空时发，且原样透传 —— Loomy 的 usage 里
    # 没有 credit，客户端就永远显示不出消耗。
    yield frame({}, None, with_usage=True)
    yield b"data: [DONE]\n\n"


async def messages(request):
    """Anthropic 协议。**工具调用经协议桥全量映射**（修复执行工具中断）。

    ## 历史坑（本次修复）

    旧实现在请求方向把 `tools` 定义、assistant 的 `tool_use` 块、user 的
    `tool_result` 块**全部丢弃**（只抽 text），在流式方向把
    `delta.tool_calls` 静默丢掉、stop_reason 恒 `end_turn`。结果就是
    「任务跑到执行工具的那一轮，客户端收到『助手结束回合』但没有调用，
    突然终止」。现在整条链路交给 `protocol_bridge`：

    * 请求：`anthropic_to_openai`（tools/tool_use/tool_result 全量映射）
    * 非流式：`openai_to_anthropic`（tool_use 块 + thinking 块 + 缓存 usage）
    * 流式：`anthropic_stream_relay`（tool_use 块 + input_json_delta +
      thinking 块 + 空闲心跳 + 上游错误显式 error 事件）
    """
    body = await _body_of(request)
    normalized = bridge.anthropic_to_openai(body)
    model = str(body.get("model") or "")
    if not body.get("stream"):
        normalized["stream"] = False
        response = await _forward(normalized, request)
        if getattr(response, "status_code", 200) >= 400:
            return response
        try:
            payload = json.loads(response.body)
        except Exception:  # noqa: BLE001
            return response
        return JSONResponse(bridge.openai_to_anthropic(payload, model))
    # 流式：内层 OpenAI chunk 流 → 协议桥转 Anthropic 事件流
    inner = await _forward_stream(normalized, request)
    if getattr(inner, "status_code", 200) >= 400:
        return inner
    return bridge.anthropic_stream_relay(inner, model, prefix="loomy")


async def count_tokens(request):
    """本地估算（上游没有这个接口）。"""
    body = await _body_of(request)
    parts = []
    if isinstance(body.get("system"), str):
        parts.append(body["system"])
    for message in body.get("messages") or []:
        if isinstance(message, dict):
            content = message.get("content")
            parts.append(content if isinstance(content, str) else str(content or ""))
    text = "\n".join(parts)
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return JSONResponse({"input_tokens": cjk + max(1, (len(text) - cjk) // 4)})


async def responses(request):
    """OpenAI Responses 协议。**工具调用经协议桥全量映射**。

    旧实现只认 `input` 的字符串形态，`function_call` /
    `function_call_output` 输入项不认（Codex 的工具循环第二轮就断），
    输出方向不发 function_call 项、流式没有
    `response.function_call_arguments.delta`。整条链路现在交给
    `protocol_bridge.responses_to_openai` / `openai_to_responses` /
    `responses_stream_relay`。
    """
    body = await _body_of(request)
    normalized = bridge.responses_to_openai(body)
    model = str(body.get("model") or "")
    if not body.get("stream"):
        normalized["stream"] = False
        response = await _forward(normalized, request)
        if getattr(response, "status_code", 200) >= 400:
            return response
        try:
            payload = json.loads(response.body)
        except Exception:  # noqa: BLE001
            return response
        return JSONResponse(bridge.openai_to_responses(payload, model))
    inner = await _forward_stream(normalized, request)
    if getattr(inner, "status_code", 200) >= 400:
        return inner
    return bridge.responses_stream_relay(inner, model, prefix="loomy")


def _models_payload(db, request, realm: str) -> dict:
    """`/v1/models` 的同步实现：选号 -> 取 token -> 拉模型目录。

    同步网络调用，必须由调用方放进工作线程（理由同 `_attempt`）。
    """
    account = shared.select_account(
        db, storage=loomy_accounts.PLATFORM, realm=realm,
        key=shared.key_row(db, request))
    if account is None:
        return {
            "object": "list", "data": shared.catalog_from_db(
                db, loomy_accounts.PLATFORM),
            "note": "号池没有可用 Loomy 账号，仅返回配置目录"}
    data = loomy_accounts.ensure_token(db, account)
    models = client.fetch_models(loomy_accounts.token_of(data), realm,
                                 account_id=int(account.id or 0))
    return {"object": "list", "data": models}


async def list_models(request):
    """/v1/models —— 只返回能调的模型；无号时回落数据库目录。"""
    from admin.db import SessionLocal

    with SessionLocal() as db:
        realm = _realm(request)
        await asyncio.to_thread(
            shared.authenticate, db, request, platform=PUBLIC)
        try:
            payload = await asyncio.to_thread(
                _models_payload, db, request, realm)
        except client.UpstreamError as exc:
            return _fail(exc)
    return JSONResponse(payload)


def _balance_payload(db, request, realm: str) -> dict:
    """`/v1/balance` 的同步实现（同步网络，交给工作线程跑）。"""
    account = shared.select_account(
        db, storage=loomy_accounts.PLATFORM, realm=realm,
        key=shared.key_row(db, request))
    if account is None:
        return {"error": "no_available_account"}
    data = loomy_accounts.ensure_token(db, account)
    points = client.fetch_points_balance(
        loomy_accounts.token_of(data), realm,
        account_id=int(account.id or 0))
    return {
        "platform": PUBLIC, "realm": realm, "reachable": True,
        "balance": points.get("available") or 0,
        "available": points.get("available") or 0,
        "base_balance": points.get("balance") or 0,
        "daily_balance": points.get("daily_balance") or 0,
        "unit": "points",
        "raw": points.get("raw") or {},
    }


async def balance(request):
    """`/v1/balance` —— **真实积分余额**。

    ## 历史坑（本次修复）

    之前调的是 `fetch_quota`（拿 models 列表当探针），`/v1/balance`
    永远只回「reachable + 模型数」，一分钱余额都看不到 —— 客户端
    面板的 Loomy 积分显示是空的。Loomy 有真实的积分接口
    （`GET /points/balance`，`availableBalance = 基础 + 当日`），
    现在直接返回它。
    """
    from admin.db import SessionLocal

    with SessionLocal() as db:
        realm = _realm(request)
        await asyncio.to_thread(
            shared.authenticate, db, request, platform=PUBLIC)
        try:
            payload = await asyncio.to_thread(
                _balance_payload, db, request, realm)
        except client.UpstreamError as exc:
            return _fail(exc)
    if payload.get("error") == "no_available_account":
        return JSONResponse({"platform": PUBLIC, "realm": realm,
                             "reachable": False, "balance": 0,
                             "note": "号池没有可用账号"}, status_code=503)
    return JSONResponse(payload)


_HANDLERS = {
    "/v1/chat/completions": chat_completions,
    "/v1/messages": messages,
    "/v1/messages/count_tokens": count_tokens,
    "/v1/responses": responses,
    "/v1/models": list_models,
    "/v1/balance": balance,
}


async def dispatch(request, path: str):
    """`PlatformDispatchMiddleware` 的唯一入口（**必须 async**）。"""
    handler = _HANDLERS.get(path)
    if handler is None:
        return JSONResponse(
            {"error": {"message": "Loomy 不支持 %s" % path,
                        "type": "invalid_request_error"}},
            status_code=404)
    try:
        return await handler(request)
    except shared.PlatformRejected as exc:
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return exc.anthropic()
        return exc.openai()
