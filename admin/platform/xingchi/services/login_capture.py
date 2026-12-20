"""星驰账号的「浏览器登录抓取」。

不自动注册、不碰 Turnstile：启动一个**独立 profile** 的 Edge/Chrome
（默认带 inprivate/incognito），把站点登录页交给用户手动登录；网关只
通过 CDP 读取登录后的 localStorage，拿到 auth_token/refresh_token 后
落库并建 API Key。

这与 batch-register 的区别：
* 账号来自用户真实登录，不是程序注册；
* 不提交注册表单、不处理 Turnstile；
* 浏览器窗口可见，用户随时可关；超时/关闭即失败，不产生半成品账号。
"""
from __future__ import annotations

import json
import logging
import random
import re
import shutil
import socket
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from admin.db import SessionLocal
from admin.models import Account
from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.core.cdp import CDPPage
from admin.platform.xingchi.services import accounts as xaccounts
from admin.platform.xingchi.services import browser as xbrowser

logger = logging.getLogger("admin.platform.xingchi.login_capture")

LOGIN_URL = "https://xingchiapi.com/login"
REGISTER_URL = "https://xingchiapi.com/register"
CAPTURE_TIMEOUT_S = 300.0
POLL_S = 1.0
_LOGIN_LOCK = threading.Lock()

#: 随机注册的邮箱/密码素材：只追求「像真人」，不追求不可预测。
#: 邮箱是纯小写拼音（姓+名），密码是「三字母首字 + 生日 8 位 + . 或 *」。
_SURNAMES = (
    "lin", "chen", "wang", "li", "zhang", "liu", "huang", "zhao", "wu", "zhou",
    "xu", "sun", "ma", "zhu", "hu", "guo", "he", "gao", "luo", "zheng",
    "liang", "xie", "song", "tang", "han", "feng", "deng", "cao", "peng", "zeng",
    "xiao", "tian", "dong", "yuan", "pan", "jiang", "cai", "yu", "du", "ye",
)
_GIVEN_NAMES = (
    "zhiyuan", "yuxin", "haoran", "xiaoyu", "jiayi", "mingze", "yutong",
    "zixuan", "jiaqi", "sihao", "xinyi", "yichen", "mengqi", "wenbo",
    "ruoxi", "zehao", "shuyi", "haowen", "yiran", "qianyu",
    "yifan", "zimo", "yuxuan", "haoxuan", "zhiqi", "yuexin", "shengqi",
    "jingyi", "haoyu", "xiaohan", "yitian", "zihao", "xinran", "yuhan",
    "muhan", "qingyu", "shuhan", "yuxi", "chenxi", "jiayin",
    "hao", "yu", "xin", "ning", "jing", "qi", "ran", "chen", "yi", "meng",
    "lan", "xuan", "yue", "fan", "tao", "lei", "na", "min", "hui", "jia",
)
#: 名的拼音首字母（双字名两个、单字名一个）。
_GIVEN_INITIALS = {
    "zhiyuan": "zy", "yuxin": "yx", "haoran": "hr", "xiaoyu": "xy",
    "jiayi": "jy", "mingze": "mz", "yutong": "yt", "zixuan": "zx",
    "jiaqi": "jq", "sihao": "sh", "xinyi": "xy", "yichen": "yc",
    "mengqi": "mq", "wenbo": "wb", "ruoxi": "rx", "zehao": "zh",
    "shuyi": "sy", "haowen": "hw", "yiran": "yr", "qianyu": "qy",
    "yifan": "yf", "zimo": "zm", "yuxuan": "yx", "haoxuan": "hx",
    "zhiqi": "zq", "yuexin": "yx", "shengqi": "sq", "jingyi": "jy",
    "haoyu": "hy", "xiaohan": "xh", "yitian": "yt", "zihao": "zh",
    "xinran": "xr", "yuhan": "yh", "muhan": "mh", "qingyu": "qy",
    "shuhan": "sh", "yuxi": "yx", "chenxi": "cx", "jiayin": "jy",
    "hao": "h", "yu": "y", "xin": "x", "ning": "n", "jing": "j",
    "qi": "q", "ran": "r", "chen": "c", "yi": "y", "meng": "m",
    "lan": "l", "xuan": "x", "yue": "y", "fan": "f", "tao": "t",
    "lei": "l", "na": "n", "min": "m", "hui": "h", "jia": "j",
}

#: 中国人常见的英文名/昵称（不属于“姓名拼音”那一类）。
_ENGLISH_NAMES = (
    "kevin", "sunny", "cindy", "leo", "andy", "angel", "lucky", "happy",
    "vivi", "kiki", "momo", "coco", "jojo", "jack", "tom", "lucy", "lily",
    "emma", "eric", "alex", "sam", "max", "tony", "jason", "nancy",
    "winnie", "peter", "david", "lisa", "anna", "ivy", "rose", "mark",
    "henry", "olivia",
)
#: 爱好/日常词：比纯姓名更像普通用户的邮箱前缀。
_WORDS = (
    "music", "travel", "photo", "movie", "book", "coffee", "tea", "sky",
    "ocean", "star", "moon", "cloud", "rain", "summer", "winter", "spring",
    "autumn", "game", "coder", "dream", "light", "wind", "snow", "fire",
    "flower", "forest", "river", "mountain", "sun", "cat", "dog", "panda",
    "lemon", "orange", "berry", "cherry", "maple", "willow", "pearl",
)
#: (域名, 权重)。163/QQ/126 为主；QQ/VIP 不做纯数字，避免撞真实 QQ 号。
_DOMAINS = (
    ("163.com", 29), ("qq.com", 22), ("126.com", 15), ("vip.qq.com", 8),
    ("foxmail.com", 7), ("sina.com", 6), ("outlook.com", 6),
    ("gmail.com", 5), ("yeah.net", 1), ("sohu.com", 1),
)
#: 只有这些域名允许 local part 带点；QQ/VIP/Gmail 等用下划线代替，避免别名歧义。
_DOT_DOMAINS = frozenset({"163.com", "126.com", "sina.com", "foxmail.com"})
_LUCKY = ("520", "1314", "666", "888", "123", "0000", "521", "1122")
_SYMBOLS = (".", "*", "!", "@", "_", "#")


_WATCH_PASSWORD_JS = """
(() => {
  window.__mh_pw = window.__mh_pw || '';
  const bind = () => document.querySelectorAll('input[type=password]').forEach(el => {
    if (el.__mhBound) return; el.__mhBound = true;
    el.addEventListener('input', () => { window.__mh_pw = el.value; });
    el.addEventListener('change', () => { window.__mh_pw = el.value; });
    if (el.form) el.form.addEventListener('submit', () => {
      try { sessionStorage.setItem('__mh_pw', window.__mh_pw || el.value); } catch (e) {}
    });
  });
  try { window.addEventListener('beforeunload', () => sessionStorage.setItem('__mh_pw', window.__mh_pw || '')); } catch (e) {}
  bind(); clearInterval(window.__mhTimer); window.__mhTimer = setInterval(bind, 500);
  return true;
})()
"""

_AUTOFILL_JS = """
(() => {
  const email = document.querySelector('input[type=email],input[name*=email i],input[name*=account i],input[placeholder*="邮箱"],input[placeholder*="邮件"]');
  const pw = document.querySelector('input[type=password]');
  const set = (el, val) => {
    if (!el || val === null) return false;
    const proto = el.constructor && el.constructor.prototype;
    const setter = proto && Object.getOwnPropertyDescriptor(proto, 'value') &&
                   Object.getOwnPropertyDescriptor(proto, 'value').set;
    if (setter) setter.call(el, val); else el.value = val;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
    return true;
  };
  const e = set(email, %(email)s);
  const p = set(pw, %(password)s);
  const buttons = [...document.querySelectorAll('button,[role=button],input[type=submit]')];
  const btn = buttons.find(b => /登录|登陆|sign\\s*in|log\\s*in/i.test((b.innerText || b.value || '')));
  if (email && pw && btn) btn.click();
  return {email: e, password: p, clicked: !!btn};
})()
"""

#: 注册页只预填，**不点提交**：Turnstile 必须由用户手动过。
#: 注册页通常有两个 password（密码 + 确认），全部填同一个值。
_REGISTER_FILL_JS = """
(() => {
  const email = document.querySelector('input[type=email],input[name*=email i],input[name*=account i],input[placeholder*="邮箱"],input[placeholder*="邮件"]');
  const passwords = [...document.querySelectorAll('input[type=password]')];
  const set = (el, val) => {
    if (!el || val === null) return false;
    const proto = el.constructor && el.constructor.prototype;
    const setter = proto && Object.getOwnPropertyDescriptor(proto, 'value') &&
                   Object.getOwnPropertyDescriptor(proto, 'value').set;
    if (setter) setter.call(el, val); else el.value = val;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
    return true;
  };
  const e = set(email, %(email)s);
  let filled = 0;
  for (const el of passwords) if (set(el, %(password)s)) filled += 1;
  return {email: e, passwords: filled};
})()
"""


def _number_suffix(rand: random.Random) -> str:
    """2~4 位数字尾巴：出生年 / 月日 / 随机数 / 常见幸运数，混着来。"""
    r = rand.random()
    if r < 0.40:
        return str(rand.randint(1985, 2005))
    if r < 0.65:
        return "%02d%02d" % (rand.randint(1, 12), rand.randint(1, 28))
    if r < 0.90:
        return str(rand.randint(10, 9999))
    return rand.choice(_LUCKY)


def _email_parts(rand: random.Random) -> tuple[str, str]:
    """生成 (local_part, domain)；local 必含字母，不生成纯数字。"""
    surname = rand.choice(_SURNAMES)
    given = rand.choice(_GIVEN_NAMES)
    initials = _GIVEN_INITIALS[given]
    r = rand.random()

    if r < 0.28:                     # 拼音姓名 + 数字
        if rand.random() < 0.6:
            local = surname + given + _number_suffix(rand)
        else:
            local = surname + "_" + given + _number_suffix(rand)
    elif r < 0.43:                   # 拼音首字母 + 数字
        letters = surname[0] + initials
        local = letters + ("" if rand.random() < 0.5 else "_") + _number_suffix(rand)
    elif r < 0.65:                   # 英文名/昵称 + 数字
        name = rand.choice(_ENGLISH_NAMES)
        local = name + ("" if rand.random() < 0.5 else "_") + _number_suffix(rand)
    elif r < 0.77:                   # 爱好/日常词 + 数字
        local = rand.choice(_WORDS) + _number_suffix(rand)
    elif r < 0.87:                   # 混合：拼音+英文 / 英文+拼音
        name = rand.choice(_ENGLISH_NAMES)
        if rand.random() < 0.5:
            local = surname + "." + name
        else:
            local = name + "_" + surname
    elif r < 0.95:                   # 单名/单姓 + 数字
        local = (given if rand.random() < 0.5 else surname) + _number_suffix(rand)
    else:                            # 小名 / 阿X
        local = ("xiao" if rand.random() < 0.6 else "a") + given + _number_suffix(rand)

    local = re.sub(r"[^a-z0-9._]", "", local.lower())
    local = re.sub(r"[._]{2,}", ".", local).strip("._")
    if not any(ch.isalpha() for ch in local):
        local = "u" + local
    if not any(ch.isdigit() for ch in local):
        local += str(rand.randint(10, 99))
    if len(local) < 6:
        local += str(rand.randint(10, 999))
    if len(local) > 20:
        local = local[:20].rstrip("._")

    domains = [item[0] for item in _DOMAINS]
    weights = [item[1] for item in _DOMAINS]
    domain = rand.choices(domains, weights=weights, k=1)[0]
    if domain not in _DOT_DOMAINS:
        # QQ/VIP/Gmail 等不允许或会被当别名：点号换下划线。
        local = local.replace(".", "_").strip("_")
    return local, domain


def _password(rand: random.Random) -> str:
    """人味密码：10 种模板，8~16 位，至少含大写/小写/数字，约 70% 带符号。"""
    surname = rand.choice(_SURNAMES)
    given = rand.choice(_GIVEN_NAMES)
    initials = _GIVEN_INITIALS[given]
    year = rand.randint(1985, 2005)
    yy = year % 100
    mm = rand.randint(1, 12)
    dd = rand.randint(1, 28)
    r = rand.random()

    if r < 0.25:
        body = "%s%04d%02d%02d" % (given.title(), year, mm, dd)
    elif r < 0.45:
        body = "%s%02d%02d%02d" % (initials.title(), yy, mm, dd)
    elif r < 0.60:
        body = "%s%02d%02d" % (given, mm, dd)
    elif r < 0.72:
        body = "%s%s" % (given.title(), rand.choice(_LUCKY))
    elif r < 0.82:
        body = "%s%04d" % (surname.title(), year)
    elif r < 0.90:
        body = "%s%s" % (initials.title(), "".join(
            str(rand.randint(0, 9)) for _ in range(rand.randint(6, 8))))
    elif r < 0.95:
        body = "%s%04d" % (rand.choice(_WORDS).title(), year)
    else:
        body = "%s%s%04d" % (given.title(), surname[0], year)

    if not any(ch.isupper() for ch in body):
        body = body[:1].upper() + body[1:]
    if not any(ch.islower() for ch in body):
        # 单字母首字母 + 全数字时不能整体 lower（会把唯一的大写弄丢）
        body += "a"
    if not any(ch.isdigit() for ch in body):
        body += str(rand.randint(10, 99))
    if rand.random() < 0.70:
        body += rand.choice(_SYMBOLS)
    if len(body) < 8:
        body += str(rand.randint(10, 999))
    if len(body) > 16:
        body = body[:16]
    return body


def generate_identity(rng: random.Random | None = None,
                      *, avoid: set[str] | None = None) -> tuple[str, str]:
    """生成一个像真人的星驰注册身份：`(邮箱, 密码)`。

    邮箱不再局限于“拼音姓名 @vip.qq.com”：姓名、缩写、英文名、爱好词、
    混合、小名等 7 类按权重生成，local part 必含字母（不做纯数字，避免撞
    真实 QQ 号），域名在 163/QQ/126/vip.qq/foxmail/sina/outlook/gmail 等
    之间分散。密码 10 种模板，8~16 位、至少大写+小写+数字，约 70% 带符号。

    `avoid` 是本地已存在的邮箱集合（小写）；命中就重试，避免自己撞自己。
    """
    rand = rng or random.Random()
    used = {str(item).strip().lower() for item in (avoid or ()) if str(item).strip()}
    email = ""
    for _ in range(50):
        local, domain = _email_parts(rand)
        candidate = "%s@%s" % (local, domain)
        if candidate not in used:
            email = candidate
            break
    if not email:
        local, domain = _email_parts(rand)
        local = (local[:15] + str(rand.randint(1000, 9999)))[:20]
        email = "%s@%s" % (local, domain)
    return email, _password(rand)


def _existing_emails() -> set[str]:
    """本地星驰账号邮箱（小写），用于注册身份去重；读失败就返回空集合。"""
    try:
        db = SessionLocal()
        try:
            rows = (db.query(Account.uid)
                    .filter(Account.platform == xaccounts.PLATFORM).all())
            return {str(uid).strip().lower() for (uid,) in rows if uid}
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - 去重失败不能挡注册
        logger.debug("读取本地星驰邮箱失败，跳过去重", exc_info=True)
        return set()



def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _storage(page) -> dict:
    try:
        value = page.evaluate(xbrowser._READ_STORAGE_JS)
        return value if isinstance(value, dict) else {}
    except Exception:  # noqa: BLE001 - 页面导航/关闭时下一轮再试
        return {}


def _normalize_email(value: object) -> str:
    """Compare account email addresses without case or surrounding whitespace."""
    return str(value or "").strip().casefold()


def _find_account_by_email(db, email: str):
    """Find a Xingchi row by its uid or stored email, case-insensitively."""
    normalized = _normalize_email(email)
    if not normalized:
        return None
    rows = (db.query(Account)
            .filter(Account.platform == xaccounts.PLATFORM).all())
    for acc in rows:
        info = xaccounts._load(acc)
        if any(_normalize_email(value) == normalized
               for value in (getattr(acc, "uid", ""), info.get("email"))):
            return acc
    return None


def _target_is_open(port: int, target_id: str) -> bool | None:
    """Return whether the CDP page still exists; None means the probe failed."""
    try:
        with urllib.request.urlopen(
                "http://127.0.0.1:%d/json/list" % port, timeout=1) as resp:
            targets = json.loads(resp.read().decode("utf-8", "replace") or "[]")
        if not isinstance(targets, list):
            return None
        return any(isinstance(target, dict) and
                   str(target.get("id") or "") == str(target_id)
                   for target in targets)
    except Exception:  # noqa: BLE001 - a transient CDP failure is not proof of closure
        return None


def _browser_closed(host, page) -> bool:
    """Detect an exited browser process or a user-closed capture tab."""
    proc = getattr(host, "_proc", None)
    if proc is not None:
        try:
            if proc.poll() is not None:
                return True
        except Exception:  # noqa: BLE001 - still try the target probe
            pass
    return _target_is_open(host.port, page.target_id) is False


def _close_blank_targets(port: int, keep: str) -> None:
    """关掉 Chrome 启动时那个 about:blank 窗口，只留登录窗口。

    pywebview 的 CDPPage 会新建一个 isolated BrowserContext + target，而
    浏览器启动时已经有一个空白窗口；不关就是用户看到的“两个窗口，一个没地址”。
    """
    try:
        with urllib.request.urlopen(
                "http://127.0.0.1:%d/json/list" % port, timeout=2) as resp:
            targets = json.loads(resp.read().decode("utf-8", "replace") or "[]")
        for t in targets if isinstance(targets, list) else []:
            if (isinstance(t, dict) and t.get("type") == "page"
                    and t.get("id") != keep
                    and (t.get("url") or "") in ("", "about:blank")):
                req = urllib.request.Request(
                    "http://127.0.0.1:%d/json/close/%s" % (port, t["id"]),
                    method="POST")
                urllib.request.urlopen(req, timeout=2).read()
    except Exception:  # noqa: BLE001 - 关不掉不影响登录
        logger.debug("关闭空白 CDP target 失败", exc_info=True)


class CaptureError(RuntimeError):
    """结构化的抓取失败：`code` 给机器，`message` 给人。

    仍然继承 `RuntimeError`，jobrunner 的失败路径不需要改；额外提供
    :meth:`payload` 让调用方拿到可序列化的错误，不用解析中文串。
    """

    def __init__(self, code: str, message: str = "") -> None:
        self.code = str(code or "capture_failed")
        self.message = str(message or "")
        super().__init__(self.message or self.code)

    def payload(self) -> dict:
        return {"ok": False,
                "error": {"code": self.code, "message": self.message}}


def parse_storage(state: object) -> dict:
    """把站点 localStorage 快照归一成入库字段。

    纯解析：不联网、不碰库、**不抛异常**。缺 `auth_token` 时返回
    `{"ok": False, "error": {"code", "message"}}`；`auth_user` 缺失、不是
    JSON、或 JSON 不是对象，都退化成空 user（邮箱留空，由调用方决定是否
    再走 `/auth/me` 补一次），不会因为一个坏字段整条抓取炸掉。
    """
    raw = state if isinstance(state, dict) else {}
    token = str(raw.get("auth_token") or "").strip()
    if not token:
        return {"ok": False,
                "error": {"code": "missing_auth_token",
                          "message": "浏览器里没有发现 auth_token"}}
    user: dict = {}
    raw_user = raw.get("auth_user")
    if isinstance(raw_user, dict):
        user = raw_user
    elif isinstance(raw_user, str) and raw_user.strip():
        try:
            parsed_user = json.loads(raw_user)
        except (TypeError, ValueError):
            parsed_user = {}
        user = parsed_user if isinstance(parsed_user, dict) else {}
    return {
        "ok": True,
        "access_token": token,
        "refresh_token": str(raw.get("refresh_token") or "").strip(),
        "email": str(user.get("email") or "").strip(),
        "balance": user.get("balance"),
        "user": user,
    }


def build_record(parsed: dict, *, email: str, password: str = "",
                 key_info: dict | None = None) -> dict:
    """把 :func:`parse_storage` 的结果归一成 `xaccounts.upsert()` 的入库记录。

    `email` 由调用方给（重新登录时是本地已有账号的 uid），**不用**站点返回
    的值，避免一次抓取把 token 挂到别的号下面。缺字段不抛错：refresh 为空
    就写 None，key 信息没有就不加那几个键。
    """
    record = {
        "email": str(email or "").strip(),
        "refresh_token": str(parsed.get("refresh_token") or "") or None,
        "access_token": str(parsed.get("access_token") or ""),
        "balance": parsed.get("balance"),
        "status": "active",
    }
    if password:
        record["password"] = password
    if key_info:
        record.update({
            "key": key_info.get("key"),
            "key_id": key_info.get("id"),
            "group": (key_info.get("group") or {}).get("name"),
            "group_id": key_info.get("group_id"),
        })
    return record


def public_result(*, email: str, created: bool, key_info: dict | None = None,
                  key_error: str = "", reward: dict | None = None) -> dict:
    """对外的任务结果：**绝不**包含 token / 密码原文，只有可展示的摘要。"""
    reward = reward or {}
    return {
        "email": email,
        "created": created,
        "key_created": bool(key_info),
        "error": key_error,
        "reward": {k: reward.get(k) for k in
                   ("ok", "checkin", "amount", "balance", "queued", "error")},
    }


def capture(job=None, *, email_hint: str = "", account_id: int | None = None,
            mode: str = "login", password_hint: str = "") -> dict:
    """打开独立浏览器，等待用户登录/注册，抓取并落库。

    `mode="login"`：登录页。`account_id` 存在时是“重新登录”，自动填本地
    邮箱/密码，用户只需过 CF。
    `mode="register"`：注册页。自动生成人味邮箱/密码并预填，**不自动提交**；
    用户点注册、手动过 Turnstile，成功后抓 token/key 并落库。
    `job` 是 jobrunner.Job（可选）；只用于进度，不参与凭据处理。
    返回摘要，不返回 token/密文。
    """
    mode = str(mode or "login").strip().lower()
    if mode not in ("login", "register"):
        raise ValueError("mode 只能是 login 或 register")
    if mode == "register" and account_id is not None:
        raise ValueError("随机注册不接受 account_id")
    if not _LOGIN_LOCK.acquire(blocking=False):
        raise RuntimeError("已有浏览器登录抓取在进行中，请先完成或关闭那个窗口")
    profile = ""
    host = None
    page = None
    try:
        stored_email, stored_password = "", ""
        existing_key = ""
        selected_email = ""
        selected_uid = ""
        if account_id is not None:
            db = SessionLocal()
            try:
                acc = db.get(Account, int(account_id))
                if acc is None:
                    raise ValueError("指定的星驰账号不存在")
                if acc.platform != xaccounts.PLATFORM:
                    raise ValueError("指定账号不属于星驰平台")
                info = xaccounts._load(acc)
                stored_email = str(info.get("email") or acc.uid or "").strip()
                selected_email = stored_email
                selected_uid = str(acc.uid or "").strip()
                if not _normalize_email(selected_email):
                    raise ValueError("指定星驰账号没有可用邮箱")
                if not selected_uid:
                    raise ValueError("指定星驰账号没有可用于更新的账号标识")
                stored_password = str(info.get("password") or "")
                existing_key = str(info.get("key") or "").strip()
            finally:
                db.close()
        if mode == "register":
            auto_email, auto_password = generate_identity(
                avoid=_existing_emails() if not email_hint else set())
            email_hint = email_hint or auto_email
            stored_password = str(password_hint or auto_password)
        else:
            email_hint = stored_email or email_hint
        # VPS / 容器部署的硬边界：登录抓取与单号随机注册都是「人在浏览器窗口里
        # 手动点登录/注册并过 Turnstile」。没有可见桌面时，BrowserHost 会起一个
        # Xvfb 把窗口藏在虚拟屏里 —— 用户看不到，任务白等 5 分钟才超时。这里先
        # 判能力再建临时目录，直接给出可执行的替代路径（导入账号 / 批量注册）。
        if not xbrowser.find_browser():
            raise CaptureError(
                "browser_unavailable",
                "服务器上未找到 Chromium / Chrome，无法打开登录窗口。"
                "VPS / 容器部署请安装 chromium 与 xvfb（或设置 XINGCHI_BROWSER），"
                "也可以在本机浏览器登录星驰后，把凭据 JSON 导入「添加账号 → 导入账号」")
        if not xbrowser.has_visible_desktop():
            raise CaptureError(
                "desktop_required",
                "当前是没有可见桌面的 Linux 服务端（VPS / 容器常见），"
                "人工浏览器登录窗口无法操作。请在本机浏览器登录星驰后，"
                "把凭据 JSON 导入「添加账号 → 导入账号」；批量自动注册可用「批量注册」")
        # Keep profile creation inside the lock's cleanup scope: mkdtemp and all
        # later setup steps may fail before the browser is fully initialized.
        profile = tempfile.mkdtemp(prefix="miraihub-login-")
        if job is not None:
            job.set_phase("启动独立浏览器")
            job.beat("正在打开%s页" % ("注册" if mode == "register" else "登录"))
        host = xbrowser.BrowserHost(port=_free_port(), profile_dir=profile,
                                    private=True)
        host.ensure()
        page = CDPPage(host.port)
        _close_blank_targets(host.port, page.target_id)
        page.navigate(REGISTER_URL if mode == "register" else LOGIN_URL)
        try:
            page.evaluate(_WATCH_PASSWORD_JS)
        except Exception:  # noqa: BLE001
            pass
        if job is not None:
            job.set_phase("等待浏览器注册" if mode == "register" else "等待浏览器登录")
            job.beat(
                "已填好邮箱/密码，请在浏览器里点注册并手动过 CF；完成后会自动抓取"
                if mode == "register" else
                "请在打开的浏览器里登录星驰；完成后会自动抓取")

        deadline = time.time() + CAPTURE_TIMEOUT_S
        state: dict = {}
        captured_password = stored_password
        autofilled = False
        while time.time() < deadline:
            if _browser_closed(host, page):
                raise RuntimeError("浏览器窗口已关闭，登录抓取已取消")
            state = _storage(page)
            if state.get("auth_token"):
                break
            if not autofilled and (email_hint or stored_password):
                try:
                    if mode == "register":
                        filled = page.evaluate(_REGISTER_FILL_JS % {
                            "email": json.dumps(email_hint or None),
                            "password": json.dumps(stored_password or None)})
                    else:
                        filled = page.evaluate(_AUTOFILL_JS % {
                            "email": json.dumps(email_hint or None),
                            "password": json.dumps(stored_password or None)})
                    autofilled = bool(isinstance(filled, dict) and
                                      (filled.get("email") or
                                       filled.get("password") or filled.get("passwords")))
                except Exception:  # noqa: BLE001 - 页面还没加载完
                    pass
            try:
                pw = page.evaluate(
                    "window.__mh_pw || sessionStorage.getItem('__mh_pw') || ''")
                if isinstance(pw, str) and pw:
                    captured_password = pw
            except Exception:  # noqa: BLE001
                pass
            if job is not None:
                remaining = int(deadline - time.time())
                job.beat("等待%s（剩余 %d 秒）" % (
                    "注册" if mode == "register" else "登录", max(0, remaining)))
            time.sleep(POLL_S)
        # 纯解析（见 `parse_storage`）：缺 token 不抛 KeyError，而是回结构化
        # 错误；这里只负责把 code/message 翻译成用户能读的失败。
        parsed = parse_storage(state)
        if not parsed["ok"]:
            failure = parsed["error"]
            raise CaptureError(failure["code"], "等待%s超时（5 分钟）：%s" % (
                "注册" if mode == "register" else "登录", failure["message"]))
        token = parsed["access_token"]

        user: dict = parsed.get("user") or {}
        email = str(parsed.get("email") or "")
        if not email:
            # 少数登录页只写 token，不写 auth_user；用 access token 反查一次。
            try:
                st, me = pg._req("/api/v1/auth/me?timezone=Asia%2FShanghai", token=token)
                if st == 200 and me.get("code") == 0:
                    d = me.get("data") or {}
                    user = d
                    email = str(d.get("email") or "").strip()
            except Exception:  # noqa: BLE001 - 只是补邮箱，失败走下面明确报错
                pass
        if not email:
            # `email_hint` is only a form prefill, never proof of the identity
            # associated with the captured bearer token. Do not attach a token
            # to a caller-supplied UID when both auth_user and /auth/me failed.
            raise CaptureError("email_unresolved", "%s成功但无法从登录态确认邮箱；账号未写入" % (
                "注册" if mode == "register" else "登录"))

        # A caller-selected account is an explicit re-login target. Verify the
        # captured identity before any key creation or account mutation.
        target_email = email
        if account_id is not None:
            if _normalize_email(email) != _normalize_email(selected_email):
                raise CaptureError(
                    "email_mismatch",
                    "登录邮箱与指定的星驰账号不匹配，未更改账号或创建 API Key")
            target_email = selected_uid
        else:
            # A capture may target an account already in the pool even when no
            # account_id was supplied. Preserve its uid and key during upsert.
            db = SessionLocal()
            try:
                target_acc = _find_account_by_email(db, email)
                if target_acc is not None:
                    target_email = str(target_acc.uid or "").strip()
                    if not target_email:
                        raise RuntimeError("已存在的星驰账号没有账号标识，拒绝重复创建")
                    target_info = xaccounts._load(target_acc)
                    existing_key = str(target_info.get("key") or "").strip()
            finally:
                db.close()

        # `/auth/me` 可能补过邮箱和余额，用它覆盖一次解析结果再入库。
        parsed = dict(parsed, email=email, user=user,
                      balance=(user or {}).get("balance"))
        refresh = str(parsed.get("refresh_token") or "")

        if job is not None:
            job.set_phase("创建 API Key")
            job.beat("%s成功，正在为 %s 建 key" % (
                "注册" if mode == "register" else "登录", email))
        key_info: dict = {}
        key_error = ""
        if not existing_key:
            try:
                key_info = pg._create_key(token, name="miraihub-login", group_id=3)
            except Exception as exc:  # noqa: BLE001 - 账号仍落库，后续可补 key
                key_error = "建 key 失败：%s" % type(exc).__name__
                logger.warning("登录抓取建 key 失败 error=%s", type(exc).__name__)
        record = build_record(parsed, email=target_email,
                              password=captured_password, key_info=key_info)
        db = SessionLocal()
        try:
            acc, created = xaccounts.upsert(db, record)
            if account_id is not None and not created:
                try:
                    xaccounts.reactivate(db, acc)
                except Exception as exc:  # noqa: BLE001 - 凭据已落库，状态恢复失败只记录
                    logger.warning("登录抓取后恢复账号 active 失败 id=%s error=%s",
                                   account_id, type(exc).__name__)
            has_key = bool(str(xaccounts._load(acc).get("key") or "").strip())
            # 注册/登录成功后立刻检查签到（并顺手把转盘/盲盒丢后台）。
            #
            # 这一步曾经缺失，直接后果是「新注册的号余额一直是 0」：注册路径
            # 不走 `provision_fast`，只建 key 不签到，于是账号有 key 但没额度。
            #
            # 纪律：奖励失败**绝不影响账号落库**（凭据比 300 额度重要得多），
            # 所以单独兜一层异常，只把摘要塞进 job 明细。
            reward: dict = {}
            try:
                from admin.platform.xingchi.services import rewards as xrewards

                reward = xrewards.after_login(
                    acc.id, access_token=token, refresh_token=refresh,
                    trigger="register" if mode == "register" else "login")
            except Exception as exc:  # noqa: BLE001 - 奖励失败不能回滚账号
                reward = {"ok": False, "checkin": "skipped", "amount": 0,
                          "error": "检查奖励失败：%s" % type(exc).__name__}
                logger.warning("登录抓取后检查奖励失败 id=%s：%s",
                               getattr(acc, "id", "?"), type(exc).__name__)
            if job is not None:
                job.add_item({"email": email, "state": "ok" if has_key else "error",
                              "created": created, "key": "created" if key_info else "",
                              "checkin": reward.get("checkin", ""),
                              "amount": reward.get("amount", 0),
                              "reward_error": (reward.get("error") or "")[:120],
                              "error": key_error})
            return public_result(email=email, created=created,
                                 key_info=key_info, key_error=key_error,
                                 reward=reward)
        finally:
            db.close()
    finally:
        try:
            try:
                if page is not None:
                    page.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                if host is not None:
                    host.shutdown()
            except Exception:  # noqa: BLE001
                pass
            if profile:
                shutil.rmtree(profile, ignore_errors=True)
        finally:
            _LOGIN_LOCK.release()
