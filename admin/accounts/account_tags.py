"""账号标签（tags）：存成逗号分隔的短串，接口一律给数组。

## 为什么需要

同一个平台里「企业版 / 个人版」账号混在一个号池：选号、限额、排障都要能一眼
分开（例：千问办公的企业版账号）。`Account.name` 是昵称、`note` 只存在于
`ApiKey` / `ModelConfig` 上，都不能拿来当标签 —— 标签必须能多值、可搜索、
可批量增删，所以单开一列。

## 存储口径

`accounts.tags` 是 `VARCHAR(255)`、逗号分隔：

* 不用 JSON 数组：MySQL 老版本与 SQLite 都能直接 `LIKE '%企业版%'` 搜，
  人工改库也不用考虑转义；
* 不用 TEXT：老 MySQL 不接受 TEXT DEFAULT（见 `admin/db.py` 的注释），
  而这一列必须有默认值，否则老库迁移后全是 NULL。

## 清洗口径

标签会被原样渲染到管理后台（和 `name` 同一条 XSS 面），所以每个标签都过
`clean_display_name`（去 HTML/JS 元字符与控制字符），再限长、去重、限个数。
"""
from __future__ import annotations

import re

#: 单个账号最多几个标签（多了表格里也放不下）。
MAX_TAGS = 8
#: 单个标签最长字符数。
MAX_TAG_LEN = 24
#: 存储分隔符。标签内部不允许出现它，否则解析会裂开。
SEP = ","

_BAD = re.compile(r"[<>&\"'`\\\x00-\x1f\x7f]")


def clean_tag(value) -> str:
    """把任意输入收敛成一个「只能当纯文本展示」的标签；不合法返回空串。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    text = _BAD.sub("", value).replace(SEP, " ").strip()
    text = text[:MAX_TAG_LEN].strip()
    if text.lower() in ("null", "none", "undefined"):
        return ""
    return text


def normalize_tags(value) -> list[str]:
    """任意输入（数组 / 逗号串 / None）→ 去重后的标签数组（保持先后顺序）。"""
    if value is None:
        return []
    if isinstance(value, str):
        raw = value.split(SEP)
    elif isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raw = [value]
    out: list[str] = []
    for item in raw:
        tag = clean_tag(item)
        if not tag or tag in out:
            continue
        out.append(tag)
        if len(out) >= MAX_TAGS:
            break
    return out


def parse_tags(raw) -> list[str]:
    """DB 里的字符串 → 数组。脏数据（NULL / 类型不对）一律降级成空数组。"""
    return normalize_tags(raw)


def dump_tags(tags) -> str:
    """数组 → DB 字符串。"""
    return SEP.join(normalize_tags(tags))


def add_tags(current, extra) -> list[str]:
    """在现有标签基础上追加（幂等、去重、超限截断）。"""
    merged = parse_tags(current)
    for tag in normalize_tags(extra):
        if tag not in merged:
            merged.append(tag)
    return merged[:MAX_TAGS]


def remove_tags(current, drop) -> list[str]:
    """从现有标签里删掉给定标签（幂等）。"""
    drop_set = set(normalize_tags(drop))
    return [tag for tag in parse_tags(current) if tag not in drop_set]
