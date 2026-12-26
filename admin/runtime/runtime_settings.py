"""运行配置：把常用 .env 项搬进后台「设置」面板，运行时可改。

桌面 exe / Android apk 打包后没有可编辑的 .env —— 这类部署只能靠
后台动态调整。所有覆盖值存 SystemSetting（key 前缀 ``runtime:``），
启动时与保存后立即应用到 settings 单例上。

全部即时生效：中间件与文档开关都在请求路径上实时读取（2026-10-24 起），
保存当下即套用，无需重启。

环境变量是默认值来源；面板保存覆盖值，清掉覆盖即回落 .env。
请求正文采集例外：仅本次运行生效，每次启动关闭，不持久化。
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from sqlalchemy.orm import Session

from admin.config import settings
from admin.models import SystemSetting

_logger = logging.getLogger(__name__)

PREFIX = "runtime:"

#: bool / int / float / str
@dataclass(frozen=True)
class Field:
    attr: str
    label: str
    group: str
    kind: str
    desc: str = ""
    minimum: float | None = None
    maximum: float | None = None
    step: float = 1
    restart: bool = False   # True = 需要重启才真正生效（值已持久化）

    def placeholder(self) -> str:
        return f"{self.minimum}~{self.maximum}" if self.minimum is not None else ""


G_GATE = "网关与超时"
G_POOL = "并发与账号池"
G_COOL = "冷却与退避"
G_AUTH = "登录与安全"
G_ANTH = "Anthropic /v1/messages"
G_KEEP = "保活与封号复核"
G_LOG = "记录与上游标识"
G_LIFE = "定时任务与关停"
G_MARVIS = "Marvis QIMEI 与本地纯签"
G_RETRY = "重试与 Retry-After"
G_MASK = "脱敏（可逆占位符）"
ENV_FIELDS = {
    "QIMEI_PYTHON_GENERATOR_CONFIG": "",
    "QIMEI_PYTHON_GENERATOR_ENABLED": "1",
    "QIMEI_GEN_INPROCESS": "1",
    "QIMEI_GEN_URL": "",
    "QIMEI_GEN_TIMEOUT": "30",
    "MARVIS_QIMEI_APP_KEY": "0WIN06Y06DKV1IUQ",
    "MARVIS_USKEY_BACKEND": "local",
}

CATALOG: list[Field] = [
    Field("MARVIS_QIMEI_APP_KEY", "QIMEI 应用标识 app_key", G_MARVIS, "str",
          "默认使用已验证的 Marvis 应用标识，保存后下一次生成立即使用"),
    Field("QIMEI_PYTHON_GENERATOR_CONFIG", "生成器 JSON 配置文件", G_MARVIS, "str",
          "可填写本机绝对路径；桌面版自动提供可编辑的默认文件，保存后立即读取"),
    Field("QIMEI_PYTHON_GENERATOR_ENABLED", "启用 Python 生成器", G_MARVIS, "bool"),
    Field("QIMEI_GEN_INPROCESS", "进程内 Python 生成", G_MARVIS, "bool"),
    Field("QIMEI_GEN_URL", "外部 QIMEI 服务（可选）", G_MARVIS, "str", "留空使用本地 Python"),
    Field("QIMEI_GEN_TIMEOUT", "QIMEI 生成超时（秒）", G_MARVIS, "float", "", 5, 125),
    Field("MARVIS_USKEY_BACKEND", "签名后端", G_MARVIS, "str", "local = 本地纯签；remote / dll / mint 为显式兼容选项"),
    # ---- 网关与超时 ----
    Field("GATEWAY_REQUEST_TIMEOUT", "网关总时限（秒）", G_GATE, "float", "单个请求的端到端硬上限", 1, None, 1),
    Field("GATEWAY_WAIT_TIMEOUT", "排队等待上限（秒）", G_GATE, "float", "进池前的最长排队等待", 0, None, 1),
    Field("MAX_ROTATE", "单请求最多换号次数", G_GATE, "int", "transport 类失败每个号要等满流静默超时，调大线性拉长最坏等待", 1, None),
    Field("MAX_TOTAL_ATTEMPTS", "单请求总尝试上限", G_GATE, "int", "含所有账号与重试的总预算", 1, None),
    Field("STREAM_CONNECT_TIMEOUT", "上游连接超时（秒）", G_GATE, "float", "连不上就快速换号", 1, None, 0.5),
    Field("STREAM_IDLE_TIMEOUT", "流式静默超时（秒）", G_GATE, "float", "两次数据之间的最大间隔", 10, None, 5),
    Field("STREAM_WRITE_TIMEOUT", "上传写入超时（秒）", G_GATE, "float", "发送 prompt 的写超时", 10, None, 5),
    Field("STREAM_POOL_TIMEOUT", "连接池等待（秒）", G_GATE, "float", "池饱和时快速失败交给退避", 5, None, 1),
    # ---- 并发与账号池 ----
    Field("MAX_IN_FLIGHT", "单账号并发上限", G_POOL, "int", "0 = 不限；把并发摊到整个池子", 0, None),
    Field("STICKY_ENABLED", "会话粘性路由", G_POOL, "bool", "同一会话固定同一账号：上游前缀缓存命中更高、多轮更省"),
    Field("STICKY_TTL_SECONDS", "会话绑定空闲 TTL（秒）", G_POOL, "int", "滚动续期，空闲即释放", 60, None, 60),
    Field("GATEWAY_MAX_CONCURRENT", "每 Key 并发上限", G_POOL, "int", "0 = 不限", 0, None),
    Field("GATEWAY_RATE_PER_MINUTE", "每 Key 每分钟请求数", G_POOL, "int", "0 = 不限", 0, None, 10),
    Field("UPSTREAM_START_INTERVAL_MS", "同账号请求起步间隔（ms）", G_POOL, "int", "账号级启动节流，拟人化", 0, None, 25),
    Field("JOIN_MAX_CONCURRENT", "/join 全局并发", G_POOL, "int",
          "同时在途的公开注册请求上限；占满才排队，排队结束仍满则 503", 1, None),
    Field("JOIN_MAX_PER_CLIENT", "/join 单 IP 并发", G_POOL, "int",
          "单个客户端最多占几个名额；调小可让恶意客户端最多卡住自己", 1, None),
    Field("JOIN_ADMIT_WAIT", "/join 排队等待（秒）", G_POOL, "float",
          "名额满时先等这么久再决定 503；0 = 立刻拒绝（旧行为）", 0, 60, 1),
    Field("JOIN_UPSTREAM_WAIT", "上游登录闸门等待（秒）", G_POOL, "float",
          "上游登录闸门（8）满时的排队时长；0 = 立刻 503", 0, 60, 1),
    # ---- 冷却与退避 ----
    Field("SOFT_RATE_SECONDS", "软限流冷却基数（秒）", G_COOL, "int", "429/6000-6008 类；连续触发指数退避", 30, None, 30),
    Field("REQUEST_RATE_SECONDS", "请求速率限流冷却（秒）", G_COOL, "int", "code 14003 专用：瞬时抖动别放大成停摆", 5, None, 5),
    Field("BREAKER_THRESHOLD", "连续失败熔断阈值（次）", G_COOL, "int", "", 2, None),
    Field("SESSION_DEAD_THRESHOLD", "12153 判死阈值（次）", G_COOL, "int", "达到该次数才永久禁用，防上游抖动误杀", 1, None),
    Field("MODEL_BLOCK_SECONDS", "模型不存在负缓存（秒）", G_COOL, "int", "code 11102：换模型/换号才有意义", 600, None, 60),
    # ---- 登录与安全 ----
    Field("LOGIN_MAX_ATTEMPTS", "登录失败锁定阈值（次）", G_AUTH, "int", "(IP,用户名) 维度", 3, None),
    Field("LOGIN_IP_MAX_ATTEMPTS", "同 IP 全局阈值（次）", G_AUTH, "int", "0 = 自动取主维度 ×3", 0, None),
    Field("LOGIN_WINDOW_SECONDS", "计数窗口（秒）", G_AUTH, "int", "", 60, None, 60),
    Field("LOGIN_LOCK_SECONDS", "锁定时长（秒）", G_AUTH, "int", "", 60, None, 60),
    Field("TRUSTED_PROXY_IPS", "可信代理 IP 列表", G_AUTH, "str", "逗号分隔；仅这些直连对端的 X-Real-IP/XFF 被采信"),
    Field("ENABLE_DOCS", "开放 API 文档", G_AUTH, "bool", "/docs /openapi.json；安全审计建议保持关闭"),
    # 发码预算（admin/sms_budget.py）。四层互不牵连，只惩罚触发者 ——
    # 旧实现是全局变量，一个人卡住就把整站封停。
    Field("SMS_MOBILE_INTERVAL", "同号码发码间隔（秒）", G_AUTH, "int",
          "同一手机号两次发码的最小间隔；上游要求，别设太小", 0, None, 10),
    Field("SMS_MAX_PER_HOUR", "同 IP 每小时发码", G_AUTH, "int",
          "单个客户端每小时最多发码次数；0 = 不限", 0, None, 1),
    Field("SMS_GLOBAL_PER_MINUTE", "短信出口速率（次/分）", G_AUTH, "int",
          "全站发码令牌桶；桶空只减速不封停", 1, None, 5),
    Field("SMS_DEGRADED_PER_MINUTE", "上游报错后降速（次/分）", G_AUTH, "int",
          "连续 3 次上游报错时临时降到这个速率", 1, None, 1),
    Field("SMS_FAIL_COOLDOWN", "发码失败冷却（秒）", G_AUTH, "float",
          "频率/限制类失败冷却该号码的时长，不牵连同站其他人", 0, None, 10),
    Field("SMS_CAPTCHA_COOLDOWN", "图形验证码冷却（秒）", G_AUTH, "float",
          "要求过图形验证码时冷却该号码的时长", 0, None, 30),
    Field("SMS_DEGRADE_SECONDS", "降速持续（秒）", G_AUTH, "float",
          "降速多久后自动恢复满速", 0, None, 10),
    # ---- Anthropic ----
    Field("ANTHROPIC_DESENSITIZE", "harness 脱敏", G_ANTH, "bool", "关闭后 Claude Code 的合规声明词大概率被上游整条拒绝"),
    Field("ANTHROPIC_NO_COMPACT", "只脱敏不压缩", G_ANTH, "bool", "保留 system 原文，误拦风险略高"),
    Field("ANTHROPIC_MODEL_OPUS", "opus 档映射模型", G_ANTH, "str"),
    Field("ANTHROPIC_MODEL_SONNET", "sonnet 档映射模型", G_ANTH, "str"),
    Field("ANTHROPIC_MODEL_HAIKU", "haiku 档映射模型", G_ANTH, "str"),
    # ---- 保活与复核 ----
    Field("KEEPALIVE_ENABLED", "token 保活", G_KEEP, "bool"),
    Field("KEEPALIVE_ACCOUNT_GAP", "保活账号间隔（秒）", G_KEEP, "float", "批量保活拟人化间隔", 0, None, 0.1),
    Field("KEEPALIVE_ROTATE_MIN_HOURS", "轮换最小间隔（小时）", G_KEEP, "float",
          "两次真正轮换 refreshToken 之间的最小间隔；中间的轮次只探活。"
          "0 = 每轮都轮换（旧行为，每号每天 6 次）", 0, None, 1),
    Field("KEEPALIVE_SPREAD_MINUTES", "保活摊开窗口（分钟）", G_KEEP, "int",
          "各号落在窗口内自己的偏移上，不再按 id 顺序连成一条突发。0 = 关闭。"
          "窗口是在调度线程里真等的，别设成几小时（会拖住同轮其它任务）", 0, 240, 5),
    Field("KEEPALIVE_SPREAD_MIN_GAP_SECONDS", "摊开最小间距（秒）", G_KEEP, "int",
          "同批两个号之间的最小间隔，0 = 只做随机", 0, 3600, 5),
    Field("JAR_PROBE_MIN_HOURS", "jar 探活最小间隔（小时）", G_KEEP, "float",
          "多久让登录 cookie 自动跑一遍授权链：既验证还能不能自动重登，"
          "也把滚动后的会话 cookie 回存。0 = 每轮都探", 0, None, 1),
    Field("JAR_PROBE_SPREAD_MINUTES", "jar 探活摊开窗口（分钟）", G_KEEP, "int",
          "jar 重登任务同样按账号摊开。0 = 关闭", 0, 240, 5),
    Field("BAN_RECHECK_ENABLED", "封号自动复核", G_KEEP, "bool", "定时真调模型探测，通过即自动解封"),
    Field("BAN_RECHECK_MIN_INTERVAL", "复核最小间隔（秒）", G_KEEP, "int", "退避基数", 300, None, 60),
    Field("BAN_RECHECK_MAX_INTERVAL", "复核退避封顶（秒）", G_KEEP, "int", "", 1800, None, 60),
    # ---- 记录与上游 ----
    Field("LOG_REQUEST_PAYLOAD", "记录请求载荷", G_LOG, "bool", "仅本次运行生效，重启自动关闭"),
    Field("PAYLOAD_MAX_MB", "载荷截断上限（MB）", G_LOG, "int", "", 1, None),
    Field("COST_PER_TOKEN", "无回传时的积分系数", G_LOG, "float", "每千 token 积分", 0, None, 0.001),
    Field("UPSTREAM_CLIENT_NAME", "上游 client 列产品名", G_LOG, "str", "通过 X-IDE-Name 识别客户端"),
    Field("UPSTREAM_CLIENT_HEADER", "自定义客户端 IP 头", G_LOG, "str", "留空不发送（官方客户端不带 IP 头；填写会暴露代理特征，仅排障用）"),
    # ---- 定时任务与关停 ----
    #
    # 这五项原来只能改 .env；打包后没有 .env 的部署（EXE/APK）根本调不了。
    # 全部标 restart=True：它们决定"进程怎么起、怎么退"，改动只在新一代进程里
    # 生效 —— 前端会显示「需重启」，不会让人误以为保存了就已经变了。
    Field("SCHEDULER_INPROC", "定时任务进程内开关", G_LIFE, "str",
          "auto = 有独立调度进程就让位，没有就自己跑；0 = 对话专用（永远不跑定时任务）；"
          "1 = 强制进程内跑。独立调度：python -m admin.scheduler_service",
          restart=True),
    Field("SHUTDOWN_DRAIN_TIMEOUT", "关停等在途归零上限（秒）", G_LIFE, "float",
          "关闭时等请求/后台任务收尾的上限，0 = 不限时。卡住的多半是没还租约的线程，"
          "等太久只会让「关闭」变「等半天」；超时会打印未释放的租约明细",
          0, 600, 1, restart=True),
    Field("SHUTDOWN_GRACE", "关停等连接关闭上限（秒）", G_LIFE, "int",
          "uvicorn 等旧连接自己断开的上限，0 = 不等。占着 keep-alive 不撒手的客户端"
          "会让进程停在「pid 还在、端口不听」的中间态",
          0, 300, 1, restart=True),
    Field("STOP_WATCHDOG", "停止排空兜底（秒）", G_LIFE, "float",
          "受理停止后这么久还不归零就强制收尾，0 = 永远等。没有它，一条卡死的长连接"
          "能让人只能在控制台干等",
          0, 3600, 1, restart=True),
    Field("DRAIN_PROGRESS", "排空进度日志间隔（秒）", G_LIFE, "float",
          "排空期间每隔多久打一行「还剩几个请求」；0 = 不打印",
          0, 300, 1),
    # ---- 重试与 Retry-After（admin/networking/retry_rules.py + retry_cap.py）----
    Field("RETRY_AFTER_CAP", "回给客户端的 Retry-After 上限（秒）", G_RETRY, "int",
          "额度耗尽时上游会说「等几小时」，客户端会照单全收直接挂起。"
          "网关内部本就换号了，客户端不需要知道那么久。0 = 不截断（旧行为）",
          0, 3600, 5),
    Field("RETRY_COUNT", "原地重试次数（-1 = 各平台内置）", G_RETRY, "int",
          "「原地」= 同一个账号再问一遍；换号次数由号池预算单独管。"
          "-1 表示沿用各平台自己的 MAX_ATTEMPTS，不改线上行为",
          -1, 10, 1),
    Field("RETRY_CODES", "值得原地重试的状态码", G_RETRY, "str",
          "如 429,500-599。留空 = 各平台内置判断；填了就只重试列出的码"
          "（不在列表里的仍可换号，换号是另一回事）"),
    Field("RETRY_PASS_CODES", "直接交给客户端的状态码", G_RETRY, "str",
          "这些失败不原地重试也不换号：再问一遍、换个号都改不了「请求本身被拒」"),
    # ---- 脱敏（可逆占位符，admin/networking/masking.py）----
    Field("MASK_ENABLED", "启用可逆占位符遮罩", G_MASK, "bool",
          "把请求里的真实密钥/邮箱/证件号换成 {{KIND_xxx}} 占位符发给上游，"
          "响应回来再还原。**默认关**：开启后请求体会被改写"),
    Field("MASK_KINDS", "遮罩分类", G_MASK, "str",
          "逗号分隔；留空 = 全部（API_KEY, PRIVATE_KEY, JWT, EMAIL, "
          "ID_CARD, BANK_CARD, PHONE）。填了未知分类只是不生效，不报错"),
    Field("MASK_WORDS", "自定义敏感词", G_MASK, "str",
          "整词精确替换（不区分大小写），逗号或换行分隔"),
    Field("MASK_ALLOW", "永不遮罩的白名单", G_MASK, "str",
          "这些字面量原样保留。适合测试用的假 key —— 遮了反而看不出问题"),
    Field("MASK_ON_FAIL", "遮罩失败策略", G_MASK, "str",
          "block = 拦下请求并回 503（默认，防止值泄漏）；"
          "pass = 原样发出（尽力而为）"),
]

BY_ATTR = {f.attr: f for f in CATALOG}

for _attr, _fallback in ENV_FIELDS.items():
    _raw = os.environ.get(_attr) or _fallback
    _kind = BY_ATTR[_attr].kind
    setattr(settings, _attr, _raw in ("1", "true", "True") if _kind == "bool"
            else float(_raw) if _kind == "float" else _raw)


def _set_value(attr, value):
    setattr(settings, attr, value)
    if attr in ENV_FIELDS:
        os.environ[attr] = ("1" if value else "0") if isinstance(value, bool) else str(value or "")

# 模块导入即快照 .env 默认值（此时还没套任何覆盖）。
_ENV_DEFAULTS: dict[str, object] = {f.attr: getattr(settings, f.attr, None) for f in CATALOG}


def _coerce(field: Field, raw: str):
    """字符串覆盖值 → 目标类型；越界/类型错误抛 ValueError（中文消息）。"""
    text = (raw or "").strip()
    if field.kind == "bool":
        if text in ("1", "true", "True", "on", "yes", "开"):
            return True
        if text in ("0", "false", "False", "off", "no", "关"):
            return False
        raise ValueError("布尔值请填 1/0")
    if field.kind == "int":
        value = int(float(text)) if text else 0
    elif field.kind == "float":
        value = float(text) if text else 0.0
    else:
        if field.attr == "MARVIS_USKEY_BACKEND" and text not in ("local", "mint", "remote", "dll"):
            raise ValueError("请选择 local / mint / remote / dll")
        if field.attr == "MARVIS_QIMEI_APP_KEY" and (not text.isascii() or not 1 <= len(text) <= 32):
            raise ValueError("app_key 应为 1 到 32 位 ASCII 字符")
        if field.attr in ("RETRY_CODES", "RETRY_PASS_CODES"):
            # 保存时就拒掉写错的状态码，而不是等到第一次失败才发现配置没生效。
            from admin.networking.retry_rules import parse_codes
            try:
                parse_codes(text)
            except ValueError as exc:
                raise ValueError(str(exc)) from None
        if field.attr == "MASK_ON_FAIL" and text not in ("block", "pass"):
            raise ValueError("请选择 block / pass")
        return text
    if field.minimum is not None and value < field.minimum:
        raise ValueError(f"不能小于 {field.minimum:g}")
    if field.maximum is not None and value > field.maximum:
        raise ValueError(f"不能大于 {field.maximum:g}")
    return value


def tuning(attr: str, default=None):
    """读一项「可运行时调整」的参数：面板覆盖 → .env → 代码默认值。

    这几项（关停节奏、调度开关）原来散在各处的 `os.getenv`，改一次要重启 +
    手改 `.env`；打包成 EXE/APK 的部署更是连 `.env` 都没有。统一走这里之后，
    后台「设置 → 运行配置」保存的值能被真正的执行方读到。

    **不缓存**：`apply_overrides()` 保存后立即 setattr，下一次读就是新值。
    读不到（模块没装 / 单例被替换）时安静回退 `default` —— 调参读不到不能
    反过来把停服流程搞崩。
    """
    try:
        value = getattr(settings, attr, None)
    except Exception:  # noqa: BLE001
        return default
    return default if value is None else value


def override_of(attr: str):
    """面板是否**显式覆盖**了这一项：返回 (是否覆盖, 当前值)。

    有些参数（比如 `SHUTDOWN_GRACE`）在进程构造阶段就被写进别的对象里了，
    之后只能靠"面板到底有没有人改过"来决定要不要把它重新塞进去 ——
    没改过就不该盖掉命令行传进来的值。
    """
    if attr not in BY_ATTR:
        return False, None
    try:
        value = getattr(settings, attr, None)
    except Exception:  # noqa: BLE001
        return False, None
    return value != _ENV_DEFAULTS.get(attr), value


def apply_overrides(db: Session) -> int:
    """把 DB 里的覆盖值套到 settings 单例上；坏值跳过并记日志。返回套用数。"""
    rows = db.query(SystemSetting).filter(SystemSetting.key.like(PREFIX + "%")).all()
    applied = 0
    for row in rows:
        attr = row.key[len(PREFIX):]
        if attr == "LOG_REQUEST_PAYLOAD":
            continue  # Never restore a previous process's diagnostic capture.
        field = BY_ATTR.get(attr)
        if field is None:
            continue
        try:
            _set_value(attr, _coerce(field, row.value))
            applied += 1
        except (ValueError, TypeError) as exc:
            _logger.warning("运行配置 %s=%r 非法已忽略：%s", attr, row.value, exc)
    return applied


def snapshot() -> list[dict]:
    """当前目录 + 生效值 + 默认值 + 是否覆盖，供面板渲染。"""
    return [{
        "attr": f.attr, "label": f.label, "group": f.group, "kind": f.kind,
        "desc": f.desc, "min": f.minimum, "max": f.maximum, "step": f.step,
        "restart": f.restart,
        "value": getattr(settings, f.attr, None),
        "default": _ENV_DEFAULTS.get(f.attr),
        "overridden": getattr(settings, f.attr, None) != _ENV_DEFAULTS.get(f.attr),
    } for f in CATALOG]


def save(db: Session, updates: dict) -> dict:
    """保存一批覆盖值。value 为 None/空串 = 清除覆盖回落 .env 默认。"""
    changed, reverted, errors = [], [], {}
    for attr, raw in (updates or {}).items():
        field = BY_ATTR.get(attr)
        if field is None:
            errors[attr] = "未知配置项"
            continue
        key = PREFIX + attr
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            if db.query(SystemSetting).filter(SystemSetting.key == key).first():
                db.query(SystemSetting).filter(SystemSetting.key == key).delete()
            _set_value(attr, _ENV_DEFAULTS[attr])
            if attr == "LOG_REQUEST_PAYLOAD":
                from admin.request_payload import configure
                configure(None)
            reverted.append(attr)
            continue
        try:
            value = _coerce(field, str(raw))
        except (ValueError, TypeError) as exc:
            errors[attr] = str(exc)
            continue
        if attr == "LOG_REQUEST_PAYLOAD":
            db.query(SystemSetting).filter(SystemSetting.key == key).delete()
            setattr(settings, attr, value)
            from admin.request_payload import configure
            configure(None)
            changed.append(attr)
            continue
        row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
        if row is None:
            db.add(SystemSetting(key=key, value=str(value)))
        else:
            row.value = str(value)
        _set_value(attr, value)
        changed.append(attr)
    db.commit()
    apply_overrides(db)
    return {"changed": changed, "reverted": reverted, "errors": errors}
