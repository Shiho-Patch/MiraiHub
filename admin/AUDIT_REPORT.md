# admin 全栈工程审计报告

审计日期：2026-12-16  
范围：`admin/` 后端、平台调度与适配器、`admin/ui/` 前端  
环境目标：2 核、2 GB 内存

## 摘要

静态扫描确认了资源占用与调度诊断问题，并完成了兼容性范围内的修复。当前扫描未发现足以仅凭检索结果确认的 SQL 注入、目录穿越或未授权管理接口问题。高敏路由静态核对到管理员依赖，但这不替代运行时授权测试；上游 URL 的完整目的地址约束与所有平台适配器的错误路径仍需专门测试。

## 发现

### [中危，已修复] 主数据库连接池上限与 2 GB 目标不匹配

- 位置：[`admin/db.py`](./db.py#L32-L38)，`engine` 初始化
- 问题：原主池配置为 `pool_size=20`、`max_overflow=40`，单个进程最多持有 60 个连接。另有调度池和统计池；多 worker 或独立 scheduler 会继续增加总连接数。
- 修复：默认调整为 `pool_size=8`、`max_overflow=4`、等待上限 15 秒，并新增 `ADMIN_DB_POOL_SIZE` 与 `ADMIN_DB_MAX_OVERFLOW` 覆盖项。部署多 worker 时仍需按进程数核算数据库连接总上限。

### [中危] 账号轻量选项接口仍全量物化

- 位置：[`admin/routers/accounts.py`](./routers/accounts.py#L1193-L1197)，`account_options`
- 问题：查询投影字段较轻，但未分页且通过列表推导一次性构造所有账号响应。账号量增长时，数据库结果和 JSON 响应会同时驻留内存。
- 修复方案：确认调用方的全量选择需求后，增加兼容的分页/搜索参数或限制单次结果，并让前端按需加载。

### [中危，部分缓解] 模型限额页读取账号与聚合用量

- 位置：[`admin/routers/accounts.py`](./routers/accounts.py#L1494-L1525)，`model_limits`
- 问题：一次请求读取全部账号（延迟加载 `auth_json`）、全部当前作用域账号 ID、全部启用系统模型及按日聚合的用量。该接口响应需要全量汇总，账号与用量仍会按规模增长。
- 修复：ID 过滤集合改为只读取 `Account.id` 标量，避免第二次构造完整 ORM 对象。保留当前全量响应契约，因此账号、限额与日聚合结果仍非分页；更改响应分页需要 UI 和调用方契约调整。

### [低危，已修复] 播种状态查询把数据库故障报告成“无到期任务”

- 位置：[`admin/scheduler_service.py`](./scheduler_service.py#L246-L260)，`_count_due`
- 问题：原实现异常时返回 `0`，会把数据库不可用误报为无到期任务。
- 修复：异常时记录堆栈并返回 `None`，播种日志会明确标出查询失败。

## 已检查的实现与边界

- `admin/platform/dispatch.py` 的请求体预读按块执行大小上限检查，并在执行同步数据库操作处提供线程池封装。模型目录重建会 `.all()` 读取启用模型配置，缓存容量与刷新生命周期仍需结合模型数量进一步评估。
- `admin/platform/gateway_router.py` 的状态变更会触发缓存失效；循环导入降级分支存在静默 `pass`，应在后续改动中区分可忽略导入与实际失效。
- `admin/scheduler_service.py` 调度轮次和数据库会话有 `finally` 清理，轮次异常会记录堆栈；关闭会话失败被静默忽略。
- `admin/ui/package.json` 提供 `build`、`typecheck` 和 `test` 脚本。前端有少量 DOM HTML 渲染点，包含 DOMPurify 清理路径，需按数据来源审阅具体调用。
- 管理账号、Key、账单、代理及平台管理路由抽查到 `require_admin` 依赖；未完成对每个适配器路由的运行时权限与 IDOR 测试。
- 初扫中未把通用的 `except Exception`、`.all()` 或 HTTP 客户端创建本身直接列为漏洞。未逐一验证所有外部 URL 的 DNS/IP 重绑定、重定向及内网地址限制，也未用运行时用例覆盖全部凭证响应和日志脱敏路径。
- 账号选项接口仍返回全量轻量投影，模型限额接口仍按现有全量契约返回数据。建议后续在 UI 支持搜索/分页加载后再做端到端分页迁移。

## 验证结果

- `python -m py_compile admin/db.py admin/scheduler_service.py admin/routers/accounts.py`：通过。
- `python -m compileall -q -x 'node_modules|\\.git' admin`：通过。第一次未排除 `admin/ui/node_modules` 的尝试遍历了前端依赖目录并被中断，之后排除依赖目录完成。
- `tests/test_model_limits.py::RoutingTests::test_management_snapshot_has_no_secret_and_gateway_only_usage`：通过。
- `tests/test_database_isolation.py tests/test_connection_recovery.py`：17 项通过，1 项失败。失败测试需要 Git 历史标签 `1.0.2`，当前仓库没有该标签。
- 组合筛选 `tests/test_model_limits.py tests/test_gateway_reliability_dispatch.py -k "model_limits or account_options"`：25 项通过、51 项失败、27 项跳过。筛选也选中了账号池轮询和跨协议转发测试，失败集中在当前工作树的调度/代理测试路径；单独的模型限额管理快照测试通过。
- 全仓 `python -m pytest -q`：pytest 捕获清理时报 `ValueError: I/O operation on closed file`，没有生成测试汇总。改用 `-s` 后能继续运行，但测试进程输出了依赖外部 SSH 公钥认证、实时服务可访问和登录态的失败，未取得可信的全仓通过结论。
- `admin/ui` 未修改，未运行前端构建。

## 阶段结论

Phase 1 报告、Phase 2 的连接池和调度诊断修复、Phase 3 的限额页重复 ORM 物化优化均已完成。全量分页因会改变现有全量 API 行为而未实施。安全审计结论限于静态检查和当前可运行测试，运行时 IDOR、SSRF 与全量凭证脱敏测试仍未覆盖。
