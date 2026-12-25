"""从 Marvis 上游同步模型展示文案与别名到本地覆盖层。

上游没有 `/v1/models`（见 `core/client.py::list_models`），但
`POST /v3/marvis_get_config` 的 `marvis_client_config` 组会下发
`model_show_desc`。本脚本把这份文案落盘到
`core/catalog_overlay.json`，由 `core/endpoints.py` 启动时读取，
这样上游更新「省心组合」描述时不用再手改代码。

槽位 id 不由本脚本猜：真正发往上游的仍然是 `hy4-flash` 等槽位名
（腾讯云 2026-12-24 公告：Hy4.1 flash 的 API model id 仍是 `hy4-flash`）。

用法：
    python scripts/sync_marvis_model_catalog.py
    python scripts/sync_marvis_model_catalog.py --json
    python scripts/sync_marvis_model_catalog.py --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from admin import config  # noqa: F401  —— 触发 .env 加载
from admin.platform.marvis.core import endpoints
from admin.upstream_http import platform_opener

OVERLAY_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "admin", "platform", "marvis", "core", "catalog_overlay.json",
)

#: 上游展示名 → 本地槽位。上游只换显示文案、不改 API id，所以这张表是
#: 唯一需要人工维护的映射；新增文案在 `--dry-run` 里会被明确标成未匹配。
#: 顺序很重要：长的（带 external / 4.1）先匹配，避免 `hy4` 抢先命中。
DISPLAY_PATTERNS = [
    (r"hy4\.1[\s\-_]*flash[\s\-_]*external", "hy4-flash"),
    (r"hy4\.1[\s\-_]*flash", "hy4-flash"),
    (r"hy4[\s\-_]*flash", "hy4-flash"),
    (r"hy4[\s\-_]*preview", "hy4-preview"),
    (r"\bhy4\b", "hy4"),
    (r"deepseek[\s\-_]*v4\.1[\s\-_]*flash[\s\-_]*external", "deepseek-v4.1-flash-external"),
    (r"deepseek[\s\-_]*v4\.1[\s\-_]*flash", "main-auto"),
    (r"deepseek[\s\-_]*v4[\s\-_]*flash", "hy3-preview-agent"),
]

DISPLAY_TO_SLOT = {
    "hy4.1 flash": "hy4-flash",
    "hy4.1-flash": "hy4-flash",
    "hy4 flash": "hy4-flash",
    "hy4-flash": "hy4-flash",
    "hy4 preview": "hy4-preview",
    "hy4-preview": "hy4-preview",
    "hy4": "hy4",
    "deepseek v4.1 flash": "main-auto",
    "deepseek-v4.1-flash": "main-auto",
    "hy4-1-flash": "hy4-flash",
    "hy4.1-flash-external": "hy4-flash",
    "hy4-1-flash-external": "hy4-flash",
    "deepseek v4.1 flash external": "deepseek-v4.1-flash-external",
    "deepseek-v4.1-flash-external": "deepseek-v4.1-flash-external",
    "deepseek v4 flash": "hy3-preview-agent",
    "deepseek-v4-flash": "hy3-preview-agent",
}


def _pick_account():
    import pymysql

    conn = pymysql.connect(
        host=os.getenv("ADMIN_DB_HOST", "127.0.0.1"),
        port=int(os.getenv("ADMIN_DB_PORT", "3306")),
        user=os.getenv("ADMIN_DB_USER", "root"),
        password=os.getenv("ADMIN_DB_PASSWORD", "root"),
        database=os.getenv("ADMIN_DB_NAME", "mirai_admin"),
        charset="utf8mb4",
    )
    try:
        cur = conn.cursor(pymysql.cursors.DictCursor)
        cur.execute("""
            SELECT id, auth_json FROM accounts
             WHERE platform='marvis' AND status='active'
             ORDER BY COALESCE(last_used_at,'1970-01-01') DESC, id ASC
             LIMIT 1
        """)
        row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        raise RuntimeError("没有 active 的 marvis 账号，无法同步目录")
    return int(row["id"]), json.loads(row["auth_json"] or "{}")


def _fetch_config(account_id: int, cred: dict) -> dict:
    """与客户端 `postWithSignature` 同口径打 `/v3/marvis_get_config`。"""
    import urllib.request

    raw = json.dumps({"group_id": "marvis_client_config"},
                     separators=(",", ":"))
    ts = str(int(time.time() * 1000))
    nonce = str(1000 + __import__("random").randint(0, 8999))
    acct = {
        "guid": cred.get("guid") or "",
        "access_token": cred.get("access_token") or "",
        "openid": cred.get("openid") or "",
    }
    headers = {
        "Content-Type": "application/json",
        "Ual-Access-Businessid": endpoints.BUSINESS_ID,
        "Ual-Access-Timestamp": ts,
        "Ual-Access-Nonce": nonce,
        "Ual-Access-Signature": endpoints.ual_signature(raw, ts, nonce),
        "Ual-Access-Guid": acct["guid"],
        "Ual-Access-Requestid": acct["guid"] + "-" + ts,
        "Ual-Access-Login-Type": "6",
        "marvis-req-plat-id": "0",
        "marvis-req-is-intel-cpu": "0",
    }
    if acct["access_token"]:
        headers["Ual-Access-Access-Token"] = acct["access_token"]
    if acct["openid"]:
        headers["Ual-Access-Openid"] = acct["openid"]
    req = urllib.request.Request(
        endpoints.base_of("cn") + "/v3/marvis_get_config",
        data=raw.encode("utf-8"), method="POST", headers=headers)
    with platform_opener(endpoints.PLATFORM).open(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("ret") != 0:
        raise RuntimeError(f"marvis_get_config 返回 ret={data.get('ret')}: {data.get('msg')}")
    return data


def _build_overlay(upstream: dict) -> dict:
    import re

    items = {item["key"]: item.get("value") for item in upstream.get("items", [])}
    desc_raw = items.get("model_show_desc")
    if isinstance(desc_raw, str):
        desc = json.loads(desc_raw)
    elif isinstance(desc_raw, dict):
        desc = desc_raw
    else:
        raise RuntimeError("marvis_client_config 里没有 model_show_desc")

    aliases: dict[str, str] = {}
    display_overrides: dict[str, str] = {}
    unmatched: list[str] = []
    for field in ("subtitle", "hover_subtitle", "disclosure", "disclosure_demo"):
        text = str(desc.get(field) or "")
        for token in re.split(r"[、,，/|+]+", text):
            for pattern, slot in DISPLAY_PATTERNS:
                m = re.search(pattern, token, re.I)
                if not m or slot not in endpoints.DISPLAY_BY_SLOT:
                    continue
                matched = m.group(0).strip()
                aliases[matched.lower()] = slot
                aliases[re.sub(r"[\s]+", "-", matched).lower()] = slot
                if slot == "hy4-flash" and "4.1" in matched:
                    display_overrides[slot] = "Hy4.1 flash（%s 槽位）" % slot
                break
            else:
                clean = token.strip()
                # 纯宣传句不算模型名，只有「看起来像英文模型 id」才报未匹配
                if re.search(r"[a-z]\d", clean, re.I) and not re.search(
                        r"[\u4e00-\u9fff]", clean):
                    unmatched.append(clean)
    # 显式补上常见客户端写法（含 `-external` 等非展示名）
    for alias, slot in DISPLAY_TO_SLOT.items():
        if slot in endpoints.DISPLAY_BY_SLOT:
            aliases.setdefault(alias.lower(), slot)
            if "hy4.1" in alias and slot == "hy4-flash":
                display_overrides.setdefault(slot, "Hy4.1 flash（%s 槽位）" % slot)
    # `hy4` 既是上游槽位名，又是 2026-12-18 新增的混元模型名；不要把
    # 槽位名塞进 MODEL_ALIASES 抢在 ALIAS_BY_INDEX 之前，否则旧数字下标
    # "4" 会从 hunyuan-turbos-vision 错位到 hy4（见 ALIAS_BY_INDEX 注释）。
    for slot, name in endpoints.DISPLAY_BY_SLOT.items():
        if slot.lower() == name.lower():
            aliases.pop(name.lower(), None)
    return {
        "source": endpoints.base_of("cn") + "/v3/marvis_get_config",
        "group_id": "marvis_client_config",
        "key": "model_show_desc",
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "display_overrides": display_overrides,
        "aliases": aliases,
        "unmatched": sorted(set(unmatched)),
        "upstream": desc,
    }


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
    p = argparse.ArgumentParser(description="同步 Marvis 上游模型展示文案")
    p.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    p.add_argument("--json", action="store_true", help="JSON 输出")
    args = p.parse_args()

    account_id, cred = _pick_account()
    upstream = _fetch_config(account_id, cred)
    overlay = _build_overlay(upstream)
    if not args.dry_run:
        with open(OVERLAY_PATH, "w", encoding="utf-8") as fh:
            json.dump(overlay, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    if args.json:
        print(json.dumps(overlay, ensure_ascii=False, indent=2))
    else:
        print(f"账号 #{account_id} | upstream model_show_desc:")
        print(" ", overlay["upstream"].get("subtitle"))
        print("aliases:", overlay["aliases"])
        if overlay["unmatched"]:
            print("未匹配文案（需要补 DISPLAY_TO_SLOT）:", overlay["unmatched"])
        print("已写入" if not args.dry_run else "dry-run", OVERLAY_PATH)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
