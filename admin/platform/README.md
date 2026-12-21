# 网关模块与调度维护

## 平台包

每个平台在 `admin/platform/<包名>/` 提供独立 Python 包。包的 `install()` 负责幂等注册 `PlatformSpec`。一个包可以注册多个区域，共用落库名。启动时 `loader` 发现直接子包，按包隔离加载失败。安装、卸载或修改 Python 模块后需重新启动网关进程以及单独运行的调度进程。

| 模块或声明 | 作用 |
| --- | --- |
| `gateway.py` 与 `PlatformSpec.gateway` | 处理上游请求 |
| `PlatformSpec.platform_gateway` | 提供账号操作、模型同步和任务执行器 |
| `ADMIN_ROUTERS` | 对外管理路由的模块名元组，默认为 `("accounts",)`。只挂载声明的模块，避免重复注册子路由 |
| `PUBLIC_MODEL_NAMES` | 落库平台到「原生 ID → 对外模型名」的映射。仅用于平台主动发布的名称 |
| `PLATFORM_ALIASES` | 旧平台选择器到公开平台 ID 的映射 |
| `SCHEDULE_META` | 任务名到（中文标题、默认间隔分钟）的映射。执行器仍由 `task_runners()` 声明 |
| `SUPERSEDED_TASKS` | 旧任务名到替代任务名的映射 |
| `lifecycle.py` | 按需实现 `mount(app)`、`validate()`、`startup()`、`after_migration()`、`probe_clients()`、`configure(done)`、`ready(done)`、`shutdown()` |
| `public_auth.py` | 自愿提供公开登录适配器。新增此模块前核实对外开放范围 |

账号鉴权、Key 绑定、区域、冷却和容量由各平台调用共享入口处理。聚合按原生 ID 与公开名识别同名模型，只有归一化能匹配的私有槽位留作兜底。明确指定平台、后缀或绑定平台的请求不参与跨平台重试。平台策略通过 `gateway_router` 设置。共用选号入口位于 `platform/shared.py`，平台有额外凭证过滤时可在过滤后调用 `choose_account`。

## 任务和连接

常驻调度按落库平台轮流处理。每个平台同一时间只派发一项定时任务，线程内建独立调度会话，执行前仍要认领并复核。手动执行和单轮命令保留同步语义。单账号的上游超时需要由平台客户端设置。批量处理可使用 `iter_account_batches` 和 `run_account_batch`，跨线程只传 ID。

`ADMIN_SCHEDULER_WORKERS` 默认 3，取值上限为 12，并按调度连接池总容量预留两条连接，最少保留一个工作线程。观察高峰期任务耗时与调度连接池等待后再调整。轮转游标、短期路由缓存和在途数均为进程内状态。

## 兼容与验证

`admin/_compat.py` 兼容已有的 Python 导入路径。新模块直接导入分类包。WorkBuddy 的代理、登录、成长任务、积分和媒体路由在平台包内。旧版账号导入、模型测速等共享管理接口还保留默认平台分支，移除对应平台后不能使用这些专属功能。移除平台目录不会删除历史账号、模型、任务或用量数据。

在仓库根目录运行 `python -m pytest tests/test_gateway_reliability_dispatch.py::PlatformRoutingRegression -q` 验证选路、热缓存、日志筛选和任务隔离。前端在 `admin/ui` 运行 `npm run typecheck`、`npm run test -- tests/platform-cascader.spec.ts tests/page-logs.spec.ts` 和 `npm run build`。
