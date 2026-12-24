# admin/ 目录结构与平台隔离约定

> 2026-12-24 完成目录整理：根目录从 **108 个模块** 降到 **15 个**，
> 其余按职责进了 10 个分包 + 平台包。旧路径全部照常可用（见 §2）。

## 1. 现在的结构

```
admin/
├── server.py          # 入口：FastAPI app 装配
├── __init__.py        # 包初始化：资源守卫 + 旧路径懒重定向 + workbuddy 别名
├── db.py  config.py  models.py   # 配置 / ORM / 迁移
├── dtutil.py  humanize.py        # 无依赖小工具
├── docker_entrypoint.py          # 容器入口（compose 用 python3 -m admin.docker_entrypoint）
├── backend.py credential_codec.py turing_token.py     # workbuddy 旧路径兼容层
├── upstream_identity.py wb_login.py wb_paths.py       # 同上（sys.modules 别名）
├── _compat.py         # 旧路径 → 新分包的 meta_path 懒重定向（93 条）
│
├── accounts/      账号框架：account_health / account_onboarding / auth_locks /
│                  credential_expiry / post_login / account_tags / ban_recheck
├── jobs/          任务：scheduler / scheduler_service / jobrunner / managed_worker /
│                  schedule_claim / schedule_timing / keepalive_spread
├── routing/       选号与限流：pool / capacity_queue / gateway_limits / request_scheduling /
│                  selection_order / routing_policy / account_binding / model_*
├── networking/    出网：http_shared / http_keepalive / upstream_http / upstream_dispatch /
│                  upstream_errors / upstream_auth_guard / proxy_egress / proxy_pool / network
├── observability/ 观测：request_metrics / request_audit / request_payload / traffic_stats /
│                  stats_cache / rollup / retention / alerting / health / sentinel /
│                  loop_watch / process_memory / credit_journal / observation
├── access/        鉴权与入口治理：security / secret_box / session_store / ratelimit /
│                  client_ip / abuse_guard / ip_access / ip_activity / join_* / sms_budget /
│                  public_auth / invitation
├── clients/       本机客户端：client_profile / client_paths / client_identity / device_identity
├── media/         媒体与智能体：agent / media_service / mobile_stream / sse_frames / video_merge
├── runtime/       运行期：lifecycle / lifecycle_control / env_guard / env_sync /
│                  runtime_settings / maintenance / resource_guard / export_* / ui_updates /
│                  subprocess_quiet
├── billing_services/  计费：credits / money / billing
├── routers/       HTTP 路由（不动）
├── platform/      20 个平台包（workbuddy / trae / qoder / loomy / … / qwenwork）
│   ├── workbuddy/services/  growth_* / daily_activity / real_credits（已从根目录迁入）
│   ├── qoder/core/          dynamic_text（已从根目录迁入）
│   └── plugin.py            插件：zip 安装 / 卸载 / 启停 / 打包（见 docs/PLUGINS.md）
├── ui/  static/  data/      # 前端源码与构建产物、静态资源、数据文件
└── LAYOUT.md

<仓库根>/plugins/<id>/        # **用户安装的第三方插件**（不进 git，升级不覆盖）
```

> 平台包 = 插件：`plugins/<id>/` 会被追加进 `admin.platform.__path__`，
> 于是 `import admin.platform.<id>` 零改动可用；启停状态在 `platform_plugins` 表，
> **被停用的插件连 import 都不会发生**。

**依赖方向**：`routers/` 与 `platform/` → 各分包；分包之间只允许「上层用下层」
（`routers → routing/networking/observability/access…`，`platform → routing/networking/…`），
**不要**让分包反向 import `routers/`。

## 2. 旧路径为什么还能用

`admin/_compat.py` 用 `sys.meta_path` 做**按需**重定向（93 条），在 `admin/__init__.py`
的**最前面**装上：

```python
from admin.pool import POOL            # → admin.routing.pool
from admin import pool                 # → 同上
import admin.capacity_queue            # → admin.routing.capacity_queue
patch('admin.lifecycle.get_lifecycle') # → admin.runtime.lifecycle
python -m admin.scheduler_service      # → admin.jobs.scheduler_service（runpy 也支持）
```

不 eager import 任何模块，所以迁移是**纯文件移动**、行为零变化。什么时候把全仓
`from admin.X import` 改成新路径都行 —— 改完可以删掉 `_compat.py` 里对应的条目。

> 迁移时踩过的两个坑（已修）：
> 1. 重定向必须装在包初始化**最前面**，否则初始化期间出现的
>    `from admin import scheduler` 会「partially initialized module 'admin'」。
> 2. 模块迁进子包后，`Path(__file__).parent / 'data'` 会指到子包里 —— 资源仍在
>    `admin/data/`，所以 `upstream_errors.py` / `media_service.py` 改成 `parents[1]`，
>    `scheduler_service.py` 的仓库根改成 `parents[2]`。

## 3. 「禁用 / 删除平台」的隔离边界

### 3.1 四套开关（现状）

| 开关 | 位置 | 作用域 |
|---|---|---|
| `PlatformSpec.enabled`（静态） | `platform/registry.py` | 注册表过滤；只有 xingchi 动态赋值 |
| `system_settings.gateway:disabled`（运行期） | `platform/gateway_router.py` | 网关选路（3s 缓存） |
| `public_entry_config.platforms` | `access/public_auth.py` | 只管公开注册入口 |
| 哨兵暂停 | `platform/sentinel_router.py` | 只管熔断 |

`registry.get()` **不看任何开关** —— 这是「禁用了代码还在跑」的根因。

### 3.2 已补上的闸门

| 缺口 | 位置 | 修法 |
|---|---|---|
| 多候选重放链把被禁用平台重放并真的打上游 | `platform/dispatch.py` 候选表 / 重放链 | 都过 `_disabled_platforms()` |
| 任何新链路都可能再漏 | `platform/dispatch.py::_run_platform` | 打上游前的**最后一道硬闸**：命中禁用直接 403 `platform_disabled` |
| `/v1/models` 仍下发被禁用平台的模型 | `platform/models_router.py` | SQL 层过滤 + 禁用集合进缓存签名 |
| 定时任务不看禁用 | `jobs/scheduler.py::_platform_runner` | `_platform_disabled()` 命中即跳过；补种也不给禁用平台建 |
| 禁用名单读失败 = fail open | `platform/dispatch.py::_disabled_platforms` | 读失败**沿用上次成功值**（读不到 ≠ 没有） |
| 删掉 xingchi 目录后「解析备份」500 | `routers/accounts.py` | import 加容错 |
| workbuddy 6 个兼容 shim 无容错 | `admin/*.py` | 缺失时抛可读 ImportError；`__init__` 区分「平台被裁」与「装配失败」 |
| 启动期无条件 import 9 个平台的 public_auth | `access/public_auth.py` | 改懒加载 |

### 3.3 仍然存在、需要按计划整改的

1. `registry.get()` 不看开关：应新增 `registry.get_enabled(pid, db)`，
   并让 `load_gateway` / `load_platform_gateway` 在平台被禁用时要求显式 `allow_disabled=True`。
2. 启动钩子（`server.py` 的 xingchi 奖励补跑 / 余额维护 / 健康看门狗、marvis 出口闸门）
   仍无条件启动，应查禁用。
3. `routers/accounts.py::run_account_task` 的平台 if 链（`_refresh_one` 已统一走
   `account_ops().refresh`）。
4. `models.py` 里的 `XingchiRewardState/Event`、`lifecycle.py` 的 xingchi 排空豁免、
   `sentinel.py` 的各平台错误码表 —— 平台专属但仍在共享层。
