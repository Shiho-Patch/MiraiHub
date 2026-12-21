"""`.env` 增量同步：新版本加的配置项，存量部署与客户端版都要能"看见"。

## 问题

配置项写在 `.env.example` 里，但那是**模板**：

* 已经在跑的部署，`.env` 早就建好了。升级之后新键（`WB_SCHEDULER_INPROC`、
  `ADMIN_SHUTDOWN_DRAIN_TIMEOUT`…）在用户的 `.env` 里根本不存在 —— 代码里
  的 `os.getenv(..., 默认值)` 会兜住功能，但用户永远不知道有这个开关；
* 客户端版（MiraiHub EXE）**完全不读 `.env`**：`desktop/app.py` 的
  `configure_environment()` 只写 `config.json` 和那几个固定环境变量；
* 别的开发者拉完代码，也没人告诉他"模板多了 5 个键"。

## 做法

不做"覆盖式"同步（那会毁掉别人调好的值），只做**追加式提示**：

1. 把 `.env.example` 按分节切开（`# ---------- 标题 ----------` 这类）；
2. 每一节里，只要用户的 `.env` 完全没有这一节的键，就把整节**注释形式**
   追加到 `.env` 末尾 —— 带原注释、带默认值、全部 `#` 开头；
3. 已存在的键一律不动；敏感键（密码/密钥/token）连注释都不追加，
   只在结果里报一行"这几项模板更新了，请自行检查"；
4. 写之前备份成 `.env.bak`，写入用临时文件 + 原子替换；
5. 追加的键**全部是注释**，所以同步这件事本身不会改变任何运行时行为 ——
   功能仍然由代码默认值兜住，用户想改时把那行的 `#` 去掉即可。

## 为什么默认注释而不是直接写值

直接写 `WB_SCHEDULER_INPROC=auto` 之类看着更"自动"，但会把一份默认值固化
进用户的 `.env`：以后我们改默认值，用户那边还被老值钉着，而且用户不知道
自己"配置过"这一项。注释形式既能让人发现开关，又不会替人做决定。

## 客户端版

`desktop/app.py` 在 `configure_environment()` 里对**数据目录**调用同一个
`sync_env()`。客户端版把 `.env` 放在数据目录（`%LOCALAPPDATA%\\WorkBuddy2API`），
升级 EXE 不会碰它，但每次启动都会补齐缺失的分节。
"""
from __future__ import annotations

import datetime as _dt
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

#: 敏感键：值不能从模板抄进用户 `.env`（模板里是占位符，抄过去等于写了个假配置）。
_SENSITIVE = re.compile(
    r"(PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|APIKEY|PRIVATE_KEY|CREDENTIAL|"
    r"USKEY|COOKIE|SESSION_KEY)",
    re.IGNORECASE,
)

#: 分节标题行：`# ---------- 标题 ----------` / `# ===== 标题 =====` / `# ---- 标题`
_SECTION = re.compile(r"^#\s*[-=]{3,}\s*(.+?)\s*[-=]{3,}\s*$")

#: 增量标记：`# @new 2026-12-10`。
#:
#: 只同步带这个标记的分节 —— 这是本模块最重要的一条克制。用户 `.env` 通常
#: 是从**某个历史版本**的模板抄来的，跟今天的模板比必然"缺十几节"。把那些
#: 全都搬过去，文件会从 8KB 长到 22KB、几百行注释糊在一起，用户第一反应是
#: "你们把我配置改了"，而不是"哦有新开关"。
#:
#: 所以：**新加的配置，作者在新分节标题下面写一行 `# @new <日期>`**，同步只
#: 认这一批。历史分节一律不碰，用户自己抄不抄都不影响。
_NEW_MARK = re.compile(r"^#\s*@new\b", re.IGNORECASE)

#: 键值行（含被注释掉的）：`KEY=...` 或 `# KEY=...`
_KEY_LINE = re.compile(r"^\s*#?\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")

#: 追加块的表头。带日期方便回看"哪次同步进来的"。
_HEADER = "# ===== 以下配置项由 env_sync 于 {when} 追加（均为默认值，取消注释即可生效）====="


@dataclass
class Section:
    """`.env.example` 里的一节：标题 + 原始行 + 是否为增量分节。"""

    title: str
    lines: list[str] = field(default_factory=list)

    @property
    def keys(self) -> list[str]:
        found = []
        for line in self.lines:
            match = _KEY_LINE.match(line)
            if match:
                found.append(match.group(1))
        return found

    @property
    def is_new(self) -> bool:
        """这一节带没带 `# @new` 增量标记。"""
        return any(_NEW_MARK.match(line.strip()) for line in self.lines)


@dataclass
class SyncResult:
    """一次同步的结果，供日志与 CLI 展示。"""

    env_path: Path
    added_sections: list[str] = field(default_factory=list)
    added_keys: list[str] = field(default_factory=list)
    sensitive: list[str] = field(default_factory=list)
    backup: Path | None = None
    written: bool = False

    @property
    def changed(self) -> bool:
        return bool(self.added_sections)

    def summary(self) -> str:
        if not self.changed:
            return "配置已是最新（无需追加）"
        parts = ["追加 %d 个分节 / %d 个配置项"
                 % (len(self.added_sections), len(self.added_keys))]
        if self.sensitive:
            parts.append("%d 个敏感项需人工核对" % len(self.sensitive))
        if self.backup is not None:
            parts.append("原文件已备份为 %s" % self.backup.name)
        return "，".join(parts)


def parse_sections(text: str) -> list[Section]:
    """把模板切成"分节"。第一个分节之前的零散行归入"开头"节。"""
    sections: list[Section] = []
    current = Section(title="开头")
    for raw in text.splitlines():
        match = _SECTION.match(raw.strip())
        if match:
            sections.append(current)
            current = Section(title=match.group(1).strip())
            current.lines.append(raw)
            continue
        current.lines.append(raw)
    sections.append(current)
    return [item for item in sections if any(line.strip() for line in item.lines)]


def existing_keys(text: str) -> set[str]:
    """用户 `.env` 里**真正生效**的键（被 `#` 注释掉的不算）。

    只认未注释的行：`.env` 里 `# KEY=v` 表示"没启用"，同步时应当按缺失处理
    （模板里大量默认值就是这种形态，用户把它们注释着也说明没打算改）。
    但为了让"用户自己注释掉的键"不被反复追加，这里同时返回**出现过的键**，
    由调用方决定口径 —— 见 `read_env`。
    """
    keys: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _KEY_LINE.match(line)
        if match:
            keys.add(match.group(1))
    return keys


def mentioned_keys(text: str) -> set[str]:
    """`.env` 里出现过的键，**包括被注释的**。

    `.env` 里 `# WB_SHUTDOWN_GRACE=10` 通常是用户从旧模板抄进来的、暂时不启用。
    同步不应该因为"见过"就当成已配置，但也别反复追加同一段 —— 所以追加判断
    用 `existing_keys()`，去重用 `mentioned_keys()`。
    """
    keys: set[str] = set()
    for raw in text.splitlines():
        match = _KEY_LINE.match(raw)
        if match:
            keys.add(match.group(1))
    return keys


def read_env(path: Path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError):
        return ""


def is_sensitive(key: str) -> bool:
    return bool(_SENSITIVE.search(key))


def _commented(line: str) -> str:
    """把一行键值改成注释形式（已经注释的原样返回）。"""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return line
    return "# " + stripped


def _section_is_new(section: Section, user_env: str) -> bool:
    """这一节的键，用户 `.env` 里一个都没有生效 → 判定为"新分节"。"""
    keys = section.keys
    if not keys:
        return False
    live = existing_keys(user_env)
    return not any(key in live for key in keys)


def sync_env(env_path: Path, example_path: Path, *,
             dry_run: bool = False,
             when: str | None = None,
             only_new: bool = True) -> SyncResult:
    """把模板里用户缺失的**增量分节**追加到 `.env`（注释形式，不改任何行为）。

    `only_new=True`（默认）：只处理带 `# @new` 标记的分节 —— 也就是"这次版本
    真正新增的配置"。历史分节不碰，避免把用户 `.env` 灌成一份新模板。
    `only_new=False`：全量比对（`--env-diff --all` 那种诊断场景用）。
    """
    env_path = Path(env_path)
    example_path = Path(example_path)
    result = SyncResult(env_path=env_path)
    user_env = read_env(env_path)
    template = read_env(example_path)
    if not template:
        return result

    seen = mentioned_keys(user_env)
    stamp = when or _dt.datetime.now().strftime("%Y-%m-%d %H:%M")

    blocks: list[list[str]] = []
    for section in parse_sections(template):
        if only_new and not section.is_new:
            continue
        if not _section_is_new(section, user_env):
            continue
        if not section.keys:
            continue
        lines: list[str] = []
        keys: list[str] = []
        for raw in section.lines:
            match = _KEY_LINE.match(raw)
            if match is None:
                lines.append(raw)
                continue
            key = match.group(1)
            if key in seen:
                # 用户提到过（哪怕注释着）：不重复搬，写一行提示占位
                lines.append("# （%s 已在本文件中出现，未重复追加）" % key)
                continue
            if is_sensitive(key):
                result.sensitive.append(key)
                continue
            lines.append(_commented(raw))
            keys.append(key)
            seen.add(key)
        if not keys:
            continue
        blocks.append(lines)
        result.added_sections.append(section.title)
        result.added_keys.extend(keys)

    if not blocks:
        return result

    payload = ["", "", _HEADER.format(when=stamp)]
    for block in blocks:
        payload.append("")
        payload.extend(block)
    payload.append("")
    addition = "\n".join(payload)

    if dry_run:
        return result

    if env_path.exists():
        # 备份名带时间戳：多次同步不会把"最早那份"顶掉。固定名 .env.bak 只在
        # 第一次同步时写（那时它才是真正的原始文件），之后一律另存。
        stamp_name = ".bak-%s" % _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = env_path.with_name(env_path.name + stamp_name)
        legacy = env_path.with_name(env_path.name + ".bak")
        target = legacy if not legacy.exists() else backup
        try:
            shutil.copy2(env_path, target)
            result.backup = target
        except OSError:
            result.backup = None
        prefix = user_env if user_env.endswith("\n") or not user_env else user_env + "\n"
    else:
        prefix = ""

    temp = env_path.with_name(env_path.name + ".sync-tmp")
    try:
        temp.write_text(prefix + addition, encoding="utf-8")
        os.replace(temp, env_path)
        result.written = True
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
    return result


def load_into_environ(env_path: Path, *, override: bool = False) -> list[str]:
    """把 `.env` 里的键灌进 `os.environ`，返回实际写入的键名。

    客户端版（MiraiHub EXE）原来完全不读 `.env`：它只把一小撮常量塞进环境变量，
    其余全部走代码默认值 —— 于是"这版新增了哪些开关"对用户等于不存在。这里给
    客户端版一个统一入口：数据目录下的 `.env` 也会被读。

    `override=False`（默认）表示**不覆盖**已存在的环境变量：桌面壳在
    `configure_environment()` 里已经算好了数据库地址/端口/口令，这些必须赢。
    """
    applied: list[str] = []
    text = read_env(env_path)
    if not text:
        return applied
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        cleaned = value.strip()
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in "\"'":
            cleaned = cleaned[1:-1]
        if not override and key in os.environ:
            continue
        os.environ[key] = cleaned
        applied.append(key)
    return applied


def sync_best_effort(env_path: Path, example_path: Path, *,
                     logger=None, label: str = "env",
                     dry_run: bool = False) -> SyncResult | None:
    """同步失败绝不阻断启动：配置补齐只是便利，不是功能前提。"""
    try:
        result = sync_env(env_path, example_path, dry_run=dry_run)
    except Exception:  # noqa: BLE001 - 任何异常都只记一笔
        if logger is not None:
            logger.warning("%s 自动补齐失败（忽略，功能走代码默认值）", label,
                           exc_info=True)
        return None
    if logger is not None and result.changed and result.written:
        logger.info("%s 已追加新配置分节：%s（%s）", label,
                    "、".join(result.added_sections), result.summary())
        logger.info("%s 新增项全部是注释形式，取消行首 # 即可生效；"
                    "默认值已由代码兜住，不改也能正常跑", label)
        if result.sensitive:
            logger.warning("%s 以下敏感项模板有变化，请人工核对（未自动写入）：%s",
                           label, "、".join(sorted(set(result.sensitive))))
    return result
