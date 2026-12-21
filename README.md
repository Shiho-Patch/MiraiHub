# MiraiHub

> **把多个上游平台，聚合成一个标准的 OpenAI 兼容网关。**

一个 API Key，调用多家上游；一套协议，覆盖所有模型。
自带账号池、配额计费、风控哨兵与实时监控 —— 开箱即用，不需要外部中间件。

当前版本 **v1.1.6** · Windows / macOS / Android / Docker

![MiraiHub 概览](assets/screenshots/overview.png)

---

## 它解决什么问题

手上有好几家平台的账号和额度，但它们：

- 协议各不相同（有的只认 Chat Completions，有的只认自己的私有端点）
- 额度各自到期，用不完就作废
- 单号容易被限流，多号又要自己管轮转
- 客户端只支持一种协议，换个平台就得换工具

**MiraiHub 的做法：把它们全部收进一个网关，对外只暴露标准协议。**

```
                     ┌──────────────────────────────┐
   你的客户端         │          MiraiHub            │      上游平台
  ─────────────      │  ┌────────────────────────┐  │   ──────────────
  OpenAI SDK   ──►   │  │  /v1/chat/completions  │  │──► WorkBuddy
  Anthropic    ──►   │  │  /v1/responses         │  │──► Trae（国内 / 国际）
  Codex CLI    ──►   │  │  /v1/messages          │  │──► Qoder（国内 / 国际）
                     │  └────────────────────────┘  │──► Loomy
                     │   统一鉴权 · 选号 · 计费      │──► 小浣熊 / CodeArts
                     │   调度 · 重试 · 记账 · 监控    │──► MiniMax / WPS 灵犀
                     │                               │──► Marvis / KroWork / AStudio / Codar
                     └──────────────────────────────┘
```

对外**只有一套 Key 和一套协议**；对内自动选平台、选账号、换号重试、按倍率记账。

---

## 管理后台

Vue 3 + Vite 单页应用，**25 个页面 / 9 个分组**，深浅两套主题，全程离线可用（字体、图标、图表库都打进包里）。

| 分组 | 页面 |
|---|---|
| 概览 | 概览 · 风控哨兵 · 数据看板 |
| 平台 | 平台管理 · 平台网关 |
| 账号 | 账号池 · 积分到期 · 积分流水 · 成长计划 |
| 调用 | 使用记录 · 用量日志 · API Keys · IP 管理 |
| 配置 | 模型配置 · 模型广场 · 分组管理 · 定时任务 |
| 接入 | 客户端参数 · 同步设置 · 预警管理 |
| 智能体 | 智能体（生图 / 生视频对话） |
| 公开入口 | 公开注册入口（邀请链接、文案、平台开关） |
| 系统 | 设置 · 出口代理 · 更新与备份 |

访问 `/admin` 即可。只有一个入口 —— **旧的手写 JS 控制台已在 v1.1.6 完全移除**，
`?ui=v1` 与 `MIRAIHUB_CONSOLE` 开关一并下线，`/admin/v2/*` 只保留 301 兼容跳转。

![账号池](assets/screenshots/accounts.png)

---

## 核心玩法：网关就是一个可扩展的平台容器

MiraiHub 不是「写死几个平台的代理」，而是**一个可以不断往里加平台的网关容器**。

### 加一个平台要做的事

```
admin/platform/<你的平台>/
  __init__.py            登记 PlatformSpec（id / 标签 / 网关入口 / 存储平台 / 区域 / 动作声明）
  gateway.py             实现转发（chat / responses / messages / models / balance）
  platform_gateway.py    实现管理契约（账号池操作 / 任务 / 客户端探测 / 用量）
  core/                  纯协议层（上游客户端 / 指纹 / 目录 / 协议转换）
  services/              状态层（选号 / 额度 / 记账 / 目录同步）
  routers/               /api/<平台>/* 后台接口
  public_auth.py         （可选）公开注册入口适配器：声明 modes + begin/poll
```

**框架层不用改一行。** 这是刻意的设计约束：

| 问题 | 是 → | 否 → |
|---|---|---|
| 它认识具体平台吗？（代码里出现平台名） | 平台模块 | 框架层 |
| 新增平台时要改它吗？ | 平台模块 | 框架层 |
| 删掉某个平台后它还成立吗？ | 框架层 | 平台模块 |

违反这条边界的典型后果：加平台时碰坏了已有平台；一个平台被封，其它平台跟着挂；想删掉某个平台，发现逻辑散落在十几个文件里。

### 已经有完整的方法论文档

`admin/platform/skill/` 是一份**可直接交给 AI 或新人执行**的接入规范：

| 文档 | 解决什么 |
|---|---|
| [SKILL.md](admin/platform/skill/SKILL.md) | 职责边界、目录结构、Gateway 契约、**架构真相（谁是主网关）** |
| [ONBOARDING.md](admin/platform/skill/ONBOARDING.md) | 新平台接入全流程 |
| [ENDPOINT-FIRST.md](admin/platform/skill/ENDPOINT-FIRST.md) | **先定端点再谈参数** —— 4023「模型不存在」其实是端点错了 |
| [PKCE-AUTH.md](admin/platform/skill/PKCE-AUTH.md) | 浏览器授权登录（PKCE）通用骨架 |
| [FIXED-BUGS.md](admin/platform/skill/FIXED-BUGS.md) | **30+ 条真实 bug 档案**，每条都有现象 / 根因 / 修法 / 验证 |
| [BILLING.md](admin/platform/skill/BILLING.md) | 倍率与积分口径 |
| [CAPABILITY-MATRIX.md](admin/platform/skill/CAPABILITY-MATRIX.md) | 各平台能力对照（流式 / 工具 / 推理 / 图片） |

配套脚本：

```bash
python admin/platform/skill/scripts/recon.py            # 侦察一个平台
python admin/platform/skill/scripts/probe.py            # 探针验证端点
python admin/platform/skill/scripts/scaffold.py         # 生成平台骨架
python admin/platform/skill/scripts/verify_platform.py  # 接入后验收
```

> **这套文档的价值**：`FIXED-BUGS.md` 里每一条都是踩过的坑。
> 比如「某模型客户端能调、网关调不通」，抱着错误端点试了 20 多种参数组合全失败，
> 最后发现**根因是客户端根本不用那个端点**。先读它，能省掉几天。

---

## 特色功能

### 🛡 风控哨兵

实时盯住每一个账号的失败信号，**在账号被封之前先撤**。

- 按错误码聚合（限流 / 鉴权失效 / 模型不存在 / 内容拦截 / 上游端点下线）
- 命中阈值自动熔断该账号，冷却期内不再被选中
- 平台级暂停：止损时不消耗额度、不打上游
- 受影响账号明细 + 剩余冷却时间

![风控哨兵](assets/screenshots/sentinel.png)

### 🎯 多平台调度策略

同一个模型在多个平台都有时，按你选的策略决定落到哪：

| 策略 | 适合场景 |
|---|---|
| **优先级** | 主力平台 + 兜底平台 |
| **额度优先** | 避免某个平台先被耗干 |
| **到期优先** | 先把即将作废的额度用掉 |
| **吞吐优先** | 按当前在途请求数分摊，降低排队延迟 |
| **轮转 / 随机** | 均匀分摊 |

策略可随时切换，**对新会话生效**；已有会话保持粘性，不会中途换平台。

![平台网关与调度策略](assets/screenshots/gateway.png)

### 🔑 精细化 Key 管理

一个 Key 可以限制到「只能用某几个模型 / 只能走某个平台 / 只能用某几个账号」：

```
分组（group）              → 限定可用模型集合
平台绑定（platform）       → 只能走这一个平台
多账号绑定（account_ids）  → 只能用这几个账号
并发 / 频率上限            → 独立于全局配额
聚合开关（aggregate）      → 是否参与自动选平台
```

配置存进去 *不等于* 生效 —— 每条都有对应验证项（见 skill 的 §7.1）。

![API Key 管理](assets/screenshots/keys.png)

### 🖼 模型广场

把「哪个模型现在能调、稳不稳、多少钱」摊在一屏里：按时段画可用性时间轴，
按请求数 / 价格 / 吞吐 / 成功率排序，还能一键筛出今天挂过的模型。
数据来自 rollup 汇总与原始日志，缺数据时明确标注来源，不编数字。

![模型广场](assets/screenshots/market.png)

### 🤖 智能体

后台内置一个对话工作台，可以直接用池子里的模型生图、生视频：

- 提示词预设模板（写实摄影 / 日系插画 / 电影感 / 产品级 / 海报 / 国风水墨 …）
- 草稿一键「增强」成完整创作提示词
- 长视频分段：给目标总时长，自动规划分镜
- 产物带下载入口与本次积分消耗

![智能体](assets/screenshots/agent.png)

### 🔁 三协议互通

| 端点 | 协议 |
|---|---|
| `/v1/chat/completions` | OpenAI Chat Completions |
| `/v1/responses` | OpenAI Responses |
| `/v1/messages` | Anthropic Messages |
| `/v1/models` · `/v1/balance` | 模型目录 / 余额 |

上游不管支持哪种，网关负责转换。**工具调用（`tool_calls`）在三条协议上都完整透传** ——
这一点是硬要求：丢了客户端就只收到一个「该调工具了」的空收尾，任务直接卡死。

### 💓 保活帧：必须是 data 帧，不能是 SSE 注释

上游排队或慢思考时，网关每 8 秒往流里补一帧保活。这一帧**必须**是合法的
data 帧（Chat Completions 用空增量 chunk，Anthropic 用 `event: ping`），
不能是 `: ping` 这种 SSE 注释。

原因：注释行在 SSE 规范里只是调试信息，标准客户端解析器（OpenAI SDK、
Claude Code、DeepSeek Harness 等）会直接丢弃、**不产生事件**。事件不产生，
客户端维护的「流空闲超时」就不会被重置 —— 上游明明一直在思考，客户端仍会
在 idle 超时后掐断整条流，表现为「任务跑到一半突然断」。

回退开关 `MIRAIHUB_KEEPALIVE_DATA_FRAME=0` 可改回旧的注释帧（仅在排查客户端对
空增量帧的兼容问题时使用；代价是保活不再重置 idle 计时器）。

### 📊 实时监控与准确计量

- **用量日志**：每次调用的模型、账号、TTFT、TPS、token、积分
- **TTFT / TPS 口径对齐 DeepSeek Harness**：
  - `TTFT` = 首个**正文** token（不是首个思考事件）
  - `TPS` = `completion_tokens / (latency - ttft)` —— **解码段**而不是整段
  - 非流式上游算不出速度时显示「—」，不编造数字
- **真流式转发**：上游来一帧就转一帧，不做「读完整个响应再切块」的伪流式

![用量日志](assets/screenshots/logs.png)

### 🎁 公开注册入口

给协作者一条邀请链接，他们自己连账号进池子，不需要登后台：

- 平台级开关 + 文案自定义（标题 / 副标题 / 说明 / 页脚，带字数上限）
- 手机号验证码、扫码授权、**官方登录接力**（WorkBuddy 的官方授权页）三种方式
- 邀请码绑定、票据时效、单 IP 限流与总闸

### 💻 桌面版 / Android

- **Windows / macOS 桌面版**（pywebview）：双击即用，内置托盘与版本更新
- **Android**：同一套后端与前端（WebView 直接加载 `/admin`），原生桥接提供
  重启本地服务、通知设置、电池优化、自启动、导出文件保存

---

## 快速开始

### 方式一：桌面版（最省事）

从 [Releases](https://github.com/xiaofan6ya/MiraiHub/releases) 下载
`miraihub-<version>-windows-x64.exe`，双击运行。

首次启动会自动创建数据目录、生成管理员密码，并打开工作台。

### 方式二：源码运行

```bash
git clone https://github.com/xiaofan6ya/MiraiHub.git
cd MiraiHub
pip install -r requirements.txt
cp .env.example .env        # 至少设置 ADMIN_PASSWORD
python main.py
```

启动后：

- 管理后台 `http://127.0.0.1:8790/admin`
- 网关入口 `http://127.0.0.1:8790/v1`

> 数据与日志默认在项目目录下的 `data/` 与 `logs/`。
> 数据库支持 SQLite（默认）与 MySQL（`ADMIN_DATABASE_URL`）。

前端源码在 `admin/ui`，打包时会自动 `npm run build`；手动改前端后执行
`pnpm build`（Node 20.19+），否则 `/admin` 会 404 并在日志里提示未构建。

### 方式三：Linux Docker 部署

安装 Docker Engine 和 Compose 插件后执行：

```bash
git clone https://github.com/xiaofan6ya/MiraiHub.git
cd MiraiHub
umask 077
printf 'ADMIN_USERNAME=admin\nADMIN_PASSWORD=%s\nADMIN_JWT_SECRET=%s\n' "$(openssl rand -hex 16)" "$(openssl rand -hex 32)" > .env.docker
cat .env.docker  # 查看并保存自动生成的后台密码
docker compose --env-file .env.docker up -d --build
docker compose --env-file .env.docker ps
docker compose --env-file .env.docker logs --tail=100 admin
```

访问 `http://服务器IP:8790/admin`，使用 `.env.docker` 的用户名和密码登录。
放行 TCP 8790；公网部署建议配置 HTTPS 反向代理（并把代理地址加入 `ADMIN_TRUSTED_PROXY_IPS`）。

国内网络构建较慢时，可给基础镜像与 pip 换源后再构建（参数以 Dockerfile 顶部注释为准）：

```bash
docker compose --env-file .env.docker build \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple admin
docker compose --env-file .env.docker up -d
```

默认只运行**一个 admin 容器**，包含 Web UI、多账号网关与定时任务。SQLite 保存在
`admin_data` 命名卷（容器内 `/data/workbuddy.db`），限流使用进程内存，无需另装
MySQL 或 Redis。保持单 worker，使账号租约、短信出口限流与调度任务共享状态。

升级执行 `git pull`，再执行 `up -d --build`。`docker compose down` 保留数据，
**不要添加 `-v`**。管理台的「更新与备份」可以检查 GitHub 正式版本、查看
Docker/Linux 升级命令，并下载经过完整性校验的 SQLite 在线备份。

也可以从命令行备份：

```bash
docker compose --env-file .env.docker stop admin
docker compose --env-file .env.docker cp admin:/data/. ./backup-data/
docker compose --env-file .env.docker start admin
```

---

## 用起来

### 0. 确认模型目录

后台 →「模型配置」里同步上游模型目录、设倍率、按平台调整展示名与上下文长度。
**没配的模型对客户端不可见** —— 客户端只看到这张表里启用的部分，这也是控制
「哪些模型能被调」的总开关。

![模型配置](assets/screenshots/models.png)

### 1. 导入账号

后台 →「账号池」→ 按平台添加。每个平台可以放多个账号，网关自动轮转。

添加方式由平台能力声明决定（`/api/platforms` 的 `actions` / `supports_local_scan`）：

| 方式 | 说明 |
|---|---|
| 手机号验证码 | 平台支持短信登录时出现 |
| 授权登录 | 扫码 / 设备码 / 浏览器回调 / 官方登录接力 |
| 扫描本机 | 服务端读本机登录目录（桌面版最方便） |
| 导入 | 粘贴凭证、批量 JSON、跨实例档案迁移 |

账号行支持重新登录（保留 Key 绑定与历史）、导出登录态、健康检查、模型额度与冷却查看。

### 2. 创建 Key

后台 →「API Keys」→ 新建。精细化配置见上文「精细化 Key 管理」。

Key 可以单独限制来源 IP、并发、可用模型与账号；被共享出去的 Key 还能按
设备标识封禁。

### 3. 调用

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8790/v1",
    api_key="sk-你的Key",
)

resp = client.chat.completions.create(
    model="deepseek-v4.1-flash",      # 不带后缀 = 自动选平台
    messages=[{"role": "user", "content": "你好"}],
)
print(resp.choices[0].message.content)
```

**指定平台**（在模型名后加后缀）：

```python
model="deepseek-v4.1-flash-trae-cn"   # 只用 Trae 国内版
model="deepseek-v4.1-flash-loomy"     # 只用 Loomy
```

**Anthropic 协议**：

```python
import anthropic

client = anthropic.Anthropic(base_url="http://127.0.0.1:8790", api_key="sk-你的Key")
```

### 4. 看它跑得怎么样

- 「概览」：今日流量、成功率、各平台余额与 token 构成
- 「用量日志」：每次调用的明细 + 实时刷新 + 按 IP / Key / 模型下钻
- 「风控哨兵」：进行中的请求、平台健康、自动熔断
- 「使用记录」：按平台 / 模型 / Key / 端点的用量分布
- 「积分到期」：哪些额度快作废，配合「到期优先」策略消化

![积分到期](assets/screenshots/credits.png)

---

## 支持的平台

| 平台 | 标识 | 说明 |
|---|---|---|
| WorkBuddy | `workbuddy` | 内置默认平台；手机号登录 + 官方登录接力 |
| Trae | `trae-cn` / `trae-intl` | 国内版与国际版独立凭证 / 目录；设备码授权 |
| Qoder | `qoder` / `qoder-intl` | 设备轮询授权，任意设备可授权 |
| Loomy | `loomy` | 按 token 计量；手机号登录 + 邀请码 |
| 小浣熊 | `raccoon` | 按 token 计量；小程序扫码授权（服务端领码，不开浏览器） |
| CodeArts | `codearts` | 华为云 CodeArts，每日签到领权益 |
| MiniMax Code | `minimax` | Anthropic Messages 上游；设备授权 |
| WPS 灵犀 | `wps-lingxi` | 服务端领码 + 手机 WPS 扫码（不开浏览器）；桌面 agent-runtime 通路 |
| 腾讯 Marvis | `marvis` | 扫码授权 + 回调贴回；qimei 设备指纹 |
| KroWork | `krowork` | 手机号验证码登录 |
| AStudio | `astudio` | 讯飞 Astron Studio，OpenAI Responses 网关；手机号 + 短信验证码授权（极验滑块嵌在面板里，不开浏览器），浏览器授权作为兜底 |
| 科搭 Codar | `codar` | SpeedAI 科搭，OpenAI + Claude 双协议 |

接入新平台请读 [admin/platform/skill/SKILL.md](admin/platform/skill/SKILL.md)，
**不要改 `admin/` 根目录的文件**。

---

## 目录结构

```
MiraiHub/
├── main.py                  启动入口（管理后台 + 网关同进程）
├── admin/                   框架层 —— 网关本体
│   ├── routers/proxy.py     /v1/* 实现（鉴权 / 选号 / 重试 / 记账）
│   ├── platform/            平台容器
│   │   ├── registry.py      PlatformSpec 注册表 + 选择器解析
│   │   ├── dispatch.py      /v1/* 分叉中间件（唯一的平台判断点）
│   │   ├── gateway_router.py 跨平台调度策略
│   │   ├── sentinel*.py     风控哨兵
│   │   └── <各平台>/        单个平台自成一个目录（可整目录删除）
│   ├── ui/                  ★ 管理后台前端（Vue 3 + Vite，25 页）
│   │   ├── src/             源码（pages / components / api / stores / i18n）
│   │   └── dist/            构建产物（打包时生成，不入库）
│   ├── static/              旧控制台时代的 vendor 资源（正在淘汰）
│   └── server.py            FastAPI 应用装配（/admin、/api、/v1 都在这里挂）
├── desktop/                 Windows / macOS 桌面版（pywebview）
├── android/                 Android 壳（WebView 加载 /admin + 原生桥接）
├── scripts/                 构建与运维脚本
├── tests/                   回归用例（含 tests/manual 下的手工探测脚本）
└── admin/platform/skill/    ★ 平台接入方法论（先读这个）
```

> **`admin/` 就是网关本体。** 它不是某个平台的附属：
> `/v1/*` 由 `admin/routers/proxy.py` 实现，`workbuddy` 只是内置默认平台
> （它的上游地址恰好是某个外部域名）。详见 skill 的 §2.5。

---

## 配置

主要环境变量（完整列表见 `.env.example`）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `ADMIN_HOST` / `ADMIN_PORT` | `0.0.0.0` / `8790` | 监听地址 |
| `ADMIN_DATABASE_URL` | `sqlite:///data/miraihub.db` | 数据库；MySQL 用 `mysql+pymysql://...` |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | — | 管理后台账号 |
| `ADMIN_JWT_SECRET` | 自动生成 | 会话签名密钥 |
| `ADMIN_GATEWAY_REQUEST_TIMEOUT` | `300` | 单请求端到端硬上限（秒） |
| `ADMIN_STREAM_IDLE_TIMEOUT` | `300` | 上游读空闲上限，**必须 ≥ 总时限** |
| `ADMIN_POOL_MAX_IN_FLIGHT` | `3` | 单账号并发上限（真正的背压手段） |
| `ADMIN_GATEWAY_MAX_CONCURRENT` | `4` | 全局并发上限 |

> 超时相关的两个值**必须一起看**：读空闲小于总时限时，上游会先于总时限掐断流，
> 客户端只看到半截内容，很难与上游故障区分。

---

## 常见问题

**Q：调用报「模型不存在」，但官方客户端能用？**

先读 [ENDPOINT-FIRST.md](admin/platform/skill/ENDPOINT-FIRST.md)。
多半不是模型名错，而是**端点错了** —— 某些平台的 Agent 类模型必须走专门端点，
走通用端点的错误码恰好是「模型不存在」，极具误导性。

**Q：任务跑到一半停了，只有思考没有下文？**

90% 是 `max_tokens` 太小，思考链把预算吃光，导致正文被截。
推理型模型需要按输入复杂度给足预算（见 FIXED-BUGS 五·补9）。

**Q：TPS 显示「—」？**

非流式上游无法测出解码速度，显示「—」是设计如此 —— 不给假数字。
若明明是流式却没数据，检查是否真的做了流式转发（见 FIXED-BUGS 五·补13）。

**Q：后台打开是 404 或者白屏？**

前端没构建。在 `admin/ui` 下执行 `pnpm build`（或 `npm run build`），
产物会生成到 `admin/ui/dist`。日志里会有一条「后台前端未构建」的 warning。

**Q：改了配置不生效？**

1. 确认服务真的重启了（`main.py` 会拉子进程，只 kill 父进程无效）
2. 部分配置有缓存，详见 FIXED-BUGS 1.3

**Q：Android 上少了「重启服务」之类的设置？**

那批能力在「设置 → Android 本机」卡片里，只在 APK 的 WebView 内渲染
（需要在 `window.WBAndroid` 桥接存在时才会出现）。

**Q：VPS / Docker 部署后，星驰的「浏览器登录抓取 / 随机注册」打不开，或一直停在等待？**

这两条入口要在**服务端**拉起带界面的 Chromium 让人手动登录/点注册（登录态也
落在那台机器的浏览器里）。纯 VPS / 容器没有可见桌面，窗口没法操作。请改用
「添加账号 → 导入账号 / 手动添加」，把在本机浏览器登录星驰后拿到的凭据 JSON
（`email`、`refresh_token`、`access_token`，可选 `key` / `key_id` / `group_id`）
粘进 MiraiHub 入库。Docker 镜像自带 `chromium` 与 `xvfb`，所以「批量注册」和
Marvis 的浏览器扫码授权可以在虚拟显示里自动跑完，不需要桌面；在无头服务端
点「浏览器登录抓取」会立刻收到明确报错，不再空等 5 分钟。

---

## 许可

见 [LICENSE](LICENSE)。
