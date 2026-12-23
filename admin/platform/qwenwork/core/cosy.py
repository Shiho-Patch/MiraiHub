"""千问办公 COSY 请求签名（与 Qoder 同一套算法栈，常量与身份 JSON 全不同）。

## 算法五步（recon §4.1）

    1. tempKey  = hex(random16)[:16]                     # 16 个 ASCII 字节，不是二进制
    2. cosyKey  = base64(RSA_PKCS1v15(tempKey))          # 服务端公钥 RSA-1024
    3. info     = base64(AES-128-CBC(identityJSON))      # key = iv = tempKey，手工 PKCS#7
    4. payload  = base64(JSON({cosyVersion, ideVersion:"", info, requestId, version:"v1"}))
    5. sig      = md5(payload \\n cosyKey \\n date \\n bodyEnc \\n pathSig)
       Authorization: Bearer COSY.<payload>.<sig>

## 与 Qoder 的四处差异（照抄错一处就只报 `Signature invalid`）

| 项 | 千问办公 | 说明 |
|---|---|---|
| `cosy-version` | `1.1.71` | payload 里的 `cosyVersion` 必须与头**同值** |
| `cosy-clienttype` | `6` | Qoder 是 `5` |
| `cosy-machinetype` | `5` **硬编码** | Qoder 是登录态下发的值 |
| 身份 JSON | `data_policy_agreed / organization_id / organization_tags / security_oauth_token / uid` | 键集合与 Qoder 完全不同，这是最容易搞错的地方 |

另外：千问**不发** `cosy-machinetoken` / `cosy-machinehostname`（Qoder 发）。

## 两个必踩的坑

* **身份 JSON 键必须字母序**：服务端参考实现是 Go 的 `json.Marshal(map)`，会排序；
  Python 默认按插入序 → AES 密文不同 → 只报签名错，极难自查。
  这里用 `sort_keys=True` 而不是手写顺序，键集合改动时不会悄悄错序。
* **AES 必须关闭自动补位**：这里手工 PKCS#7，若再让库补一次就多一个 block。
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sys
import threading
import time
import uuid
from urllib.parse import urlparse

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# ---------------------------------------------------------------------------
# 常量（recon §4.2 / §4.3 / §4.6）
# ---------------------------------------------------------------------------
#: COSY 协议版本。升级时**必须**同步 payload 里的 `cosyVersion`
COSY_VERSION = "1.1.71"
#: 客户端类型（6 = 办公客户端形态）
CLIENT_TYPE = "6"
#: 机器类型：千问是硬编码 5，不来自登录态
MACHINE_TYPE = "5"
#: 数据策略：同意（与 Qoder 的 disagree 相反）
DATA_POLICY = "agree"
#: 身份 JSON 里的 `data_policy_agreed`
DATA_POLICY_AGREED = True
LOGIN_VERSION = "v2"
#: 场景位：`qwork`（Qoder 是 assistant）
SCENE = "qwork"
#: 业务产品位：`qoder_work`（Qoder 是 cli）
BUSINESS_PRODUCT = "qoder_work"
BUSINESS_TYPE = "agent"
USER_AGENT = "qoderwork/1.1.0"

#: 官方 1.4.0 客户端的版本头（recon §4.3）。这组头不是必需的，
#: 但它是版本门/灰度最先卡的地方 —— 不发等于主动放弃灰度名额。
QW_VERSION = "1.4.0"
QW_RELEASE_VERSION = "1.4.0-26102705"
#: 必须与 release 里 `-` 之后那段成对，单独改一个会被判「客户端被改过」
QW_BUILD = "26102705"
QW_CHANNEL = "stable"

#: 服务端公钥（RSA-1024，PKCS#1 v1.5，千问与 Qoder 同一把）。
#: 公开材料：只用来加密一次性 AES 密钥，不是机密。
SERVER_PUBKEY_PEM = b"""-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDA8iMH5c02LilrsERw9t6Pv5Nc
4k6Pz1EaDicBMpdpxKduSZu5OANqUq8er4GM95omAGIOPOh+Nx0spthYA2BqGz+l
6HRkPJ7S236FZz73In/KVuLnwI8JJ2CbuJap8kvheCCZpmAWpb/cPx/3Vr/J6I17
XcW+ML9FoCI6AOvOzwIDAQAB
-----END PUBLIC KEY-----"""

#: `Encode=1` 用的自定义字母表（与标准 base64 逐字符对应）与补位符
STD_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
CUSTOM_ALPHABET = "_doRTgHZBKcGVjlvpC,@aFSx#DPuNJme&i*MzLOEn)sUrthbf%Y^w.(kIQyXqWA!"
CUSTOM_PAD = "$"

_TRANSLATE = str.maketrans(STD_ALPHABET + "=", CUSTOM_ALPHABET + CUSTOM_PAD)

#: 公钥对象缓存（`load_pem_public_key` 每次约 30µs，热路径上没必要重复解析）。
_KEY_LOCK = threading.Lock()
_PUBLIC_KEY = None


def _public_key():
    """懒加载公钥。不在 import 期做 —— 平台装配时不得有额外开销。"""
    global _PUBLIC_KEY
    if _PUBLIC_KEY is None:
        with _KEY_LOCK:
            if _PUBLIC_KEY is None:
                _PUBLIC_KEY = serialization.load_pem_public_key(SERVER_PUBKEY_PEM)
    return _PUBLIC_KEY


# ---------------------------------------------------------------------------
# 原语
# ---------------------------------------------------------------------------
def _pkcs7(data: bytes, block: int = 16) -> bytes:
    """手工 PKCS#7。**必须关闭库的自动补位**，否则密文多一个 block。"""
    pad = block - (len(data) % block)
    return data + bytes([pad]) * pad


def _aes128_cbc_b64(key16: str, plaintext: bytes) -> str:
    """AES-128-CBC，key 同时作 IV（上游既有做法），手工 PKCS#7。"""
    if len(key16) != 16:
        raise ValueError("AES 密钥必须是 16 字符")
    key = key16.encode("ascii")
    cipher = Cipher(algorithms.AES(key), modes.CBC(key))
    encryptor = cipher.encryptor()
    body = _pkcs7(plaintext)
    return base64.b64encode(
        encryptor.update(body) + encryptor.finalize()).decode("ascii")


def _rsa_encrypt_b64(temp_key: str) -> str:
    """RSA PKCS#1 v1.5 加密一次性 AES 密钥。

    `cryptography` 的 PKCS1v15 内部会填非零随机 PS —— 手工实现填固定
    PS 会让 RSA 退化成确定性加密，那是可被指纹化的特征。
    """
    encrypted = _public_key().encrypt(temp_key.encode("ascii"),
                                      padding.PKCS1v15())
    return base64.b64encode(encrypted).decode("ascii")


def cosy_encode(plain: str) -> str:
    """`Encode=1` 的自定义 base64：标准 base64 → 三段重排 → 换表。

    发到线上的请求体就是这段字符串（`Content-Type: application/json`
    但内容不是 JSON），**签名里的 body 也是它** —— 顺序必须先编码再签名。

    三段重排的边界：`a = len//3`，输出 = `尾段 + 中段 + 首段`
    （余数留在中段），顺序不能变。
    """
    standard = base64.b64encode(plain.encode("utf-8")).decode("ascii")
    length = len(standard)
    if length == 0:
        return ""
    third = length // 3
    rearranged = standard[length - third:] + standard[third:length - third] \
        + standard[:third]
    return rearranged.translate(_TRANSLATE)


def encode_body(payload: bytes) -> bytes:
    """请求体编码（字节版，给 HTTP 层直接用）。

    结果**纯 ASCII 且与标准 base64 等长**，所以 `Content-Length = len(bytes)`
    可以直接用。
    """
    return cosy_encode(payload.decode("utf-8")).encode("ascii")


def signature_path(url: str) -> str:
    """参与签名的路径：去掉 `/algo` 前缀、**不含 query**。

    上游按同一规则校验；写错只回 `Signature invalid`，从错误里看不出是路径问题。
    """
    path = urlparse(url).path
    return path[len("/algo"):] if path.startswith("/algo") else path


def machine_os() -> str:
    """`cosy-machineos`：上游只认 `{arch}_{platform}` 两段形态。

    Windows 上是 `x86_64_win32`（不是 `windows`）—— 这个字面量照官方抓包。
    """
    arch = "aarch64" if sys.maxsize <= 2 ** 32 else "x86_64"
    platform = sys.platform if sys.platform in ("win32", "darwin") else "linux"
    return "%s_%s" % (arch, platform)


def machine_platform() -> str:
    """`X-QwenWork-Platform` 的取值（win / mac / linux）。"""
    return {"win32": "win", "darwin": "mac"}.get(sys.platform, "linux")


def machine_arch() -> str:
    """`X-QwenWork-Arch` 的取值。官方只发 x64 安装包，所以固定 x64。"""
    return "x64"


def identity_json(uid: str, token: str) -> str:
    """COSY 身份 JSON（**键字母序**，紧凑分隔符）。

    键集合与 Qoder 完全不同（见模块 docstring 的对照表）。`organization_id` /
    `organization_tags` 实测可为空串（未取 org 信息也能出流），这里就发空串，
    不要凭空编一个 org id。
    """
    body = {
        "data_policy_agreed": DATA_POLICY_AGREED,
        "organization_id": "",
        "organization_tags": "",
        "security_oauth_token": token,
        "uid": uid,
    }
    # sort_keys 而不是手写顺序：键集合将来变了也不会悄悄错序。
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def payload_b64(info: str, *, request_id: str) -> str:
    """第 4 步的 payload。

    键顺序照参考实现（服务端按 JSON 语义读，顺序不影响校验，但保持一致
    才能做逐字节对拍）。
    """
    obj = {
        "cosyVersion": COSY_VERSION,
        "ideVersion": "",
        "info": info,
        "requestId": request_id,
        "version": "v1",
    }
    return base64.b64encode(
        json.dumps(obj, separators=(",", ":")).encode()).decode("ascii")


def traceparent() -> str:
    """OpenTelemetry 形态的 traceparent（`00-<32hex>-<16hex>-01`）。

    官方抓包里每条请求都有；上游不校验，但缺了它这条请求在灰度样本里
    不像客户端发的。
    """
    return "00-%s-%s-01" % (secrets.token_hex(16), secrets.token_hex(8))


# ---------------------------------------------------------------------------
# 主函数
# ---------------------------------------------------------------------------
def build_auth_headers(url: str, *, uid: str, token: str, machine_id: str = "",
                       body: bytes | None = None) -> dict:
    """构造一次 `/algo/*` 请求的全部头（含签名与 `X-QwenWork-*`）。

    `body` 必须是**已编码**的请求体（`encode_body` 之后），因为签名覆盖它。
    GET 类请求传 `None`（参与签名的是空串）。
    """
    if not uid:
        raise ValueError("缺少 uid，无法签名（uid 来自 account-context）")
    if not token:
        raise ValueError("缺少 token，无法签名")

    # 一次性 AES 密钥：16 个 ASCII 字符
    temp_key = secrets.token_hex(16)[:16]
    info = _aes128_cbc_b64(temp_key, identity_json(uid, token).encode("utf-8"))
    cosy_key = _rsa_encrypt_b64(temp_key)

    request_id = str(uuid.uuid4())
    date = str(int(time.time()))
    payload = payload_b64(info, request_id=request_id)

    body_bytes = body or b""
    sig_path = signature_path(url)

    md5 = hashlib.md5()
    md5.update(payload.encode("ascii"))
    md5.update(b"\n")
    md5.update(cosy_key.encode("ascii"))
    md5.update(b"\n")
    md5.update(date.encode("ascii"))
    md5.update(b"\n")
    md5.update(body_bytes)
    md5.update(b"\n")
    md5.update(sig_path.encode("ascii"))

    return {
        "cosy-data-policy": DATA_POLICY,
        "content-type": "application/json",
        "cosy-clienttype": CLIENT_TYPE,
        "cosy-date": date,
        "cosy-user": uid,
        "cosy-key": cosy_key,
        "cache-control": "no-cache",
        "accept": "text/event-stream",
        "authorization": "Bearer COSY.%s.%s" % (payload, md5.hexdigest()),
        "cosy-version": COSY_VERSION,
        "cosy-machineid": machine_id,
        "cosy-machinetype": MACHINE_TYPE,
        "cosy-machineos": machine_os(),
        "x-request-id": request_id,
        "traceparent": traceparent(),
        "login-version": LOGIN_VERSION,
        "user-agent": USER_AGENT,
        "cosy-scene": SCENE,
        "cosy-business-product": BUSINESS_PRODUCT,
        "cosy-business-type": BUSINESS_TYPE,
        "X-QwenWork-Version": QW_VERSION,
        "X-QwenWork-Release-Version": QW_RELEASE_VERSION,
        "X-QwenWork-Build": QW_BUILD,
        "X-QwenWork-Platform": machine_platform(),
        "X-QwenWork-Arch": machine_arch(),
        "X-QwenWork-Channel": QW_CHANNEL,
        # 刻意**不发** cosy-machinetoken / cosy-machinehostname：
        # 千问这条链路没有设备令牌组件，带上反而像伪造的 Qoder 客户端。
        # 也刻意**不发** X-QwenWork-App-Mode：它来自运行时配置，没有字面量依据。
    }


def model_headers(*, uid: str, token: str, machine_id: str = "") -> dict:
    """模型目录的头：签名覆盖**空 body**，接受 JSON 而不是事件流。"""
    from . import endpoints as ep

    url = ep.model_list_url()
    headers = build_auth_headers(url, uid=uid, token=token,
                                machine_id=machine_id, body=b"")
    headers["accept"] = "application/json"
    return headers
