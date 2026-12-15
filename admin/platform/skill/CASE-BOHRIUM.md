---
name: case-bohrium
description: 接入玻尔·科学空间（Bohrium / SciX）的完整结论：真正上游是 open.bohrium.com 的模型网关（OpenAI/Responses/Anthropic 三协议原生，46 个模型），凭据是「桌面端 brmToken → 门户签 cpa_ Key」；含登录三条路、每日/每周/长期任务口径、保护与验收清单。接同类「桌面端 + 门户签 Key + 模型网关」平台时照抄。
---

# CASE：玻尔·科学空间（Bohrium / SciX）

> 一句话：**不要把桌面端的本地网关当上游**。真正的上游是
> `https://open.bohrium.com/openapi/model-gateway/v1`，用门户签发的
> `cpa_…` Key 直接打；桌面端只是「登录态 + 本地 agent」的壳。

---

## 1. 平台形态判定（先判该接什么）

| 现象 | 结论 |
|---|---|
| 客户端 `scix.exe` 起本地网关 `127.0.0.1:<port>`，`/v1/models` 有目录、`/v1/chat/completions` 要 `x-scix-execution` | 本地网关**只服务本地身份**（会话/run 必须由客户端自己创建），拿它当上游会卡在 `execution_owner_unavailable` |
| 云端 `agent.bohrium.com/api/v1/chat` 是 workflow/容器执行 | **pass**（skill §0：云执行不接） |
| `open.bohrium.com/openapi/model-gateway/v1/models` 裸 Bearer 可列 46 个模型 | **正解**：模型直连网关，三协议原生 |
| 门户 `token.bohrium.com/portal-api/api-keys` 能用桌面端 brmToken 签 `cpa_` Key | 凭据链成立：**一个登录态 = 一把可复用 Key** |

---

## 2. 接口表（实测 2026-12-15）

### 2.1 登录态 / Key

| 用途 | 方法与路径 | 鉴权 |
|---|---|---|
| 登录态来源 | `%LOCALAPPDATA%\com.bohrium.scix\.cookies`（明文 JSON，`brmToken=…`） | — |
| 设备指纹 | `%APPDATA%\com.bohrium.scix\device-id` | — |
| 读配置 | `GET https://token.bohrium.com/portal-config` | 无 |
| Key 列表 | `GET /portal-api/api-keys` | `x-bohrium-token: <brmToken>` |
| 取回 Key | `POST /portal-api/api-keys/{id}/reveal` | 同上 |
| 建 Key | `POST /portal-api/api-keys` `{name, payment_method:"photon_only", agreements}` | 同上 |
| 账户 | `GET /portal-api/overview` | 同上 |
| 登录态探针 | `GET https://www.bohrium.com/bohrapi/v1/ak/list` | `Authorization: Bearer <brmToken>` |

### 2.2 模型网关（OpenAI / Responses / Anthropic 三协议）

```
GET  https://open.bohrium.com/openapi/model-gateway/v1/models
POST .../chat/completions      OpenAI chat（SSE 真流，含 reasoning_content）
POST .../responses             原生 Responses（reasoning 摘要 / 工具）
POST .../messages              原生 Anthropic（thinking 块）
Authorization: Bearer cpa_…
```

模型条目带 `context_length`、`gateway.capabilities.tool_call`、
`gateway.reasoning.effort.levels`、`protocols:["chat","responses","messages"]`、
`supports_image_in` —— `/v1/models` 直接按这个字段表映射，**不要写死模型清单**。

### 2.3 权益 / 额度

| 用途 | 路径 | 鉴权 |
|---|---|---|
| 光子余额 | `GET www.bohrium.com/bohrapi/v1/account/user/integral` → `data.balance` | Bearer brmToken |
| 套餐额度 | `GET platform-gateway.dp.tech/platform-gateway/v1/benefits/quota/info` → `total/quotaTotal/quotaAvailable/extraTotal` | Bearer + `X-Bohrium-Platform: web` |
| 会员 | `GET .../membership/info` → `level/expireDate` | 同上 |

### 2.4 任务（每日 / 长期）

| 用途 | 路径 | 关键字段 |
|---|---|---|
| club 每日列表 | `GET club.bohrium.com/api/plaza/tasks` | `status`: -1 可领 / 0 待完成 / 1 已完成；`taskDate` |
| club 一键领取 | `POST /api/plaza/tasks/claim` body `{publisher:"bohrium-user-community"}` | Cookie `brmToken=…` + `X-Plaza-Daily-Task-Gateway: production` |
| 完成任务动作 | `POST www.bohrium.com/bohrapi/v1/sigma-search/api/v1/scix/llm/chat/completions` body 带 `queryTaskKey` | 一轮短对话即记账 |
| 新手任务 | `GET platform-gateway/v1/novice_task/list?scene=novice_task_membership` | `tasks[].taskStatus`(2=待领) / `stageStatus[]`(completed/received) / `taskDays` |
| 新手领取 | `POST platform-gateway/v1/novice_task/done` | **body = 整个任务对象**（不是 taskKey） |

**每周任务**：上游没有独立周期接口 → 显式返回 `supported: false`，
不要拿每日跑一遍冒充（skill 甲类硬规则：不支持就明说）。

---

## 3. 落地结构

```
admin/platform/bohrium/
  __init__.py            PlatformSpec（actions: scan/import/refresh-quota/checkin/tasks/keepalive/protect/export）
  gateway.py             /v1/* 三协议原样透传 + 选号 + 记账
  platform_gateway.py    Gateway 契约 + 6 个定时任务 + 概览卡片
  core/endpoints.py      主机/路径/请求头/模型归一化
  core/client.py         门户签 Key、模型网关、权益、任务、SSE
  services/accounts.py   brmToken + cpa_ Key 两把凭据、扫描/导入/额度快照
  services/tasks.py      每日（club+新手）/ 每周（显式不支持）/ 长期（新手整包）
  services/login.py      浏览器授权登录（CDP 轮询 Cookie）+ 本机导入 + 粘贴
  routers/accounts.py    /api/bohrium/*
```

调度任务（`_TASK_SCHEDULE_META` 已登记中文名）：

```
bohrium_daily_tasks     每日任务           1440
bohrium_weekly_tasks    每周任务           1440（跑空即 no-op，说明写进结果）
bohrium_longterm_tasks  长期任务           720
bohrium_keepalive       续签保活           360（AK 探针 + 额度快照，失效即标红）
bohrium_protect         账号保护检查       720（指纹一致 / 余额为 0 / 失效隔离）
bohrium_refresh_quota   刷新额度           60
```

---

## 4. 账号怎么加（最优 → 兜底）

1. **从本机导入（零操作，推荐）**：客户端已登录 → 读 `.cookies` 里的
   `brmToken` → 立即入池；第一次转发时自动签 `cpa_` Key 并写回账号。
2. **浏览器授权登录**：`POST /api/bohrium/auth/start` 起一个独立 profile 的
   Edge/Chrome（带调试端口）→ 用户登录 → `GET /api/bohrium/auth/poll`
   用 CDP 轮询 `brmToken` → 自动落号池并关窗。
3. **粘贴 token**：`POST /api/bohrium/import {token}`，只认 `brmToken`
   （`cpa_` Key 由网关自己签，不让用户碰）。

---

## 5. 验收清单（全过才算接完）

```
[ ] /api/platforms 里 bohrium 出现，actions 有 scan/import/auth/tasks
[ ] /api/bohrium/import-local → 账号入池，integral 有值
[ ] /api/bohrium/models → 46 个模型，source=model-gateway（不是内置清单）
[ ] /api/bohrium/accounts/{id}/refresh → level/expireDate/quota_* 有值
[ ] /api/bohrium/tasks {period:daily} → club actions>0，novice 统计到
[ ] /v1/models（带平台 Key）→ 含 bohrium 的模型 id
[ ] /v1/chat/completions 非流式 → 200 + usage
[ ] /v1/chat/completions stream=true → 逐帧 data:（不是攒完一次吐）
[ ] /v1/messages → 200，content 里有 thinking 块
[ ] /api/schedules → 6 条 bohrium_*，中文名，enabled
```

---

## 6. 踩过的坑

| 症状 | 根因 | 修法 |
|---|---|---|
| `execution_owner_unavailable 旧本地会话暂不可用` | 拿本地网关当上游，会话必须由客户端本地身份创建 | 改打模型网关（本 case 的正解） |
| `account_not_opened`（AccessKey 打 model-gateway） | 计算平台 AK ≠ 模型网关 Key | 门户签 `cpa_` Key |
| `query is required` / `no query found`（sigma `chat_agent`） | 老接口 envelope 字段未公开 | 别修了，直接走 model-gateway |
| `no_bohrium_platform`、状态码 200 但 `code:401` | bohrapi 用 `code` 表达鉴权 | 判 `code` 不判 HTTP |
| `_TASK_SCHEDULE_META` 没生效 | 定时任务已入库，重名不覆盖 | 直接改库里的 `name`，并删掉重复任务 |
| **用量日志「缓存命中 / 积分」两列全是 `—` / 0** | ① 流式帧里的 `prompt_tokens_details` 是嵌套对象，浅合并被丢掉 → `cached_tokens=NULL`；② `model_configs` 没有 bohrium 行 → `credits_for()` 恒 0 | ① `_merge_usage` 深合并嵌套 usage；② `services/models.py` 把模型目录 + `presentation.usageMultiplier` 写进 `model_configs`（见 §7） |
| 成功行 `0 token`、耗时 2 分钟 | 客户端中途断开 / 上游空回，`usage` 为空却按成功记账 | `_bill` 在 usage 为空时写 `error_kind=empty_stream/usage_missing` + `diagnostic.usage_missing` |

---

## 7. 计费与缓存（决定「积分/命中率」两列有没有数）

### 7.1 积分从哪来

```
model_configs.credit_multiplier   ← 唯一口径（shared.credits_for 按它算）
        ▲
        │  sync_model_configs()
模型网关 /models（46 个，id + display_name）
        +
桌面端目录 /bohrapi/v1/sigma-search/api/v1/scix/llm/models?tag=shrimp-brain-v2
        → data[].presentation.usageMultiplier   （0.11 ~ 2.48）
```

- 用**显示名**对齐两边（`DeepSeek V4.1 Flash 1214` 同名）；匹配不上时先做
  包含匹配取最长命中，仍不行才按 `1.0` 估算并在 note 标注。
- **不要默认 0**：`credit_multiplier=0` 在网关语义里是「免费模型」。
- `credits = total_tokens × multiplier / 1000`。
- 记账用 `deduct=False`：光子由上游扣，本地余额只做快照（每小时读回真实
  `integral`），否则双重扣减。

### 7.2 缓存命中从哪来

上游 usage 同时给两套写法：

```json
"prompt_cache_hit_tokens": 3200,
"prompt_tokens_details": {"cached_tokens": 3200}
```

流式帧里这是**嵌套对象**，`_merge_usage` 必须深合并（只取顶层数字会把整个
`prompt_tokens_details` 丢掉 → 前端恒显示「—」）。取不到就存 NULL（未知），
**不要存 0** —— 0 表示「上游明确说没命中」。

实测（同一条 3.4k 前缀连发两次）：

```
round 1  cached   0 / 3404   credits 0.3762
round 2  cached 3200 / 3404  credits 0.3762   ← 命中率 94%
流式同样成立：cached 2048 / 2204
```

### 7.3 空回/断流

`usage` 为空且没有错误时，写 `error_kind=empty_stream`（流式）或
`usage_missing`，并在 `diagnostic_json` 里留 `{"stream":…,"usage_missing":true}`。
宁可记一条异常账，也不要一条「成功但 0 token」的假账把两列糊住。

---

## 8. club 任务到底谁能置位（2026-12-15 实测，别再走弯路）

### 8.1 三条通道的结论

| 通道 | 实测结果 |
|---|---|
| **上游模型网关** `/openapi/model-gateway/v1/chat/completions` + `queryTaskKey` | 200，但状态**不动**（试过 body `taskKey` / `task_key` / +`scene`、header `x-scix-task-key` / `x-task-key`） |
| **上游桌面端点** `/bohrapi/.../scix/llm/chat/completions` + `x-scix-execution` | **400**：上游不接受执行上下文头（那个头只给本地网关用） |
| **客户端本地网关** `127.0.0.1:<port>/v1/chat/completions` + 自造 `x-scix-execution` | **400/404 `upstream_rejected`**：本地网关是 brain 的专用通道，`callId` 必须在 brain 内部注册过（`brainModelCalls`），外部伪造一律拒 |
| **客户端界面（真实交互）** | ✅ 22:54 在客户端对话框发一句话 → `bohrium_science_space_client` 立刻置 1（2000 光子） |

### 8.2 所以

- 客户端类任务（client / literature_reading / academic_writing / app）**只能靠客户端自己的界面流程**触发；
  上游没有任何「提交完成」的接口（`complete/done/finish/report/mark/event/trigger/submit/record/action/progress/award/credit/refresh/update/ping` 全 404）。
- 任务卡上的「去完成」是 `scix://` / `https://m.malink.cn/...` 深链 —— 那是把产品端拉起来，不是提交通道。
- Web 端任务由 `agent.bohrium.com`（云端会话）置位，跟 `bohrapi` 模型链无关。
- 免客户端能拿的：`daily-task/claim` 的可领项（`status=-1`）——已接进 `bohrium_daily_tasks`。

### 8.3 若要自动化客户端任务（需客户端在运行）

客户端是 Tauri + WebView2，带调试端口启动即可 CDP 驱动：

```powershell
$env:WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS='--remote-debugging-port=9333'
Start-Process "<install>\scix.exe"
# http://127.0.0.1:9333/json/list → page target: http://tauri.localhost/
```

要点（都踩过）：

- 侧栏项是 `<li>`，合成 `click()` 无效，必须用 `Input.dispatchMouseEvent` 发真实鼠标事件。
- 输入框 `[contenteditable=true]`，用 `document.execCommand('insertText')` + Enter 键盘事件即可发出。
- `DOM.setFileInputFiles` 前必须先 `DOM.enable`（否则 `Could not find node with given id`）。
- 这条路**会接管用户桌面**（起窗口、模拟点击），默认应当关闭，只在用户明确同意时按次执行。
