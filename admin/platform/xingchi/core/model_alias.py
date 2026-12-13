"""星驰模型别名：站点下线旧模型后，**旧名字继续能调**。

## 为什么需要（2026-12-13 现场）

客户端（Codex）里配的是 `gpt-6.1-sol-xingchi`。站点在 12-13 把 `gpt-6.1-sol`
下线、只留 `gpt-6.3-astra`，于是每条请求都变成：

    404 Model "gpt-6.1-sol" is not supported by any configured account in this group

用户侧的感受是「网关突然 404」，而真实原因是**上游把模型换了**。公益站换模型
属于常态（分组、模型、窗口都会变），每次换都要求所有客户端改配置不现实，
所以在网关侧留一张「旧名 → 新名」的表：

    gpt-6.1-sol  ->  gpt-6.3-astra

转发时换名字，回包仍用客户端请求的那个名字（客户端不知道自己被映射了），
只多一个 `X-Xingchi-Upstream-Model` 头把真实落点标出来。

## 表怎么改

代码里的默认表只保留**已经确认下线**的映射；临时/新增的用环境变量追加，
不用改代码重启逻辑（进程内即读即用）：

    XINGCHI_MODEL_ALIAS="gpt-6.1-sol=gpt-6.3-astra,旧名=新名"

分隔符支持 `,` / `;` / 换行，`=` 两侧的空格会被去掉。环境变量里的条目
**覆盖**默认表（同名以环境变量为准）。
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger("admin.platform.xingchi.model_alias")

#: 环境变量名：`旧名=新名` 列表，覆盖默认表。
ALIAS_ENV = "XINGCHI_MODEL_ALIAS"

#: 默认映射：站点**已经下线**的模型 → 当前在售的等价模型。
#:
#: 只放确认过的（2026-12-13 实测：分组 3 的 `GET /v1/models` 只回
#: `gpt-6.3-astra`，`gpt-6.1-sol` 直接 404）。猜的映射比 404 更糟：
#: 它会把请求静默发给一个语义不同的模型。
DEFAULT_ALIASES = {
    "gpt-6.1-sol": "gpt-6.3-astra",
}


def _parse(raw: str) -> dict:
    """解析 `旧名=新名` 列表。坏条目直接跳过，不让一个手误关掉整张表。"""
    table: dict = {}
    text = (raw or "").replace(";", ",").replace("\r", ",").replace("\n", ",")
    for chunk in text.split(","):
        name, sep, target = chunk.partition("=")
        if not sep:
            continue
        name = name.strip().lower()
        target = target.strip()
        if name and target and name != target.lower():
            table[name] = target
    return table


def aliases() -> dict:
    """当前生效的别名表（默认表 + 环境变量覆盖）。"""
    table = dict(DEFAULT_ALIASES)
    table.update(_parse(os.environ.get(ALIAS_ENV) or ""))
    return table


def resolve(name: str) -> tuple[str, str]:
    """把客户端请求的名字换成上游认的名字。

    返回 `(上游模型名, 命中的旧名)`；没命中时第二项是空串，
    第一项原样返回（**绝不**因为不认识就换成别的模型）。
    """
    text = str(name or "").strip()
    if not text:
        return text, ""
    target = aliases().get(text.lower())
    if not target or target.lower() == text.lower():
        return text, ""
    return target, text
