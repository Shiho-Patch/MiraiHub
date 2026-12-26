# 小浣熊（Raccoon）平台接入

MiraiHub 的小浣熊平台模块。上游是 [xiaohuanxiong.com](https://xiaohuanxiong.com)
的 LLM 网关，走标准 OpenAI 协议，凭证是一张 HS256 JWT。

## 快速开始

```powershell
# 1) 装依赖
pip install -r requirements.txt

# 2) 配 .env（后台登录口令必填，源码版不再有默认 admin/admin123）
#    ADMIN_USERNAME=...
#    ADMIN_PASSWORD=...
#    ADMIN_JWT_SECRET=<随机串>

# 3) 启动
python main.py
```

打开 `http://127.0.0.1:8790/admin` → 平台切换条里会多出「小浣熊」。

## 导入账号

客户端把登录态写成**明文** `auth.json`
（`~/.office-raccoon/agent/config/auth.json`，IAM JWT + office_identity），
所以**支持本机扫描**。三条路都能入库：

| 入口 | 做什么 | 接口 |
|---|---|---|
| 扫描本机 | 读客户端 `auth.json`，摆出可导入项，勾选后入库 | `GET /api/raccoon/scan-local` → `POST /api/raccoon/import-local` |
| 导入文件 | 选本地 `.json` / `.jsonl` / `.txt`（可多选、可拖放），自动识别 UTF-8 / GBK / BOM | `POST /api/raccoon/import` `{"text": ...}` |
| 授权登录 | 官方 IAM 小程序扫码，免客户端 | `POST /api/raccoon/auth/begin` + `/auth/poll` |

> 历史备注：PR #9 曾判定「登录态在 Electron LevelDB 里，扫不出来」，
> 逆向 `boxAgentAuthFile.js` 后确认那是旧版结论 —— 现行客户端就是明文 JSON。
> 代码里若还有 `supported: false` / `electron_leveldb` 字样，那是过期注释。

`import` 接受三种形态：

```http
POST /api/raccoon/import
{"records": [ {agent2api 导出的对象}, ... ]}   # 批量
{"credential": {单条}}                          # 单条
{"text": "<整段粘贴，JSON / JSONL / 裸 JWT 都行>"}  # 文件内容也走这个字段
```

## 导出账号

```http
GET /api/raccoon/export?mode=backup   # 含明文 token，可原样再导入（往返一致）
GET /api/raccoon/export?mode=plain    # 移除 access/refresh token，只给清单
```

控制台的「导出」按钮会把结果落成 `raccoon-backup-YYYYMMDD-HHMM.json`，
两种模式都在弹窗里选。

导入后**自动做两件事**：探一次积分余额（避免「导入成功但根本不能用」），
同步模型目录进 `model_configs`（否则 `/v1/models` 是空的，而调用却是通的）。

## 上游契约

| 用途 | 端点 | 鉴权 |
|---|---|---|
| 对话 | `POST {llm}/chat/completions` | `Authorization: Bearer <JWT>` |
| 模型目录 | `GET {llm}/model_catalog` | 同上 |
| 积分 | `GET {origin}/api/web/points/v1/balance` | 同上 |
| 权益 | `GET {origin}/api/web/auth/v1/entitlement_info` | 同上 |
| 续期 | `POST {origin}/api/web/auth/v1/refresh` | 同上 |

- `{llm}` = `https://xiaohuanxiong.com/api/web/llm/v2`
- `{origin}` = `https://xiaohuanxiong.com`
- JWT：`iss=xiaohuanxiong.com/iam`，`sub=pu-...`（就是账号 id）

环境变量可覆盖（联调指向本地 mock 用）：
`ADMIN_RACCOON_LLM_BASE_URL`、`ADMIN_RACCOON_ORIGIN`。

## 踩过的坑（都是实测）

**① `/model_catalog` 的 `visible=false` 不代表不能用。**
第一版按 `visible` 过滤 `/v1/models`，结果返回空列表 —— 而
`raccoon-090dd3` 这些 `visible=false` 的模型**对话是通的**。
`visible` 只是客户端要不要放进下拉框。现在全部返回，用字段标注可见性。

**② `/v1/models` 走的是聚合目录，不是平台 handler。**
`dispatch.py` 里 `/v1/models` 在**没有显式选择器**时会跨平台聚合，
数据源是 `model_configs` 表。所以平台必须把目录同步进库，否则客户端看到空清单。
`dispatch` 层一行没改，靠导入时调用框架已有的 `_do_sync_models` 解决。

**③ 业务错误藏在 HTTP 200 里。**
上游信封是 `{code, message, data}`，`code != 0` 时 HTTP 可能仍是 200。
`client.unwrap()` 统一拆信封并按 `code` 分类成 auth / quota / rate / model，
这样 admin 的冷却与哨兵逻辑不用为小浣熊写特例。

**④ refreshToken 与 accessToken 同值。**
50 条样本 100% 相同，说明是「同票自续」。续期只能推迟 `exp`，
被吊销的会话救不回来 —— 必须回官方客户端重新登录。返回里已写清楚。

**⑤ 上游原生支持 tool_calls / role=tool / developer / 图片（2026-12-26 修正）。**

旧注释有两条判断是**错的**，用「暗号法」在真机上逐项验证过
（把要验证的能力做成唯一能决定答案的条件，特性被丢弃就必然答错）：

| 旧断言 | 实测 | 证据 |
|---|---|---|
| 上游只认 system/user/assistant | `developer` 生效 | 暗号 ZQ7 答对 |
| tool 必须降级成 user 文本 | 原生 `role=tool` 生效 | 暗号 42 答对 |
| 图片必须丢弃（只有 chat 模型） | `image_url` 生效 | 左红右蓝答对，prompt_tokens 222 |

降级的代价是实打实的：模型拿不到 `tool_call_id`，只能靠文本猜是哪次
调用的结果 —— agent 多轮任务里会重复调同一个工具。现在**保真透传**，
图片按模型 `tags` 里的 `vision` 决定放不放（11/13 个模型有该 tag）。

**⑥ 模型的能力档位并不整齐，必须按模型收敛（2026-12-26）。**

`/model_catalog` 里各模型的 `params.raccoon_thinking.display_levels` 不同：

```
sn-sensenova-6-9-flash       level_1, level_3, level_5
sn-sensenova-6-8-flash-lite  level_1, level_2, level_4, level_5
sn-minimax-m4                全五档
```

给模型传它没列的档位（如给 sensenova-6-9 传 `level_2`）上游**不报错**，
会静默按最接近的档位跑 —— 用户选「低思考」实际拿到未知强度，计费也对不上。
所以按模型真实集合收敛（向上就近取；`off` 只在 `can_disable` 为真时保留）。

**⑦ 200109 是「账号被临时限制」，不是普通限流（2026-12-26）。**

连续几十次对话后，同一账号所有 chat 请求变成：

```json
HTTP 429 {"error":{"code":200109,
          "message":"检测到异常调用行为，当前账号已被临时限制使用 [200109]",
          "type":"rate_limit_error"}}
```

而**同一时刻**目录与积分接口仍是 200 —— 凭证有效、只有对话侧按账号被封。
旧分类把它当 `rate`，冷却 600 秒后选号又把它选进来、再撞一次，反复转世。
现在独立成 `banned`，冷却 6 小时，且错误文案明确说是账号级问题、换号可解。

**⑧ 批量导入会打进上游限流（2026-12-26）。**

`import` 允许多达 500 条，每条探活要打 2 次上游（目录 + 积分）。原实现
16 路并发、毫无间隔，不到十秒就能打出上千次请求，把出口 IP 打进 429 ——
**导入成功但紧接着真实对话全部失败**。现在并发降到 8，且任一请求撞到
限流就整体串行化减速；限流结果标 `throttled`（不判失效、不禁用）。

## 已验证

12 项端到端全部通过（源码版，干净库）：

```
raccoon 已注册 / 导入 50 条 / 模型目录同步 9 个 / 账号池 50 条 / 额度写回
创建 Key / /v1/models 9 个 / 对话真实打通 / 流式 SSE / Anthropic /v1/messages
分段健康检查（token/jwt/models/points）
```

2026-12-26 优化后新增回归覆盖（`tests/test_raccoon_*.py`，77 项全绿）：

```
test_raccoon_message_fidelity.py   tool_calls/role=tool/图片/档位收敛/请求路径零 IO
test_raccoon_account_ban.py        200109 分类与 6h 冷却
test_raccoon_import_throttle.py    导入并发降档与限流减速
test_platform_smoke.py             /v1/messages、/v1/responses、chat 流式冒烟
```

真机端到端也验证过（不是 mock）：带图答对左右颜色、工具调用读出暗号 42、
流式 `include_usage` 能拿到 usage 帧。

## 目录

```
admin/platform/raccoon/
  __init__.py            平台声明 + install()
  gateway.py             /v1/* 转发（chat / responses / messages / models / balance）
  platform_gateway.py    Gateway 契约（账号池 11 项 / 任务 / 探测 / 概览卡片）
  core/endpoints.py      端点表 + env 覆盖
  core/client.py         HTTP 客户端 + 信封拆解 + 错误分类 + 流式句柄
  core/paths.py          客户端路径表（仅用于「装没装」探测）
  services/accounts.py   凭证归一 / 账号池 / 额度 / 目录同步
  services/tasks.py      保活 / 过期清扫
  routers/accounts.py    /api/raccoon/*
```

## 明确的「不支持」

按契约要求，做不到的事返回 `supported: false` 而不是伪造成功：

| 能力 | 状态 | 原因 |
|---|---|---|
| 本机扫描 | ✅ | 读 `~/.office-raccoon/agent/config/auth.json`（明文 IAM JWT） |
| 导入 / 导出文件 | ✅ | JSON / JSONL / TXT，备份可原样回灌 |
| 签到 | ❌ | 上游没有签到接口 |
| 写回客户端 | ❌ | 会篡改用户客户端登录态，风险高且无必要 |
