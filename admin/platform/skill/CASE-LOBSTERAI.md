# 接入 LobsterAI（有道龙虾 · DSH 二开 · SQLite 凭证 · 恒流式上游）

> 实测日期 2026-12-14，环境 `D:\lobsterai`（Electron 2026.12.11）。
> 结论：**准入通过**，OpenAI 直连；Anthropic / Responses 由协议桥转换。

---

## 0. 为什么这个平台该接（对照 §0 判据）

| 判据 | 实测 |
|---|---|
| 有模型直连接口吗 | **有**。`POST https://lobsterai-server.youdao.com/api/proxy/v1/chat/completions`，`stream:true` 是真 SSE |
| 有独立模型目录吗 | **有**。`GET /api/models/available` 返回 22 个模型（`modelId` / `contextWindow` / `supportsThinking` 齐全） |
| 需要容器 / 沙箱 / ACP 运行时吗 | **不需要**。纯 HTTP，`Authorization: Bearer <accessToken>` |
| 客户端 tools 能真正执行吗 | **能**。上游就是 OpenAI 标准协议，`tools` 原样过去 |

实测一轮（`deepseek-flash`，48 token）：TTFB ≈ 0.4~0.8s，非流式聚合 0.8s，
`usage` 完整，`reasoning_content` 与 Anthropic `thinking` 块都在。**不是负资产。**

---

## 1. 这个平台的真相：单主机、两条路径段

```
LobsterAI 客户端（D:\lobsterai，Electron + DSH 二开）
  │
  ├── 模型面 ──▶ lobsterai-server.youdao.com/api/proxy/v1
  │                  POST /chat/completions      OpenAI，**恒定 SSE**
  │
  └── 账号面 ──▶ lobsterai-server.youdao.com/api
                     GET  /models/available      模型目录（需设备 query）
                     GET  /models/pricing-catalog 价格与能力
                     GET  /user/profile-summary   积分余额
                     POST /auth/exchange          登录换票（一次性 authCode）
                     POST /auth/refresh           续期（accessToken 约 30 天）
```

**没有 `/api/proxy/v1/models`**（404）。模型目录只能走 `/api/models/available`——
这是最容易走错的一处：按 OpenAI 习惯去拼 `/api/proxy/v1/models` 会一直 404。

**没有 `/api/proxy/v1/messages` / `/responses`**。所以 Anthropic 与 Responses
必须走 `protocol_bridge` 在网关侧翻译（`gateway.py` 的 `messages` / `responses`）。

---

## 2. 端点与主机是怎么找出来的

主机在 `app.asar` 的 `dist-electron/main.js`（8.9 MB）里，一行就够：

```javascript
hr = () => vv() ? "https://lobsterai-server.inner.youdao.com"
                : "https://lobsterai-server.youdao.com"
// 可用 LOBSTER_SERVER_BASE_URL 覆盖（仅 development 且非打包时生效）

function hR(r) {                     // provider = lobsterai-server
  const n = `${t}/api/proxy/v1`;     // ← 模型 baseURL
  return { providerConfig: { apiKey: e.accessToken, baseUrl: n, apiFormat: "openai" } };
}
```

路径来自两个更快的地方（**不用再拆 asar**）：

```powershell
# ① 日志里有真实请求 URL（最省事）
Get-Content "$env:APPDATA\LobsterAI\logs\main-*.log" |
  Select-String -Pattern 'lobsterai-server[^\s"]*' -AllMatches |
  ForEach-Object { $_.Matches.Value } | Sort-Object -Unique

# ② 运行时 profile 写着默认 provider
Get-Content "$env:APPDATA\LobsterAI\dsh-profile\profiles\lobsterai\cordis.patch.yml"
#   - id: agent-default-model
#     config: { provider: lobsterai-server, model: deepseek-flash, reasoningEffort: high }
```

> 还有一个 `OpenClawTokenProxy`（客户端本地 127.0.0.1:58429）做 token 与请求改写。
> **网关不需要它** —— 那是客户端给渲染进程藏真 token 用的，服务端直连上游即可。

---

## 3. 凭证：在 SQLite 里，不在文件里

这是和 QuWork 最大的不同：**别的 DSH 二开把密钥写进 `.dsh/.credentials.yaml`，
LobsterAI 把它放在 Electron userData 的 `lobsterai.sqlite`。**

```
%APPDATA%\LobsterAI\lobsterai.sqlite
  kv 表
    auth_tokens    {"accessToken":"eyJ…","refreshToken":"eyJ…"}   ★ 明文 JWT
    auth_user      {"yid":"urs-phoneyd…","phone","nickname","userId","accountMode"}
    installation_uuid   "34ae3612-…"        ← 模型/余额接口要的 uuid 参数
    app_config     {model: {defaultModel, defaultModelProvider}, providers: {…}}
    model_context_windows:<base>:<scope>:<uid>  {"deepseek-flash": 1000000}
```

**明文，不需要 DPAPI / safeStorage 解密。** 扫一下就能导入 —— 与 QuWork 同级的好情况。

```python
# 必须只读打开：客户端在跑时有 -wal，写会撞锁（用户那边表现为「软件卡住」）
uri = "file:%s?mode=ro" % path.replace("\\", "/")
con = sqlite3.connect(uri, uri=True, timeout=5)
for key, value in con.execute("select key, value from kv"):
    ...
```

`accounts.auth_json`（`platform='lobsterai'`）：

```json
{
  "token": "eyJ…",                 // 必填：accessToken（模型 + 账号面通用）
  "refresh_token": "eyJ…",         // 续期用（约 180 天）
  "expires_at": 1799848999,        // 从 JWT 的 exp 解出来
  "user_id": "205994",
  "yid": "urs-phoneyd.xxx@163.com",
  "installation_uuid": "34ae3612-…",
  "version": "2026.12.11",
  "phone": "139****2963",
  "nickname": "139****2963",
  "account_mode": "personal"
}
```

`uid` 用上游身份（`lb-<yid>`），所以同一个号换机导入也落到同一行账号。

### 3.1 模型名：裸 id 与带后缀是**同一个模型的两个名字**

这是接入后最容易被问的一处，先把结论钉住：

| 位置 | 值 | 说明 |
|---|---|---|
| `/v1/models` 的 `id` | `deepseek-flash` | **裸名**。调用时填它最省事 |
| 控制台「模型配置」的 `model_id` | `deepseek-flash` | 与 `/v1/models` 同口径 |
| 控制台「密钥/分组」的调用名 `client_id` | `deepseek-flash-lobsterai` | **总带**平台后缀 |
| `/v1/models` 的 `name` | `DeepSeek-V4.1-Flash · LobsterAI` | 展示名，带平台标签 |

**两个 id 都能调通**（实测各一次，都 200 且回显各自的名字）：

```
deepseek-flash                -> dispatch 按模型归属挑平台（当前只有 lobsterai 有它）
deepseek-flash-lobsterai      -> dispatch 剥掉后缀 -> 精确路由到 lobsterai
                                 日志：raw_model='deepseek-flash-lobsterai'
                                       suffix_platform='lobsterai'
                                       raw_model='deepseek-flash'（发给上游的）
```

为什么 `/v1/models` 不给单平台模型加后缀（`models_router._aggregate` 的
`multi = len(by_platform) > 1`）：加了之后「同一模型在五个平台各有一份」就是
五个 id，客户端配一次换平台就得改；裸名让网关按倍率/健康度自选。**带后缀是
「精确指定落点」的可选写法，不是另一个模型。**

`name` 追加 `· LobsterAI` 是必须的：`models_router` 的聚合路径本来就那么做
（`if label and label not in display_name`），平台自己的 `list_models` 也得一致，
否则「无 `X-Platform`」和「带 `X-Platform`」两条路径看到的名字不同 ——
实测修之前，后者是光秃秃的 `DeepSeek-V4.1-Flash`，六个平台都有这个名字，
用户根本分不清是哪个。

---

## 4. 三个必须自己实现的东西

### 4.1 上游恒流式 —— 非流式入口要在网关侧聚合

```http
POST /api/proxy/v1/chat/completions   {"stream": false}
  → 200  text/event-stream            ← 明明要非流式，回的还是 SSE
```

如果不聚合：
* 直接透出去 → OpenAI SDK 因 `content-type` 不对而解析失败；
* 只取首帧 → 拿到空回答（首帧 `content` 是 `""`，内容在后面的 delta 里）。

`core/client.aggregate_sse()` 的做法：`content` / `reasoning_content` 按序拼接、
`tool_calls` 按 `index` 合流（`id`+`name` 首帧给，`arguments` 分片拼）、
`usage` 与 `finish_reason` 取最后一个非空值。

### 4.2 accessToken 会过期 —— 必须续期

JWT 实测：`accessToken` 的 `exp - iat ≈ 2592000`（30 天），`refreshToken` 约 180 天。
不实现续期，用户会看到「昨天能用、今天全 401」。

```
POST /api/auth/refresh   {"refreshToken": "eyJ…"}
  → {"code":0,"data":{"accessToken":"eyJ…","refreshToken":"eyJ…"}}
```

`accounts.ensure_token()` 在 `expires_at - now < 86400` 时续一次；
续期失败**不清号**（可能是上游临时故障），旧 token 继续用，真过期由上游 401 触发冷却。

### 4.3 倍率必须放进 `x_<platform>` 命名空间

`_parse_multiplier` 只认 `price_factor` / `credits` / 显示名后缀三种形态。
把倍率塞在顶层 `cost_multiplier` 会被判成「无倍率概念」→ `-1.0`
→ 前端显示未知、记账按 1 倍算。

正确写法（`core/client.fetch_models`）：

```python
entry["x_lobsterai"] = {"price_factor": item.get("costMultiplier"), ...}
```

实测结果：`deepseek-flash` 0.05×、`deepseek-v4-pro` 0.26×、`MiniMax-M4` 0.41×，
22 个模型无一为 `-1`。

---

## 5. 额度口径：积分（credits），不是美元

```
GET /api/user/profile-summary
  totalCreditsRemaining: 1344.9791     ← 积分
GET /api/models/pricing-catalog
  creditsPerYuan: 100                  ← 100 积分 = 1 元
```

所以 1 积分 = 0.01 元，`1344.98 积分 → ¥13.45`。

账号表的 `balance_remain` / `balance_total` 是**整数列**，统一存
`round(credits)`（整数积分）。存元会丢两位精度，而「1344.98 写成 13」
这种静默截断是最难查的一类账错。

`/v1/balance` 同时给 `credits`（整数）与 `balance`（元浮点），前端不用反复换算。

---

## 6. 踩过的坑

### 6.1 数据目录是 `%APPDATA%\LobsterAI`，不是点目录

QuWork / Loomy 把 userData 重定向到 `~/.xxx-desktop-dsh`；LobsterAI 用的是
Electron 默认的 `%APPDATA%\LobsterAI`。按点目录去扫永远扫不到。

写进 `core/paths.py` 的 `DATA_NAMES = ("LobsterAI", "lobsterai")`，
`DATA_REQUIRE = ("lobsterai.sqlite",)` —— 用「里面必须有什么」排除同名目录。

### 6.2 模型不同步 → 模型名被误写成 Qoder 的 `dfmodel`

现象：`/v1/chat/completions` 返回 `400 40300 不支持的模型: dfmodel (allowed providers: LobsterAI)`。

根因：`model_configs` 里没有 lobsterai 的行，`dispatch` 走全局缩写表把
`deepseek-flash` 还原成 `qoder/dfmodel`（`model_suffix.alias_to_upstream`
命中 Qoder 那条 `"dfmodel": "deepseek-flash"` 的反向映射）。

修法：**接入后必须跑一次模型同步**（`_do_sync_models(db, platform="lobsterai")`，
或控制台「模型配置 → 同步」）。同步后 `alias_to_upstream('deepseek-flash')`
返回 `('', '')`，不再跨平台误映射，`/v1/models` 也从 0 条变成 22 条。

> 这条写进 §四 INTEGRATION-CHECKLIST 的必做项：**新平台接完先同步模型，再测对话。**

### 6.3 `loopback-state.json` 的三个本地端口不要用

```
tokenProxy: 58429    compatProxy: 58430    mcpBridge: 58431
```

看起来像「网关该连的入口」，其实是客户端给渲染进程与 MCP 用的本地代理，
带一次性的 `proxyToken` / `mcpBridgeSecret`，随客户端启停。**绕过它直连上游。**

### 6.4 `credentials.yaml` 里没有模型凭证

`%APPDATA%\LobsterAI\dsh-profile\.credentials.yaml` 只有
`client-connection/browser-session` 的 grant secret（161 字节）。
模型凭证 100% 在 SQLite。别在这里找。

### 6.5 注入要先确认客户端没在跑

SQLite 单写者：客户端持有写锁时写入会 `database is locked`，或更糟 ——
客户端内存态覆盖回去（FIXED-BUGS 五·补40 的同类问题）。

`services/inject.py` 用 `-wal` 文件是否在最近 10 秒被改过来判断，
命中就拒绝并提示「先完全退出客户端」。写入前备份 `<db>.wb2api.bak`（只备份一次），
写完顺手清 `startup_auth_cache_v1`（上次登录的模型目录快照，不清会先按旧号渲染一帧）。

---

## 7. 验证（全部实测通过）

```bash
# 结构 13 项
python admin/platform/skill/scripts/verify_platform.py --platform lobsterai
#   PASS=13 FAIL=0

# 契约全量
python tests/test_gateway_contract.py
#   PASS=207 FAIL=1（唯一失败是 admin/keepalive_spread.py 的存量注释，与本平台无关）
```

实测结果（临时 SQLite 实例，真号）：

| 检查 | 结果 |
|---|---|
| 本机扫描 | 1 个目录，读到 `auth_tokens`，`expires_in` ≈ 30 天，有 `refresh_token` |
| 导入号池 | `imported=1 created=1`，uid = `lb-urs-phoneyd_…` |
| 模型同步 | `added=22`，倍率 0.05~0.68，无 `-1` |
| `/v1/models` | 200，22 个模型（`contextWindow` 齐全） |
| `/v1/balance` | 200，`credits=1345` / `¥13.45` |
| `/v1/chat/completions` 非流式 | 200 `application/json`，`content='OK'`，`finish=stop`，`usage` 完整 |
| `/v1/chat/completions` 流式 | 200 `text/event-stream`，15 帧，`[DONE]` 收尾 |
| `/v1/messages` 非流式 | 200，`type=message`，含 `thinking` 块 + `text` 块 |
| `/v1/messages` 流式 | 200，34 行，`message_start` / `content_block_delta` / `message_stop` 齐全 |
| `/v1/responses` 非流式 | 200，`object=response`，`output_text='OK'`，含 reasoning 项 |
| `/v1/responses` 流式 | 200，54 行，`response.created` / `output_text.delta` / `response.completed` 齐全 |
| `usage_logs` | 6 条 `platform=lobsterai`，ttfb 335~785ms，latency 与 tokens 都落库 |
| 概览卡片 | 4 张（账号 / 积分 / 7 天内到期 / 可自动续期） |
| 定时任务补种 | `lobsterai_keepalive`（续期）· `lobsterai_refresh_quota`（刷积分） |

> 签到：**没有领取式签到**。每日登录奖励（100 积分）在上游登录时自动发放，
> `creditItems` 里能看到 `Daily Login Reward` 条目，但没有 claim 接口。
> 所以 `checkin()` 按契约返回 `supported=False` + 原因，不伪造成功。

---

## 8. 目录与文件

```
admin/platform/lobsterai/
  __init__.py            PlatformSpec（icon=lobsterai，storage=lobsterai）
  gateway.py             /v1/*（chat 原生 + messages/responses 过协议桥）
  platform_gateway.py    Gateway 契约（11 项操作 + 2 个定时任务 + 4 张卡片）
  core/endpoints.py      端点表 + UA + 设备 query
  core/paths.py          %APPDATA%\LobsterAI 与安装目录
  core/client.py         SSE 聚合/透传、模型、余额、续期、价格目录
  services/accounts.py   JWT 续期 + 积分口径 + 导入导出
  services/scan.py       扫 lobsterai.sqlite 的 kv 表
  services/inject.py     写回客户端库（备份 + 运行中拒绝）
  routers/accounts.py    /api/lobsterai/*（13 个端点）
```

接线两处（不可省）：

1. `admin/platform/loader.py` → `BUILTIN` 加 `"admin.platform.lobsterai"`
2. `admin/server.py` → `include_router(lobsterai_accounts_router.router)`

---

## 9. 平台图标

客户端自带官方图标，直接用它，不要自己画：

```powershell
# 源：客户端 resources/app-icon/512x512.png（512×512 圆角，橙红底 + 白龙虾）
python -c "from PIL import Image; im=Image.open(r'D:\lobsterai\resources\app-icon\512x512.png');
[im.convert('RGBA').resize((s,s), Image.LANCZOS).save(r'admin\ui\public\logos\lobsterai-%d.png'%s, optimize=True)
 for s in (256,64,32)]"
```

三处接线（漏一处就是「卡片上是四个方块」）：

1. `admin/ui/public/logos/lobsterai-{256,64,32}.png` —— 位图本体
2. `admin/ui/src/components/identity/platformIcons.ts` 的
   `PLATFORM_RASTER_ICONS` 加 `"lobsterai": { file: "lobsterai-256.png", tone: "color" }`
3. 同一个文件的 `PLATFORM_ALIASES` 加 `"lobsterai"` / `"龙虾"` / `"有道龙虾"` 等别名

改完**必须构建**：`admin/ui` 下 `node node_modules/vite/bin/vite.js build`
（`pnpm build` 在非 TTY 环境会卡在 `pnpm install` 的 modules 目录确认上，
`ERR_PNPM_ABORTED_REMOVE_MODULES_DIR_NO_TTY`，直接调 vite 绕过）。

验证：`dist/logos/lobsterai-256.png` 存在，且 `dist/assets/PlatformLogo-*.js`
里能搜到 `lobsterai`。

---

## 10. 浏览器授权（免客户端登录）

「扫本机」要求用户先在客户端登录过。这条链路反过来：**在网关点一下，
浏览器里有道登录态直接复用**，不需要回客户端登录。

### 10.1 链路（拆包 + 前端 bundle 双向确认，2026-12-14）

```
① 登录页地址是**远程配置**，不是写死的 URL
   GET https://api-overmind.youdao.com/openapi/get/luna/hardware/lobsterai/prod/login-url
     -> {"code":0,"data":{"value":"https://lobsterai.youdao.com/portal#/login"}}
   兜底：/login（`server_base/login`）是**已废弃**的路径，直接 GET 回
   `{"code":40100,"message":"登录已过期"}`，别拿它当登录页。

② 拼授权 URL —— 参数必须拼进 **hash 内部**
   登录页 = https://lobsterai.youdao.com/portal#/login
   正确：…/portal#/login?source=electron&redirect_uri=…&state=…
   错误：…/portal?source=electron#/login          ← 前端一个参数都读不到
   （客户端 `tde()` 就是干这个的：`if (url.hash) 拼 hash`。）

③ 浏览器 → 门户 → 登录成功 → 302 回 redirect_uri?code=…&state=…

④ POST /api/auth/exchange {"authCode":"<code>"}
   -> {"code":0,"data":{"accessToken":"eyJ…","refreshToken":"eyJ…",
                        "user":{…},"quota":{…}}}
```

### 10.2 三个硬约束（错一个就「登录成功但收不到 code」）

| 约束 | 出处 | 错了会怎样 |
|---|---|---|
| `redirect_uri` 必须是 `http://127.0.0.1:<port>/auth/callback` | `LoginView-*.js` / `auth-*.js` 的 `z()`：`protocol==="http:" && hostname==="127.0.0.1" && pathname==="/auth/callback" && !!port` | 判成非法 → 改走 `lobsterai://auth/callback` 深链（那是桌面客户端的协议，浏览器里没人接） |
| `source=electron` | `LoginView`：`const _ = query.source \|\| "portal"`，只有 `"electron"` 才走桌面端分支 | 走网页登录，不会回调，只回门户首页 |
| `state` 原样带回 | `F()` 里 `r.searchParams.set("state", e.state)` | 自己的回调校验过不了（会拒绝，不会脏写） |

**最容易错的是路径**：挂在 `/api/lobsterai/auth/callback` 上看着很规矩，
但前端 `pathname === "/auth/callback"` 是**严格相等**，多一层都判非法。
所以网关必须额外挂一条**裸根路径** `/auth/callback`（`routers/oauth.py` 的
`root_router`，在 `server.py` 单独 `include_router`）。

### 10.3 「AUTO」到底是什么

浏览器里**已有有道登录态**时，打开授权 URL 不需要输任何东西 —— 门户自己跳回
回调。这就是自动授权。它省掉的是「回客户端再登一次」，不是「登进有道」。
第一次用该输验证码还是要输（实测页面：手机号 + 滑块 + 验证码）。

前端自证（headless Chromium 打开实测授权 URL 的 console）：

```
[LoginView] loaded Electron login page {hasRedirectUri: true, hasState: true, hasReturnRedirect: false}
```

`hasRedirectUri: true` + `hasState: true` = 参数被认了。

### 10.4 授权成功顺手写回客户端

`POST /auth/start {"auto_inject": true}`（默认开）→ 回调成功后
`services/inject.py` 把凭证写进 `lobsterai.sqlite`，客户端下次启动直接是登录态。
客户端正在运行时会跳过（`-wal` 刚被写过），只记一条原因，**不影响授权本身**。

### 10.5 四个接口

```bash
# 1) 发起（拿 auth_url，前端 window.open 打开）
curl -X POST localhost:8790/api/lobsterai/auth/start \
  -H 'Content-Type: application/json' -d '{"auto_inject":true}'
# -> {"ok":true,"status":"pending","auth_url":"https://lobsterai.youdao.com/portal#/login?...",
#     "state":"…","callback_url":"http://127.0.0.1:8790/auth/callback", …}

# 2) 轮询（前端 3 秒一次）
curl 'localhost:8790/api/lobsterai/auth/status?state=<state>'
# -> {"status":"pending"}  /  {"status":"done","account":{"id":3,"credits":1345,"injected":{"ok":true}}}

# 3) 回调（浏览器自己跳，**不需要后台登录**，靠 state 验签）
GET /auth/callback?code=…&state=…      -> HTML 结果页

# 4) 手动兜底（网关不在本机 / 反代丢参数）
curl -X POST localhost:8790/api/lobsterai/auth/exchange \
  -H 'Content-Type: application/json' -d '{"code":"<code 或整段回调 URL>"}'
```

### 10.6 控制台入口

`addMethodsFor()` 只要平台声明了 `begin` + `poll` 就出现「授权登录」——
所以 `admin/ui/src/api/account-add.ts` 的 `PLATFORM_AUTH_FLOWS` 加一条即可，
不用改页面（这是 §1「平台能力由平台声明」的既定做法）：

```ts
lobsterai: {
  kind: 'browser',
  begin: { path: '/api/lobsterai/auth/start' },
  poll: { path: '/api/lobsterai/auth/status',
          query: (session) => ({ state: String(session.state || '') }) },
  fallback: { kind: 'callback', path: '/api/lobsterai/auth/exchange',
              body: (form) => ({ code: form.value.trim() }) },
},
```

> `begin` 的响应要带 `auth_url` 或 `url`（`authStateOf()` 的 `pickString`
> 候选里第一个就是 `auth_url`），否则界面画出了入口但拿不到可点的地址。

### 10.7 state 为什么不用存

回调可能落在另一个 worker 进程。用 HMAC 签名的无状态 state
`<nonce>.<sig16>.<ts>`，验签 + 10 分钟时间窗，不查任何共享存储。
轮询侧的内存 session 只用来记「这次授权进行到哪一步」，查不到时回落看
数据库最近 5 分钟有没有新号 —— 避免「授权成功但前端一直转圈」。

---

## 11. 定时任务（签到 / 保活 / 刷余额）

三条，全靠 `Gateway.task_runners()` 声明 —— 调度器不认识任务名，
重启时 `ensure_platform_schedules()` 自动补种（要求该平台有 active 账号）。

| 任务 | 控制台标题 | 周期 | 干什么 |
|---|---|---|---|
| `lobsterai_checkin` | 每日签到 · LobsterAI | 1440 分钟 | 触发「每日登录奖励」并核对到账 |
| `lobsterai_keepalive` | 会话保活 · LobsterAI | 360 分钟 | 临期 accessToken 续期（提前 1 天） |
| `lobsterai_refresh_quota` | 刷新额度 · LobsterAI | 360 分钟 | 刷 `profile-summary` 写回积分列 |

### 11.1 「签到」在没有 claim 接口时怎么做

上游**没有领取接口**。每日登录奖励是服务端在「当天第一次访问账号接口」时
自动发放的（`creditItems` 里出现 `Daily Login Reward`，有效期 +30 天）。

所以这个任务做的是**触发 + 核对**，不是「领取」：

```
1. GET /api/user/profile-summary          ← 这就是「当天登录」这个动作
2. 从 creditItems 里找 labelEn 含 "daily login" 的那条
3. 与凭证里记的 (checkin_date, checkin_credits) 比对：
     日期变了 或 金额变了 → 今天新发放（granted+1）
     都相同             → 已经算过，不重复计
4. 把 (今天, 金额) 写回 auth_json
```

第 3 步是关键：只看 `credits > 0` 会把「昨天发的还没花完」当成今天签到成功。
判据是**金额与上次记录不同**（不是「金额变大」—— 花掉一部分会让它变小）。

实测（2026-12-14，真号）：

```json
{"supported": true, "ok": true, "total": 1, "granted": 1, "failed": 0,
 "items": [{"account_id": 1, "daily_credits": 100.0, "granted": true,
            "total_credits": 1303.1839, "expires_at": "2027-01-13T22:03:35"}]}
```

第二次立刻再跑 → `granted: 0`（幂等，不会把同一次奖励记两遍）。

### 11.2 三个坑

**坑 1：没有账号就不会补种。** `ensure_platform_schedules()` 里
`has_account` 为假直接 `continue` —— 先导入/授权一个号，再重启（或等下一次
启动），三条任务才会出现在「定时任务」页。

**坑 2：任务名决定标题和周期。** `_schedule_meta()` 按后缀兜底：
`_checkin` → 每天、`_keepalive` → 360 分钟、`_refresh_quota` → 360 分钟。
名字起错就变成「原始英文任务名 · 平台」，能跑但很难看。

**坑 3：手动触发要过 CSRF。** 后台 POST 用 `admin_session` Cookie 时
`require_admin` 会校验 CSRF（`wb_csrf`），少一个头就是 403。
定时任务自己跑不受影响（同一进程内调用），只有手工 curl 才需要注意。
