"""用户可配置的重试规则：哪些失败值得再问一次，哪些必须原样交给客户端。

移植自 magpie ``internal/settings/retrycodes.go`` 与
``internal/gateway/retry_rules.go``（yetone/magpie，MIT）。这里只保留与
**状态码 / 次数**有关的纯逻辑，不碰 MiraiHub 现有的 ``_classify_error`` /
``_apply_account_policy`` —— 它们按上游业务码处置账号，是另一层。

为什么不整份搬：magpie 的 ``userMayRetry`` 依赖 Go 侧一整套响应体分类
（``promptRefused`` / ``moneySaid`` / ``overflowed`` …）。MiraiHub 的等价物
是 ``admin/routers/proxy.py:_classify_error``。两者叠加会让同一份判定出现
两套口径，所以这里只负责「用户说了算」的那一层，其余仍交给 ``_classify_error``。

口径（与 magpie 一致，改之前先读完）：

* ``pass_codes`` 里的状态码**原样**交给客户端：不原地重试，也**不换号**。
  这一类是「再问一次也改不了」的失败（签名失效、余额不足、内容被拒）。
* 给了 ``retry`` 列表：只有列表里的状态码才原地重试；不在列表里的一律不
  原地重试 —— 但**仍可换号**。换号是「另一个账号还有机会」，与「这次请求
  再问一遍」不是一件事，混起来会把好号也打脏。
* ``count`` 是原地重试次数上限，``None`` = 各平台内置的 ``MAX_ATTEMPTS``。
  「原地」而非「换号」：换号次数由号池预算（``SweepBudget``）单独管。

本模块不 import 任何 ``admin.*``：纯 stdlib，可单独单测，也可在采集前就被
平台代码引用而不触发配置加载。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

#: 原地重试次数的硬上限（与 magpie ``RetryCountMost`` 一致）。
#: 上限存在的理由不是性能，而是「一次请求把整个号池打穿」：次数乘以单次
#: 等待就是客户端看到的最坏延迟，不封顶的话一个手改的配置就能让请求卡死。
RETRY_COUNT_MOST = 10

#: 状态码列表的分隔符。中文逗号与顿号也认：后台配置是给人填的，
#: 全角标点是中文输入法下的默认产物，不认它们等于让人反复试错。
_SPLIT = re.compile(r"[,;\s，、]+")


@dataclass(frozen=True)
class CodeSpan:
    """一个状态码，或一个两端都含的区间（``"500-599"`` → ``{500, 599}``）。"""

    start: int
    end: int

    def __contains__(self, code: int) -> bool:
        return self.start <= code <= self.end

    def __str__(self) -> str:  # 面板回显与日志用
        return str(self.start) if self.start == self.end else f"{self.start}-{self.end}"


def parse_codes(text: str | None) -> tuple[CodeSpan, ...]:
    """解析 ``"429, 500-599"``。

    只接受 400~599：更小的状态码不是失败，「重试 200」没有意义，
    允许它只会让配置错误静默生效。

    非法输入抛 ``ValueError``（中文消息，可直接回显到后台面板）。
    """
    raw = (text or "").strip()
    if not raw:
        return ()
    spans: list[CodeSpan] = []
    for word in _SPLIT.split(raw):
        if not word:
            continue
        head, sep, tail = word.partition("-")
        try:
            start = int(head.strip())
            end = int(tail.strip()) if sep else start
        except ValueError:
            raise ValueError(
                f"状态码只能是 400~599，或 500-599 这样的区间，不接受 {word!r}"
            ) from None
        if start < 400 or end > 599 or end < start:
            raise ValueError(
                f"状态码只能是 400~599，或 500-599 这样的区间，不接受 {word!r}"
            )
        spans.append(CodeSpan(start, end))
    return tuple(spans)


def codes_have(spans: tuple[CodeSpan, ...], code: int) -> bool:
    return any(code in span for span in spans)


def validate(count: int | None, retry: str | None, pass_codes: str | None) -> str | None:
    """校验一份规则；没问题返回 ``None``，否则返回中文错误消息。

    与 ``parse_codes`` 的分工：面板在保存前要一次报出所有问题，所以这里
    不抛异常；运行期解析错误由 ``RetryRules.from_text`` 抛。
    """
    if count is not None and not 0 <= int(count) <= RETRY_COUNT_MOST:
        return f"原地重试次数只能是 0~{RETRY_COUNT_MOST}，不是 {count}"
    for value in (retry, pass_codes):
        try:
            parse_codes(value)
        except ValueError as exc:
            return str(exc)
    return None


@dataclass(frozen=True)
class RetryRules:
    """一份生效的重试规则（全局配置，或平台自己的覆盖）。

    ⚠️ **``count`` 是「同一个账号原地再问几次」，不是换号次数。**

    MiraiHub 各平台的 ``MAX_ATTEMPTS`` 是「**换几个账号**」，与本模块的
    ``count`` 语义不同，不能互相覆盖：
    * 换号次数由号池预算（``SweepBudget`` / ``MAX_ROTATE``）管；
    * ``count`` 只管「同一个号、同一个请求，再问一遍」。

    两者分开是因为失败模式不同：换号治「这个号不行」，原地重试治「这次
    请求撞上了抖动」（边缘节点 502、瞬时超时）。把它们混成一个数字，
    要么原地重试把好号打脏，要么换号额度被抖动吃掉。
    对应到现有代码，``count`` 对标的是 ``loomy/gateway.py:_should_retry_in_place``
    那一类，而不是 ``raccoon/gateway.py:904`` 的 ``for _ in range(MAX_ATTEMPTS)``。
    """

    #: 原地重试次数；``None`` = 用内置默认（各平台的 ``MAX_ATTEMPTS``）。
    count: int | None = None
    #: 值得原地重试的状态码；空 = magpie 口径里的「未设置」，由内置默认决定。
    retry: tuple[CodeSpan, ...] = ()
    #: 原样交给客户端、不重试也不换号的状态码。
    pass_codes: tuple[CodeSpan, ...] = field(default=())

    @property
    def retry_set(self) -> bool:
        """用户是否显式给了 ``retry`` 列表。

        空列表与「没给」必须区分：没给 = 内置默认说了算；给了空 = 什么都不
        重试。两者都写成 ``""`` 时只能当成「没给」——这是 magpie 的选择，
        也是更安全的那个（否则一次误清空就等于关掉全部重试）。
        """
        return bool(self.retry)

    def passes(self, code: int) -> bool:
        """该失败是否原样交给客户端（不重试、不换号）。"""
        return code >= 400 and codes_have(self.pass_codes, code)

    def left_out(self, code: int) -> bool:
        """该失败是否**不**原地重试。

        注意语义：换号不归这里管。``left_out`` 为真只说明「同一个账号再问
        一遍没意义」，另一个账号仍可能成功。
        """
        return self.passes(code) or (
            self.retry_set and code >= 400 and not codes_have(self.retry, code)
        )

    def listed(self, code: int) -> bool:
        """用户是否点名要求重试该状态码。"""
        return (
            self.retry_set
            and not self.passes(code)
            and code >= 400
            and codes_have(self.retry, code)
        )

    def most(self, own: int) -> int:
        """本次生效的原地重试次数上限。"""
        return own if self.count is None else self.count

    @classmethod
    def from_text(
        cls,
        count: int | None = None,
        retry: str | None = "",
        pass_codes: str | None = "",
    ) -> "RetryRules":
        error = validate(count, retry, pass_codes)
        if error:
            raise ValueError(error)
        return cls(
            count=None if count is None else int(count),
            retry=parse_codes(retry),
            pass_codes=parse_codes(pass_codes),
        )


def over(base: RetryRules, own_count=None, own_retry: str | None = "",
         own_pass: str | None = "") -> RetryRules:
    """平台的规则盖在全局之上：给了的项覆盖，没给的沿用 ``base``。

    逐项判断而不是整体替换，是因为实战里最常见的组合是「只调次数」或
    「只加一个 pass 码」，整体替换会逼着把另一项也抄一遍 —— 抄漏一次就是
    线上行为和配置不一致。
    """
    merged = RetryRules(
        count=base.count if own_count is None else int(own_count),
        retry=base.retry if not (own_retry or "").strip() else parse_codes(own_retry),
        pass_codes=(
            base.pass_codes if not (own_pass or "").strip() else parse_codes(own_pass)
        ),
    )
    if merged.count is not None and not 0 <= merged.count <= RETRY_COUNT_MOST:
        raise ValueError(f"原地重试次数只能是 0~{RETRY_COUNT_MOST}，不是 {merged.count}")
    return merged


def in_place_wait(
    again: int,
    base_seconds: float,
    cap_seconds: float,
    retry_after_seconds: float | None = None,
) -> float | None:
    """第 ``again`` 次（从 0 起）原地重试前该等多久；``None`` = 不值得等。

    两条约束都来自 magpie：

    * 等待按 2 的幂增长但**封顶** ``cap_seconds`` —— 不封顶的话第 10 次重试
      要等到下一次发版；
    * 上游给了更长的 ``Retry-After`` 就尊重它（比我们自己猜的更可信），
      但**超过 cap 就不等了** —— 与其在这里干等，不如把「现在不行」如实
      告诉客户端，让它决定换模型还是结束这一轮。
    """
    if again < 0:
        again = 0
    wait = min(base_seconds * (2 ** min(again, 16)), cap_seconds)
    if retry_after_seconds is not None and retry_after_seconds > 0:
        wait = max(wait, retry_after_seconds)
    if wait > cap_seconds:
        return None
    return wait


def current() -> RetryRules:
    """当前生效的规则：读 ``ADMIN_RETRY_COUNT`` / ``_CODES`` / ``_PASS_CODES``。

    **每次调用现读**：后台「运行配置」保存后立即生效，不重启。读不到配置
    （单测直接调用、或 ``admin.config`` 尚未加载）时返回空规则 = 不干预，
    等价于改动前的行为 —— 调参读不到不能反过来改变线上语义。
    """
    try:
        from admin.config import settings
    except Exception:  # noqa: BLE001
        return RetryRules()
    count = getattr(settings, "RETRY_COUNT", -1)
    try:
        return RetryRules.from_text(
            count=None if count is None or int(count) < 0 else int(count),
            retry=getattr(settings, "RETRY_CODES", "") or "",
            pass_codes=getattr(settings, "RETRY_PASS_CODES", "") or "",
        )
    except (TypeError, ValueError):
        # 配置写错不该让请求路径崩：退回「不干预」并由调用方日志里能看到
        return RetryRules()
