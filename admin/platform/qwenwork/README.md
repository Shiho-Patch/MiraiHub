# 千问办公（QwenWork）平台包

上游协议细节见 [`docs/qwenwork-upstream-recon.md`](../../../docs/qwenwork-upstream-recon.md)（侦察来源：`dumate2api` v2.4.0 / MIT，2026-12-23）。本文件只讲**本包怎么用、坑在哪**。

## 拓扑：两台主机，不可互换

| 主机 | 用途 |
|---|---|
| `https://gateway.qwenwork.cn` | **数据面**：设备流、token 刷新、`account-context`、模型目录、对话（`/algo/*`）、搜索 |
| `https://qwenwork.cn` | **站点面**：积分钱包 `/user/wallets`、ACP 会话 |

把钱包请求打到网关域、或把对话打到站点域，都是 404/401 —— 这两台**不是同一套路由**。

## 加号：三条授权链路（2026-12-23 重新实测，证据见 [`docs/qwenwork-auth-live.md`](../../../docs/qwenwork-auth-live.md)）

| 链路 | 端点 | 现状 |
|---|---|---|
| **手机号登录（浏览器接力）** | `POST /api/qwenwork/auth/browser/start` → `GET …/browser/poll?auth_id=` | **控制台唯一入口**（显示名「手机号登录」）：本机弹官方登录页，用户在窗口里填手机号 + 验证码，短信由官方页面自己发，网关自动抓凭证入库 |
| 手机号登录（服务端直连，仅 API） | `POST /api/qwenwork/auth/phone/send` → `POST …/phone/verify` | 协议与官网 1:1 齐备；上游建登录事务要浏览器风控令牌（阿里 umid/wua），当前回 `invalid QR login request`。**失败返 HTTP 4xx**（不再 200+ok:false 被前端当成功） |
| 设备授权（官方页） | `POST /api/qwenwork/auth/start` → `GET …/poll?auth_id=` | 上游对任何 query 回 `400 INVALID_DEVICE_FLOW`；`start` 会带 `degraded=true` + 上游原话 |

```bash
# 主路径：起登录窗口 → 用户在窗口里手机号登录 → 轮询入库
curl -X POST http://127.0.0.1:<ADMIN_PORT>/api/qwenwork/auth/browser/start \
  -H "Authorization: Bearer <ADMIN_TOKEN>"
curl "http://127.0.0.1:<ADMIN_PORT>/api/qwenwork/auth/browser/poll?auth_id=<AUTH_ID>" \
  -H "Authorization: Bearer <ADMIN_TOKEN>"
# → {"status":"done","account_id":12,"renewable":false}
```

`renewable` 的含义：`true` 是走了「同一浏览器里的设备授权收口」，有 `refresh_token` 可自动续期；`false` 是只拿到网页会话 JWT（上游当前只给这个），过期需重登。

> 2026-12-23 晚：此前 `auth_flows` 同时声明了直连 `send/verify`，控制台多出一个「手机号登录」表单，点发送拿到 `200 {"ok":false}` 仍显示「已发送 + 倒计时」——短信其实没发。已把入口收成浏览器接力一条（`authorizeLabelKey=add.method.phone`），直连失败一律 4xx。

实现要点：`client_id=e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb`、`redirect_uri=qwenwork-cn://`、PKCE `S256`、轮询 1s；登录事务/发码/提交的字段名照官网 bundle（`purpose=qr_login`、`transaction_id`、`country_code`、`phone_number`、`token`、`agreement_accepted`）。

## 签名：与 Qoder 同一套 COSY，但常量完全不同

| 项 | 千问办公 | Qoder |
|---|---|---|
| `cosy-version` | `1.1.71` | `1.1.38` |
| `cosy-clienttype` | `6` | `5` |
| `cosy-scene` | `qwork` | `assistant` |
| `cosy-business-product` | `qoder_work` | `cli` |
| 身份 JSON 键 | `data_policy_agreed, organization_id, organization_tags, security_oauth_token, uid` | 9 字段版 |
| UA | `qoderwork/1.1.0` | `undici` |

共用：同一把 RSA-1024 公钥、同一张自定义 base64 表（三段重排 + `=`→`$`）、`pathSig` 一律去 `/algo` 且不含 query。
**`pathSig` 必须逐端点各自写** —— 拿对话路径去签模型表，上游只回 `Signature invalid`，然后静默回落到静态模型表。

## 对话请求体的四条硬约束

1. **`business` 块必带**（`product=qoder_work`、`version` 用 COSY 版本）：缺了无论签名对不对都 `503 Model catalog unavailable`。
2. **`system` 必须留在 `messages` 里**：上游只认 messages 里的 system 角色，顶层 `system` 字段不读 —— 摘出去等于系统提示词全丢。
3. **`tools` 只留 function**：混进 `namespace` / `web_search` 是**整轮 400**，不是丢弃该工具。
4. **`max_tokens` 落在 [1, 131072]**：网关下限 16384、上限 131072 由协议层夹取；131073 起 400。

模型键要**三处同发**：`model_config.key`、`chat_context.extra.modelConfig.key`、请求头 `x-model-key` / `x-model-source` / `x-internal-model-key`（只放 body 时上游仍按 `auto` 走）。

## 流式：三层信封 + 自己补收尾

```
HTTP 200 ──▶ data: {"body":"<内层串>","statusCodeValue":200} ──▶ 剥 1~6 层 ──▶ OpenAI chunk
```

- 上游**不发** `data: [DONE]`（用 `event:finish` + 统计帧收尾），收尾帧由本网关补。
- 正文 `choices[0].delta.content`、思维链 `.delta.reasoning_content`（推理先到、正文后到）、工具 `.delta.tool_calls[]`（按 `index` 累加 `arguments`）。
- 缓存命中在**千问口径**的 `usage.completion_tokens_details.cached_tokens`（不是标准位）。

## 错误与限流（按码判，不能按文案判）

| 码 | 含义 | 处置 |
|---|---|---|
| `400` | body/字段错（漏 `Encode=1`、`chat_context` 结构错） | 不换号：请求本身问题 |
| `401` | `Login expired` | 刷新；刷新也被判死 → 打退场标记，等重登 |
| `402` | **积分耗尽**（文案与 400 完全一样） | 硬冷却到额度重置，对外回 429 |
| `403` | `Model is not available for this user` | (账号,模型) 负缓存，换号/换模型 |
| `403` | `10605` + `RESOURCE_LIMIT` / `CALL_COUNT_LIMIT` | **排队**：按 429 处理，`RESOURCE_LIMIT` 固定 5 秒冷却（**不采信上游 30s**，否则下次请求本地秒拒） |
| `503` | `Model catalog unavailable` | 缺 `business` 块 |

**凭据刷新提前 24 小时**（不是 5 分钟）：RT 只在 access 有效期内可用，过期后再刷会得到 `INVALID_REFRESH_TOKEN`，整个号只能重登。RT 是轮换的，每次刷新都要落盘。

## 额度

`GET https://qwenwork.cn/user/wallets`（Bearer）→ `monthly_credits` + `longterm_credits`；`daily_credits` 自 2026-11-01 起恒 0，**对外只报 monthly + longterm**。
三池全 0 时先重试一次，再用 `account-context` 的 `quota.remaining` 交叉验证 —— 那是「坏读」而不是「真耗尽」。

## 目录职责

```
admin/platform/qwenwork/
  __init__.py            平台声明 + install()
  gateway.py             /v1/* 转发（六条路径）
  platform_gateway.py    Gateway 契约（账号池 / 任务 / 探测 / 卡片）
  core/endpoints.py      两台主机 + 七条路径（pathSig 与路径成对写）+ 头构造
  core/cosy.py           千问版 COSY 签名（身份 JSON 改字母序版）
  core/protocol.py       信封构造 / 剥壳 / 错误六规则 / OpenAI 帧
  core/client.py         urllib 客户端（设备流 / 目录 / 对话流 / 钱包 / ping）
  services/accounts.py   凭证（24h 提前刷新、RT 轮换、退场标记）
  services/chat.py       组包 / 流式帧 / 非流式聚合
  services/device.py     设备流会话（PKCE / nonce / 5 分钟 TTL）
  routers/accounts.py    /api/qwenwork/*
  routers/auth.py        /api/qwenwork/auth/{start,poll,cancel,status}
```

## 验证

```bash
python tests/test_qwenwork_offline.py      # 离线单测（115 项，不联网）
python tests/test_gateway_contract.py      # 契约（自动覆盖本平台）
python scripts/verify_new_platforms.py     # 装配 + 选路冒烟（临时 Key，测完自删）
```

真机只需三步：`/api/qwenwork/auth/start` 起授权 → 轮询拿票 → 发一条 `pro` 对话。

## 已知未实现

- `/algo/*` 的媒体面：`webSearch/oneSearch`、`imageSearch`、`voice/polish`、barn 分片上传、ACP（REST + WS）—— `PATHS` 只挂 chat/messages/responses/count_tokens/models/balance
- 单请求额度归因（请求前后各读一次三池算 Δ）
- `X-QwenWork-App-Mode` 头（无字面量依据，刻意不发；若上游版本门开始卡它再补实测值）
