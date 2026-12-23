# 百度搭子（DuMate）平台包

上游协议细节见 [`docs/dumate-upstream-recon.md`](../../../docs/dumate-upstream-recon.md)（侦察来源：`dumate2api` v2.4.0 / MIT，2026-12-23）。本文件只讲**本包怎么用、坑在哪**。

## 拓扑：一条网页凭证链路，两段职责

| 用途 | 主机 | 鉴权 |
|---|---|---|
| 换票 / 积分 / 签到 / 流水 | `https://www.dumate.cn`（容灾 `https://dumate.baidu.com`） | **Cookie** |
| 对话 / 模型目录 | `https://dumate-svc.baidu.com` | **Bearer token**（由 cookie 换得） |

只有一次换取：`GET /api/dumate/app/token/get` → `result.token`。**没有 `bdstoken`，也没有第二段换票。**

桌面后端（`127.0.0.1:8980`，`dumate-main-server.exe`）**不实现** —— 纯网页链路已能跑通三协议，且首字 p50 826ms 比桌面链路（1570ms）更快。

## 加号：浏览器登录（推荐）/ 服务器发码（受限）/ 粘贴 cookie（兜底）

**2026-12-23 真机结论**：百度对 `v2/api/senddpass`（登录动态密码）要求
`moonshad` 签名（浏览器里由 wasm 算），服务器裸请求一律回
`errno=18 请填写验证码`；而官方页面在真实浏览器里不弹验证码。
所以主路径是**浏览器登录捕获**：起一个隔离 profile 的窗口，用户在里面
用「短信登录」完成一次，我们把 cookie 抓回来。

```bash
curl -X POST http://127.0.0.1:<ADMIN_PORT>/api/dumate/auth/browser/start \
  -H "Authorization: Bearer <ADMIN_TOKEN>"
# → {"session_id": "...", "hint": "在弹出的窗口里用短信登录"}（窗口保持打开）

curl "http://127.0.0.1:<ADMIN_PORT>/api/dumate/auth/browser/poll?session_id=<SID>" \
  -H "Authorization: Bearer <ADMIN_TOKEN>"
# → pending（等待/等 bce-*）→ done（已入库，返回 account）
```

抓的是 `BDUSS` + `bce-login-accountid` + `bce-long-term-sessionid` + `bce-user-info`；
拿到 `BDUSS` 后等 `bce-*` 最多 10 秒（BCE 单点是另一个域写的）。

### 服务器直发（保留但会撞图形验证码）

```bash
curl -X POST http://127.0.0.1:<ADMIN_PORT>/api/dumate/auth/send \
  -H "Authorization: Bearer <ADMIN_TOKEN>" -H "Content-Type: application/json" \
  -d '{"phone":"13800000000"}'
# → {"ok":false,"need_captcha":true,"captcha":{"codestring":..,"image_url":..}}
```

拿到图形验证码后把字符放进 `verifycode`、`codestring` 一起回传才会真发短信；
即便过了这一关，登录端仍要 wasm 签名，所以**不建议**依赖这条路。

DuMate 的登录就是**百度 passport 的短信登录**，登录后由 BCE 单点把
`bce-login-accountid` / `bce-long-term-sessionid` / `bce-user-info`（csrftoken）写到 console 域，
所以本包自己走完这条链路（`core/login.py`）：

```bash
# 1) 发码
curl -X POST http://127.0.0.1:<ADMIN_PORT>/api/dumate/auth/send \
  -H "Authorization: Bearer <ADMIN_TOKEN>" -H "Content-Type: application/json" \
  -d '{"phone":"13800000000"}'

# 2) 提交验证码 → 自动换 bce-* cookie → 建账号
curl -X POST http://127.0.0.1:<ADMIN_PORT>/api/dumate/auth/login \
  -H "Authorization: Bearer <ADMIN_TOKEN>" -H "Content-Type: application/json" \
  -d '{"phone":"13800000000","code":"123456"}'
```

控制台「账号管理 → 添加 → 手机号登录」走的是同一对接口。

### 兜底：粘贴 cookie

本机没有明文 cookie 目录（桌面端凭证在原生层加密），所以没有「扫描本机」，也不伪造。

1. 浏览器登录 `https://www.dumate.cn`，开发者工具 → Network → 任一请求 → `Cookie`
2. 复制**整条 cookie 串**（或自己拼成 `k=v; k=v`），至少含 `BDUSS` 与 `bce-long-term-sessionid`（或 `bce-sessionid`）
3. 控制台「账号管理 → 添加 → 导入凭证」粘贴；或直接打接口：

```bash
curl -X POST http://127.0.0.1:<ADMIN_PORT>/api/dumate/import \
  -H "Authorization: Bearer <ADMIN_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"cookie":"BDUSS=xxx; bce-long-term-sessionid=yyy; bce-login-accountid=123"}'
```

`bce-user-info` 的值上游当 `csrftoken` 用（签到必需），导入时一并带上即可。

## 三处 wire-fix（不做就是「200 但空回答」）

| 位置 | 规则 | 不做的症状 |
|---|---|---|
| `core/protocol.py::wire_fix` | 删掉 `max_completion_tokens`（与 `max_tokens` 并存必 400） | 上游直接 400 |
| 同上 | 流式补 `stream_options.include_usage` | 用量恒 0：面板记不到 token |
| `core/protocol.py::fix_tools` | `tools[].function.parameters.type` 强制 `"object"` | `malformed_json` |

预算：`max_tokens = clamp(客户端值 or 32768, 65536, 模型 cap)`；cap 依次取实测表 → 目录 → 131072，并从 400 错误体里自学习（7 天 TTL）。

## 其它必须照抄的行为

- **token 提前 5 分钟刷新，并发单飞**；`token/get` 回 401 = cookie 死：清缓存、**不换域**重试。
- **`X-Dumate-Request-Id` / `Traceparent` 每次请求新生成**（重试要换新）：上游按设备+请求 ID 去重，复用会被判重复。
- **`429` 的 `guard-retry-after-ms` 封顶 2 小时**（实测可给到 14h，照单全收等于自封半天）。
- **签到幂等**：先读 `loginBonusInfo.hasIssued` → 需要时 `POST /points/loginBonus`（**无 body**，必须成套 desktop 头）→ **严格回读**（`hasIssued=true` 且积分正差额）才算成功。服务端 00:00 可能已自动发过一次，那时如实回「今日已发」。
- **403 `model_access_denied`** 是 (账号, 模型) 级，进负缓存换号/换模型，不要当成账号坏。
- **单账号在途上限 4**：打爆一个号会触发风控，超出就 fast-fail 换号。

## 模型清单从哪来（为什么有的号只看到 3 个档位）

上游**确实给模型列表**，两条都在 `dumate-svc.baidu.com`：

| 接口 | 说明 |
|---|---|
| `GET /gateway/apis/v1/models` | 主清单，**按账号裁剪** —— 窄号只回 3 条（L0/L1/L2 或几个 text 档） |
| `GET /gateway/apis/v1/models/all` | 同一族的全量变体（裸请求 401 不是 404，路由存在） |

所以「只看到 3 个默认档位、没有 deepseek」不是我们漏了接口，而是**上游对这个号只列了 3 个**。
本包的处理策略：

1. `/models` 拉主清单；条数少于 `_SMALL_CATALOG`（8）时**补问 `/models/all`** 并按 id 取并集；
2. 再与内置目录（33 条）**合并**：上游在前（字段更准），内置按 id 补齐在后；
3. 每条带 `x_dumate.source`（`upstream` / `builtin`），调用时仍由 `resolve_model()` 收敛到能跑的档位。

想看「上游到底给了几条」：

```bash
curl "http://127.0.0.1:<ADMIN_PORT>/api/dumate/models?raw=1" \
  -H "Authorization: Bearer <ADMIN_TOKEN>"
```

返回里的 `upstream_counts`（`models` / `models_all` 各几条）、`counts`（合并后 upstream / builtin 计数）
与 `upstream_raw`（两条接口的原始 JSON）就是答案；`?refresh=1` 会绕过 180 秒缓存重拉。

### 能不能调用：探针（与 dumate2api 同口径）

「列表里有」不等于「能调」。同一个名字在不同账号上会分别回
`200` / `403 model_access_denied` / `400 required headers invalid` / `404 api not registered`，
所以本包带一个**逐个真发最小请求**的探针：

```bash
# 看已有结论（空 = 还没探过）
curl "http://127.0.0.1:<ADMIN_PORT>/api/dumate/models/availability" \
  -H "Authorization: Bearer <ADMIN_TOKEN>"

# 探一批（不传 models 就探上游清单里的前 12 条；confirm 必须为 true）
curl -X POST "http://127.0.0.1:<ADMIN_PORT>/api/dumate/models/probe" \
  -H "Authorization: Bearer <ADMIN_TOKEN>" -H "Content-Type: application/json" \
  -d '{"confirm": true, "models": ["model-text", "glm-5"]}'
```

结论分五档：`ok` / `dead`（名字不存在）/ `required_headers`（头形状问题）/
`denied`（账号无权限）/ `error`（说不清，下次再探）。**只有 `dead` 会从 `/v1/models` 隐藏**
—— `denied` 换个号也许就能用，`required_headers` 是我们的问题，藏起来等于自断退路。
探针结果只存在进程内（7 天 TTL），换账号或重启后要重探。

## 积分消耗：靠「对账」补真实扣费

上游**没有官方倍率**（`/v1/models` 不带价格），所以 `credit_multiplier` 一律是 `-1`，
`credits_for()` 只能返回 0 —— 这就是「用量日志里积分列是空的」的原因。

但上游有 `/api/dumate/points/records/usage`：每次请求扣了多少分**精确到 0.01**，
只是**不带模型名**。本地日志反过来有模型与 token、没有金额。两边按
「同账号 + 时间差 ≤120s + 本地 credits 还是空」配对，就能互相补齐：

```bash
# 手动对一次账（默认回看 6 小时；给 acc_id 只对某个号）
curl -X POST "http://127.0.0.1:<ADMIN_PORT>/api/dumate/billing/reconcile?hours=6" \
  -H "Authorization: Bearer <ADMIN_TOKEN>"
```

定时任务 `dumate_reconcile` 每 30 分钟跑一轮（`admin/scheduler.py` 里有中文名与周期）。
实测：一次 `model-text` 调用 117 token → 补 `0.28` 分；`kimi-k31` 147 token → `2.35` 分。

> **测模型别用 kimi**：同一句话 kimi 扣 2.35 分，`model-text` 只要 0.28 分，
> 差 8 倍。日常探活/测通断用 `model-text` 或 `dm-auto-model/text.L0` 就够。

配对是**启发式**的：同一账号在 120 秒内连发两条请求时，金额可能落到相邻那条上
（总账不错、单条归属可能差一位）。要绝对精确只能按 `conversationId` 逐条查，
那需要客户端配合传会话 id。

## 目录职责

```
admin/platform/dumate/
  __init__.py            平台声明 + install()（只登记 spec）
  gateway.py             /v1/* 转发（鉴权 / 选号 / 租约 / 记账 / 三协议）
  platform_gateway.py    Gateway 契约（账号池 / 任务 / 探测 / 卡片）
  core/endpoints.py      主机与两套头（official 对话头、desktop 签到头）
  core/device.py         设备 ID 派生 `1|windows.<64hex>`（HMAC-SHA256）
  core/catalog.py        内置 33 条模型目录 + 映射 5 步 + cap + dm-auto-model 三档
  core/protocol.py       wire-fix / 预算夹取 / 思考归一 / SSE 解码
  core/client.py         urllib 客户端（换票 / 对话流 / 积分 / 签到 / 流水）
  services/accounts.py   凭证与号池（cookie + token + 设备身份）
  services/checkin.py    签到（读 → POST → 回读）
  services/chat.py       组包 / 流式帧 / 非流式聚合
  routers/accounts.py    /api/dumate/*
```

## 环境变量（可选）

| 变量 | 默认 | 说明 |
|---|---|---|
| `DUMATE_WEB_BASE` | `https://www.dumate.cn` | 站点面主机 |
| `DUMATE_GATEWAY_BASE` | `https://dumate-svc.baidu.com` | 数据面主机 |

## 验证

```bash
python tests/test_dumate_offline.py        # 离线单测（223 项，不联网）
python tests/test_gateway_contract.py      # 契约（自动覆盖本平台）
python scripts/verify_new_platforms.py     # 装配 + 选路冒烟（临时 Key，测完自删）
```

真实链路只需验两点：`/api/dumate/refresh` 能换到 token（第一段），`/v1/chat/completions` 能出正文（第二段）。

## 已知未实现

- 桌面后端链路（`DUMATE_DUMATE_SOURCE=auto` 那套）——按设计不做
- 图片外链内联（远端防盗链挡住时需要本机下载再 base64）
- `records/usage` 的分页语义（只按 `page=1&limit=50` 取）
