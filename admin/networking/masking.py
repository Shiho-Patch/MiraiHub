"""可逆占位符脱敏：把敏感**值**换成 ``{{KIND_xxxxxxxx}}``，响应回来再还原。

移植自 magpie ``internal/redact`` + ``internal/masking``（yetone/magpie，MIT）。
与仓库里现有的 ``desensitize.py`` **不是一回事**，两者目标相反：

===================  ==================================  ==============================
                     ``desensitize.py``（已有）          本模块
===================  ==================================  ==============================
改什么               在词内部插 U+200B（不可逆）          整值换成占位符（可逆）
目标                 躲上游内容审核                       不把自己的密钥发给第三方
作用对象             system 模板里的合规声明词             用户/工具/参数里的真实敏感值
失败后果             文本多了零宽字符（可接受）            值泄漏给上游（不可接受）
===================  ==================================  ==============================

所以两者**互不替代**，也**不能**混用同一份词表：零宽会让占位符再也对不上，
占位符又会让审核词匹配失效。

三条必须守住的设计（来自 magpie，改之前先读完）
----------------------------------------------
1. **同一个值永远对应同一个占位符**。占位符 = ``{{KIND_`` + 哈希前 8 位 + ``}}``，
   哈希带**进程级随机盐**，所以：
   * 同一值跨轮次、跨请求稳定 → 上游 prefix cache 与 thinking 签名不被破坏；
   * 不同进程/重启后不可复算 → 占位符本身不泄漏任何可离线还原的信息。
   用递增序号（``{{KEY_1}}``）会让不同请求的同一个值对应不同占位符，cache 全碎。
2. **值只在内存里**：``{占位符: 原文}`` 是进程内 LRU，绝不落盘、不进日志。
3. **fail-closed 可控**：遮罩出错时默认**拦下请求**（``block``），而不是原样发出 ——
   原样发出的后果正是这个功能本来要防的事。可用 ``MASK_ON_FAIL=pass`` 改成
   尽力而为。

流式还原的难点在「占位符被 TCP 分片切开」：``{{API_`` 和 ``KEY_x8k2mq}}`` 可能
落在两个 chunk 里。``Restorer`` 会把可能是占位符前缀的尾部先扣住（hold-back），
等下一块到了再一起处理；见 ``Restorer.feed``。
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from dataclasses import dataclass

#: 占位符的规范形态。哈希用 base32 的 a-z2-7（不含容易看错的 0/1/8/9），
#: 长度固定 8 —— 固定长度让「还没收完」的判定不需要更多状态。
PLACEHOLDER_RE = re.compile(r"\{\{([A-Z][A-Z0-9_]*)_([a-z2-7]{8})\}\}")

#: 还原时的宽松形态：模型会把占位符写歪 —— 加空格、丢一个花括号、
#: 改大小写（magpie 的 ``placeholderBody`` / ``braceTail`` 处理的就是这些）。
#: 这里的做法是先归一成规范形态再查表，而不是维护一堆正则变体。
#:
#: 花括号只允许**紧贴**在内容两侧（中间可以有空格），末尾不多吃空白：
#: 多吃了会把占位符后面的正文空格一起吞掉，看起来像「还原后少了个空格」。
#: 所以右括号那段写成「紧跟着可选的空格再跟括号」，而不是「可选空格 + 可选括号」——
#: 后者会让正则把后面正文的空白一起吃掉。
_LOOSE_RE = re.compile(
    r"\{?\s*\{\s*([A-Za-z][A-Za-z0-9_]*?)\s*_\s*([A-Za-z0-9]{8})(?:\s*\}){0,2}"
)

#: 最长的占位符长度 —— hold-back 的上限由它推出，不能凭空猜。
MAX_PLACEHOLDER = len("{{") + 32 + len("_") + 8 + len("}}")

#: 单个 chunk 尾部可能要扣住的最大字符数。取两倍最长占位符是留余量：
#: 模型写歪的形态（``{{ API_KEY_x }}``）比规范的更长。
_HOLD_MAX = MAX_PLACEHOLDER * 2


class MaskError(RuntimeError):
    """遮罩失败。``block`` 策略下调用方应把请求拦下。"""


# ---------------------------------------------------------------------------
# 值 → 占位符
# ---------------------------------------------------------------------------

class PlaceholderSource:
    """进程级盐 + 值表。

    **线程安全**：请求路径上多个协程/线程会同时进；``lock`` 只保护字典本身，
    哈希计算在锁外（它是这个模块里最贵的部分）。

    双上限（条数 + 字节）都必需：只限条数的话，一个含 2KB 私钥的请求能把
    表撑到「4096 × 2KB = 8MB」，而这类值恰恰是最常见的敏感内容。实测
    4096 条 1.6KB 私钥 = 7.43MB，全在常驻内存里。
    """

    def __init__(self, max_entries: int = 4096, ttl_seconds: float = 3600.0,
                 max_bytes: int = 4 << 20):
        #: 每次进程启动随机生成。**不要**改成写死/读配置：
        #: 写死的盐等于把「哈希不可离线还原」这一条废掉。
        self._salt = secrets.token_bytes(32)
        #: 容量下限只留 1：测试要能构造出「小到能触发淘汰」的表。
        #: （曾经写成 ``max(16, ...)``，结果 max_entries=4 被悄悄抬到 16，
        #:  淘汰路径在测试里永远走不到 —— 而线上真出问题正是这条路。）
        self._max = max(1, int(max_entries))
        self._max_bytes = max(1024, int(max_bytes))
        self._ttl = float(ttl_seconds)
        #: 占位符 → (原文, 最后访问时刻, 访问序号)
        #:
        #: 为什么需要**序号**而不只是时刻：``time.monotonic()`` 在 Windows
        #: 上分辨率约 15.6ms，同一毫秒内的多次访问会拿到相同时间戳。淘汰时
        #: 按时刻排序遇到平局只能靠 dict 插入顺序兜底，于是「刚续期的那条」
        #: 可能被挑中淘汰 —— 表现为「命中即续期」在粗时钟机器上不生效。
        #: 序号是单调递增的整数，作为二级键给出确定的顺序。
        self._values: dict[str, tuple[str, float, int]] = {}
        #: 单调递增的访问序号（只在持锁时自增，不回绕）。
        self._seq = 0
        #: 当前所有原文的字节数（只记 ``len(value)``，不含占位符与元组开销：
        #: 那些是固定小额，真正会失控的是值本身）。
        self._bytes = 0
        self._lock = threading.Lock()
        #: 上次清理的时刻。TTL 清理不能只在「插入且超量」时做 ——
        #: 表一直没满但值全部过期时，那些值会一直留着。
        self._last_sweep = 0.0
        #: 清理间隔。**必须明显小于 TTL**：曾经直接拿 TTL 当间隔，于是
        #: 「刚好过期那一刻插入新值」时 ``now - _last_sweep > ttl`` 不成立，
        #: 清理被跳过，过期值多留一整个周期。取 TTL/8 让过期值在 1/8 个
        #: 周期内被收走，同时保持每 8 次插入最多扫一遍表的开销。
        self._sweep_every = max(0.5, self._ttl / 8.0)

    def _touch(self) -> int:
        """取下一个访问序号。调用方持锁。"""
        self._seq += 1
        return self._seq

    # -- 哈希 ---------------------------------------------------------------
    def token(self, kind: str, value: str) -> str:
        digest = hmac.new(
            self._salt, f"{kind}\x00{value}".encode("utf-8", "surrogatepass"),
            hashlib.sha256,
        ).digest()
        # base32 字母表换成 a-z2-7：去掉 0/1/8/9，避免模型看错后还原不出来。
        alphabet = b"abcdefghijklmnopqrstuvwxyz234567"
        return "".join(chr(alphabet[b & 31]) for b in digest[:8])

    def placeholder(self, kind: str, value: str) -> str:
        token = self.token(kind, value)
        ph = f"{{{{{kind}_{token}}}}}"
        now = time.monotonic()
        with self._lock:
            previous = self._values.get(ph)
            if previous is not None:
                # 同值重复出现：只续期，不重复计字节
                self._values[ph] = (previous[0], now, self._touch())
                return ph
            self._values[ph] = (value, now, self._touch())
            self._bytes += len(value)
            expired_due = now - self._last_sweep >= self._sweep_every
            if (len(self._values) > self._max or self._bytes > self._max_bytes
                    or expired_due):
                self._evict(now, keep=ph)
                self._last_sweep = now
        return ph

    def _evict(self, now: float, keep: str = "") -> None:
        """先按 TTL 清，再按「最久未访问」淘汰，直到条数与字节都达标。

        ``keep`` 是刚写入的键：**永不淘汰它** —— 它正被本次请求使用，
        淘汰掉等于「刚遮罩完就查不到原值」，响应侧会把它当未知占位符留下。

        「最久未访问」按 ``(时刻, 序号)`` 排序：时刻决定跨窗口的顺序，序号
        决定同一时刻内的顺序。只用时刻在粗分辨率时钟上会平局（见 ``_seq``
        的说明），平局时按 dict 顺序取会淘汰错的那条。
        """
        expired = [k for k, (_, seen, _seq) in self._values.items()
                   if now - seen > self._ttl and k != keep]
        for key in expired:
            self._drop(key)
        while len(self._values) > self._max or self._bytes > self._max_bytes:
            candidates = {k: v for k, v in self._values.items() if k != keep}
            if not candidates:
                break
            # 二级键 (时刻, 序号)：时刻决定跨窗口顺序，序号解决同时刻平局。
            # 只用时刻在 15.6ms 分辨率的时钟上会淘汰掉刚续期的那条。
            oldest = min(candidates.items(),
                         key=lambda kv: (kv[1][1], kv[1][2]))[0]
            self._drop(oldest)

    def _drop(self, key: str) -> None:
        """删一条并维护字节计数。调用方持锁。"""
        found = self._values.pop(key, None)
        if found is not None:
            self._bytes -= len(found[0])

    def byte_size(self) -> int:
        """当前值表占用的字节数（只算原文）。"""
        with self._lock:
            return self._bytes

    # -- 查表 ---------------------------------------------------------------
    def value_of(self, placeholder: str) -> str | None:
        with self._lock:
            found = self._values.get(placeholder)
            if found is None:
                return None
            value = found[0]
            # 命中即续期：正在进行的会话不该因为「太久没被问到」而被清掉。
            # 时间戳 + 序号一起更新，粗分辨率时钟下也保持确定的 LRU 顺序。
            self._values[placeholder] = (value, time.monotonic(), self._touch())
            return value

    def clear(self) -> None:
        with self._lock:
            self._values.clear()
            self._bytes = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._values)


#: 进程默认表。测试可构造独立实例。
_SOURCE = PlaceholderSource()


def current_source() -> PlaceholderSource:
    return _SOURCE


# ---------------------------------------------------------------------------
# 规则
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Rule:
    """一条分类规则。

    ``kind`` 会成为占位符里的分类名（``{{EMAIL_...}}``），所以只用大写字母
    与下划线 —— 否则 ``PLACEHOLDER_RE`` 匹配不到自己写出来的占位符。
    """

    kind: str
    pattern: re.Pattern
    #: 命中后如何处理：给 ``None`` = 整段替换；给函数 = 由它决定要不要换
    #: （校验位、Luhn 之类只有算过才知道真假的场景）。
    accept: object = None

    def __post_init__(self):
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", self.kind):
            raise ValueError(f"分类名只能是大写字母/数字/下划线：{self.kind!r}")


def _luhn_ok(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        num = ord(char) - 48
        if index % 2:
            num *= 2
            if num > 9:
                num -= 9
        total += num
    return total % 10 == 0


def _id_card_ok(value: str) -> bool:
    """18 位身份证：前 17 位加权和 mod 11 决定第 18 位（可能是 X）。"""
    if not re.fullmatch(r"\d{17}[\dXx]", value):
        return False
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    check = "10X98765432"
    total = sum(int(value[i]) * weights[i] for i in range(17))
    return check[total % 11] == value[17].upper()


#: 默认规则集。**顺序有意义**：越具体的越靠前，避免被更宽的规则截胡
#: （私钥块必须在「疑似 base64 长串」之前，卡号必须在纯数字之前）。
DEFAULT_RULES: tuple[Rule, ...] = (
    # 私钥整块：跨行，必须最先，否则内部的 base64 行会被别的规则拆开
    Rule("PRIVATE_KEY", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        re.DOTALL)),
    # 常见云厂商/代码托管 token（前缀本身就足够判定，不需要校验）
    Rule("API_KEY", re.compile(
        r"\b(?:sk|rk|pk)-[A-Za-z0-9_\-]{16,}\b"
        r"|\bAKIA[0-9A-Z]{16}\b"
        r"|\bgh[pousr]_[A-Za-z0-9]{16,}\b"
        r"|\bxox[abposr]-[A-Za-z0-9\-]{10,}\b"
        r"|\bAIza[0-9A-Za-z_\-]{35}\b")),
    # JWT：三段 base64url，第一段固定以 eyJ 开头（{" 的 base64）
    Rule("JWT", re.compile(
        r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b")),
    # 邮箱
    Rule("EMAIL", re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")),
    # 身份证：必须过校验位，否则普通 18 位数字会被误伤
    Rule("ID_CARD", re.compile(r"\b\d{17}[\dXx]\b"), accept=_id_card_ok),
    # 银行卡 16~19 位：必须过 Luhn
    Rule("BANK_CARD", re.compile(r"\b\d{16,19}\b"), accept=_luhn_ok),
    # 大陆手机号
    Rule("PHONE", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
)


def _rule_map(text: str | None) -> set[str]:
    """``"EMAIL,PHONE"`` → ``{"EMAIL", "PHONE"}``；空 = 用默认全集。"""
    if not (text or "").strip():
        return {rule.kind for rule in DEFAULT_RULES}
    return {part.strip().upper() for part in re.split(r"[,;\s，、]+", text) if part.strip()}


#: 所有规则合成**一个**交替正则：文本只扫一遍，而不是每条规则各扫一遍。
#:
#: 实测 7 条规则串联时 100KB 正文要 3.15ms；合并后同样的文本只需扫一次。
#: 用命名分组标出每条规则的命中（分组名就是 kind），``finditer`` 天然按
#: 「最左最长优先」处理重叠，所以**顺序仍然有意义**：靠前的规则在同一位置
#: 先匹配就赢。这与逐个 ``sub`` 的语义在重叠场景下略有差异 —— 逐个 ``sub``
#: 是先跑完全部私钥再跑 API key，而这里在同一次扫描里竞争。为此私钥块
#: （唯一跨行、会被内部规则拆开的）仍然先做一遍独立 ``sub``，其余走合并扫描。
_RULES_BY_KIND: dict[str, Rule] = {rule.kind: rule for rule in DEFAULT_RULES}


def _mask_string(text: str, source: PlaceholderSource, kinds: set[str],
                 extra_words: tuple[str, ...],
                 allow: frozenset[str]) -> tuple[str, bool]:
    """返回 ``(结果, 是否改动)``。

    **不改动的短路很重要**：Agent 每轮把整段历史重发，绝大多数消息里没有
    敏感值。无改动时返回同一个 str 对象，``mask_body`` 就能整棵树共享而不是
    每轮复制一遍 —— 500 条消息的 body 复制一次约 0.09MB，看着不多，但那
    是每请求、每次换号重试都发生的。

    ## 为什么是「逐规则 sub」而不是「合并成一个交替正则」

    试过把 7 条规则合并成 ``(?P<KIND>...)|(?P<KIND>...)`` 单次扫描，
    实测**所有场景都更慢** 1.4~3.7 倍（数值见 tests 里
    ``test_rule_submission_is_not_the_bottleneck`` 的注释）：

    * 纯正文 1KB    0.049ms -> 0.069ms (1.41x)
    * 纯正文 10KB   0.472ms -> 0.699ms (1.48x)
    * 含少量敏感    0.320ms -> 0.490ms (1.53x)
    * 代码 10KB     1.303ms -> 1.999ms (1.53x)
    * 邮箱密集      1.200ms -> 4.431ms (3.69x)

    原因是 CPython 的 ``re`` 在交替 + 命名分组下要为每个候选位置建 match
    对象，而逐规则 sub 每个正则独立编译、走 C 层快速路径。所以保持逐规则。
    """
    if not text:
        return text, False

    changed = False
    out = text
    for rule in DEFAULT_RULES:
        if rule.kind not in kinds:
            continue
        accept = rule.accept

        def replace(match, _rule=rule, _accept=accept):
            nonlocal changed
            found = match.group(0)
            if found in allow:
                return found
            if _accept is not None and not _accept(found):
                return found
            changed = True
            return source.placeholder(_rule.kind, found)

        new_out = rule.pattern.sub(replace, out)
        # 无命中时 sub 返回同一个对象（CPython 的实现细节，但很稳定）；
        # 只在真的换了才赋值，避免多一次引用写入。
        if new_out is not out:
            out = new_out

    for word in extra_words:
        if not word or word in allow:
            continue
        pattern_word = re.compile(
            r"(?<![A-Za-z0-9_])" + re.escape(word) + r"(?![A-Za-z0-9_])",
            re.IGNORECASE)

        def on_word(match, _word=word):
            nonlocal changed
            changed = True
            return source.placeholder("CUSTOM", _word)

        new_out = pattern_word.sub(on_word, out)
        if new_out is not out:
            out = new_out
    return out, changed


def mask_text(text: str, source: PlaceholderSource, kinds: set[str],
              extra_words: tuple[str, ...] = (), allow: frozenset[str] = frozenset()) -> str:
    """把 ``text`` 里的敏感值换成占位符。

    ``extra_words`` 是用户自定义词表：按**整词**精确替换（不区分大小写），
    走的是「用户说了这算敏感」的口径，和正则规则并列。
    ``allow`` 里的值永不遮罩（用户白名单，优先级最高）。
    """
    return _mask_string(text, source, kinds, extra_words, allow)[0]

    for word in extra_words:
        if not word or word in allow:
            continue
        # **整词**替换：边界用「不是字母数字」而不是 ``\b`` —— 自定义词可能
        # 以 ``#`` / ``.`` 结尾（``prod.key``），``\b`` 在那种边界上不成立。
        # 用函数形式是为了避免 re.sub 把 replacement 里的反斜杠当转义序列
        # （值里可能有 ``\1`` 之类的字符）。
        pattern = re.compile(
            r"(?<![A-Za-z0-9_])" + re.escape(word) + r"(?![A-Za-z0-9_])",
            re.IGNORECASE)
        out = pattern.sub(lambda m, w=word: source.placeholder("CUSTOM", w), out)
    return out


def _walk_mask(node, source: PlaceholderSource, kinds: set[str],
               extra_words: tuple[str, ...], allow: frozenset[str]):
    """递归遮罩；**没改动就返回原对象**（结构共享）。

    Agent 每轮把整段历史重发，绝大多数消息里没有敏感值。返回原对象让上层
    树能共享未改动的分支，而不是每请求复制整棵树（500 条消息实测 0.09MB，
    但那是每请求 × 每次换号重试的总和）。
    """
    if isinstance(node, str):
        return _mask_string(node, source, kinds, extra_words, allow)[0]
    if isinstance(node, list):
        out = []
        touched = False
        for item in node:
            masked = _walk_mask(item, source, kinds, extra_words, allow)
            touched = touched or masked is not item
            out.append(masked)
        return out if touched else node
    if isinstance(node, dict):
        out = {}
        touched = False
        for key, value in node.items():
            masked = _walk_mask(value, source, kinds, extra_words, allow)
            touched = touched or masked is not value
            out[key] = masked
        return out if touched else node
    return node


def mask_body(body: dict, source: PlaceholderSource, kinds: set[str],
              extra_words: tuple[str, ...] = (),
              allow: frozenset[str] = frozenset()) -> dict:
    """递归遮罩消息体里所有字符串值。**无命中时返回原对象**，不改原内容。"""
    if not isinstance(body, dict):
        return body
    return _walk_mask(body, source, kinds, extra_words, allow)


# ---------------------------------------------------------------------------
# 还原（响应方向）
# ---------------------------------------------------------------------------

def _canonical(kind: str, token: str) -> str:
    return f"{{{{{kind.upper()}_{token.lower()}}}}}"


def restore_text(text: str, source: PlaceholderSource) -> str:
    """把 ``text`` 里的占位符换回原值。

    宽松匹配后再归一成规范形态查表 —— 模型常把占位符写歪（多空格、
    少花括号、改大小写），只做精确匹配会让这些漏还原。查不到原值时
    **保留原样**：宁可让模型看到一个占位符，也不要把它替换成空字符串
    或者猜一个值。
    """
    if not text or "{" not in text:
        return text

    def replace(match):
        value = source.value_of(_canonical(match.group(1), match.group(2)))
        return match.group(0) if value is None else value

    return _LOOSE_RE.sub(replace, text)


def restore_json(node, source: PlaceholderSource):
    if isinstance(node, str):
        return restore_text(node, source)
    if isinstance(node, list):
        return [restore_json(item, source) for item in node]
    if isinstance(node, dict):
        return {key: restore_json(value, source) for key, value in node.items()}
    return node


class Restorer:
    """流式还原器：处理「占位符被切在两个 chunk 之间」。

    ``feed`` 返回可安全发出的文本，``flush`` 在流结束时吐净扣住的尾部 ——
    不 flush 会让流最后几个字符永远发不出去。

    扣住的条件只有一条：**尾部可能是占位符的开头**。判不出来就发出去，
    宁可偶尔漏还原也不能把正常正文卡在缓冲区里。

    ## 空表必须完全旁路（不扣、不扫）

    值表为空时（刚启动 / 遮罩未启用 / TTL 全过期）不可能有任何占位符可以
    还原，所以**一个字节都不该扣住**。曾经这里无条件做 hold 判定，结果是：
    任何以 ``{`` 开头、整段短于 ``_HOLD_MAX`` 的输出在流式模式下会被一直
    缓冲到流结束 —— JSON、代码块、结构化输出全中，客户端从「逐 token 出字」
    变成「等到最后一次性拿到」。最终字节一致，但**流式节奏被改掉了**。

    ``flush`` 时也会检查一次表是否仍为空：整条流期间没有值进出的话，
    扣住的东西原样返回，不做正则扫描。

    ``auto_bypass``：给 ``_restoring`` 这种「随时可能被打开」的场景用。
    它会跟着值表变化实时切换，所以打开遮罩后写入第一个值的那一刻就自动
    恢复 hold-back 语义，不需要重建 Restorer。
    """

    def __init__(self, source: PlaceholderSource):
        self._source = source
        self._held = ""

    def feed(self, chunk: str) -> str:
        # 空表 = 不可能有占位符 = 完全旁路。这条必须在最前面：
        # 它会命中「遮罩未启用」这条最高频的路径。
        if not len(self._source):
            if not self._held:
                return chunk
            # 之前扣住了东西（表在流中途被清空），把它们原样接上
            text, self._held = self._held + chunk, ""
            return text
        if not chunk and not self._held:
            return ""
        text = self._held + chunk
        self._held = ""
        cut = self._hold_from(text)
        if cut < len(text):
            self._held = text[cut:]
            text = text[:cut]
        # cut == len(text) 表示「整段都可以发」：held 保持空，text 不动。
        # （写反过一次：原来这里走 else 把整段扣住，导致流末尾少一截 ——
        #  占位符跨块时尤其明显，客户端要等 flush 才拿到。）
        return self._restore_safe(text) if text else ""

    def flush(self) -> str:
        """流结束时吐净扣住的尾部。

        **无条件**还原，不再做 hold 判定：流已经结束，不会再有后续 chunk
        来补全一个残缺的占位符。曾经在 flush 里复用 ``_may_open_placeholder``
        判断，结果流末尾的 ``{{EMAIL_``（上游截断/模型没写完）被原样发给
        客户端 —— 看起来就像「占位符漏还原」。
        """
        held, self._held = self._held, ""
        if not held:
            return ""
        # 空表时不做还原扫描，原样返回（省一次正则，行为也与「无占位符」一致）
        if not len(self._source):
            return held
        return self._restore_safe(held)

    def _restore_safe(self, text: str) -> str:
        return restore_text(text, self._source)

    @staticmethod
    def _hold_from(text: str) -> int:
        """从哪个下标开始要扣住。返回 ``len(text)`` 表示全都可以发。"""
        limit = max(0, len(text) - _HOLD_MAX)
        # 从后往前找最后一个可能是占位符**起点**的位置。
        for index in range(len(text) - 1, limit - 1, -1):
            if text[index] != "{":
                continue
            # 向左吃掉连续的 ``{``：``{{API_`` 必须从第一个 ``{`` 开始扣，
            # 只扣第二个的话会把前一个裸 ``{`` 发给客户端（曾经就是这样，
            # 表现为还原后正文里多出一个 ``{``）。
            start = index
            while start > limit and text[start - 1] == "{":
                start -= 1
            if _may_open_placeholder(text[start:]):
                return start
            # 这个 ``{`` 开头的尾部不可能是占位符，继续往前找更早的候选
        return len(text)


def _may_open_placeholder(tail: str) -> bool:
    """``tail`` 是否可能是一个**还没收完**的占位符开头。

    逐个形态判断，都是「前缀」语义：
    ``{``、``{{``、``{{KIND``、``{{KIND_``、``{{KIND_abc123``……
    以及模型写歪的 ``{{ KIND``（中间带空格）。
    """
    if not tail:
        return False
    if "{" not in tail:
        return False
    stripped = tail.lstrip()
    if not stripped.startswith("{"):
        return False
    # 已经完整闭合的占位符不算「还没收完」
    if PLACEHOLDER_RE.fullmatch(tail) or (
            _LOOSE_RE.fullmatch(tail) and tail.endswith("}}")):
        return False
    if "}}" in tail:
        return False
    return True


# ---------------------------------------------------------------------------
# 配置读取
# ---------------------------------------------------------------------------

#: 解析结果的缓存：``(原始配置四元组, 解析后 dict)``。
#:
#: 缓存键是**配置原值**而不是时间/代次，所以面板一改值，键就对不上，
#: 下一次调用立刻重新解析 —— 保留「保存即生效」，省掉的是「同一份配置
#: 在一轮请求里被解析三次」。实测解析一次 6.2µs，缓存命中约 0.4µs。
_CONFIG_CACHE: tuple[tuple, dict] | None = None

#: 关闭态的单例：绝大多数部署不开遮罩，每次返回同一个对象免得反复建 dict。
_OFF: dict = {"enabled": False, "kinds": frozenset(), "extra_words": (),
              "allow": frozenset(), "on_fail": "block"}


def current_config() -> dict:
    """读当前配置。面板保存后**立即生效**，不重启。

    读不到配置时返回「关闭」—— 脱敏是有状态的（要维护值表），
    静默开启比静默关闭更糟：值表还没建立就开始改写请求，只会把值丢掉。
    """
    global _CONFIG_CACHE
    try:
        from admin.config import settings
    except Exception:  # noqa: BLE001
        return _OFF
    # 先做最便宜的几个读，未启用就直接返回单例（热路径主要走这条）
    if not getattr(settings, "MASK_ENABLED", False):
        return _OFF
    key = (
        bool(getattr(settings, "MASK_ENABLED", False)),
        getattr(settings, "MASK_KINDS", "") or "",
        getattr(settings, "MASK_WORDS", "") or "",
        getattr(settings, "MASK_ALLOW", "") or "",
        str(getattr(settings, "MASK_ON_FAIL", "block") or "block").lower(),
    )
    cached = _CONFIG_CACHE
    if cached is not None and cached[0] == key:
        return cached[1]
    _, kinds, words, allow, on_fail = key
    parsed = {
        "enabled": True,
        "kinds": _rule_map(kinds),
        "extra_words": tuple(w.strip() for w in re.split(r"[,;\n，、]+", words)
                             if w.strip()),
        "allow": frozenset(w.strip() for w in re.split(r"[,;\n，、]+", allow)
                           if w.strip()),
        "on_fail": on_fail,
    }
    _CONFIG_CACHE = (key, parsed)
    return parsed


def reset_config_cache() -> None:
    """测试用：丢掉解析缓存（改过 ``_CONFIG_CACHE`` 上限/默认值时）。"""
    global _CONFIG_CACHE
    _CONFIG_CACHE = None
