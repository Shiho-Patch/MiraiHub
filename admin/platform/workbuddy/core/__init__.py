"""WorkBuddy 实现层：凭证编解码、客户端会话、设备指纹、安装包与 asar 读写。

这一层**不含 HTTP 路由**，也不直接碰数据库表结构 —— 分工与其它平台一致：

    core/        纯实现：给账号 / 给路径，怎么读写客户端文件、怎么算版本号
    platform_gateway / services
                 状态：账号从哪来、选哪个号、额度怎么算
    routers/     出口：HTTP 端点、鉴权、平台选择

## 这里的三个「文件级」工具

  * `wb_install`  安装目录 / 版本号 / 风控配置的自动发现（带缓存，绝不抛异常）
  * `wb_asar`     纯标准库的 Electron asar 读取 / 解包 / 检索（不需要 Node/npm）
  * `wb_envcheck` 运行环境自检（只读 CLI：`python -m
                  admin.platform.workbuddy.core.wb_envcheck --json`）

它们原本散在仓库根目录 —— 只服务 WorkBuddy，却让 `admin/` 反向依赖根目录
（各处 `sys.path.insert(项目根)` 才能 import）。收进本包之后，`admin/` 内部
只用绝对包名引用，打包（PyInstaller `collect_submodules('admin')`）也不再需
要单独列 hiddenimports。
"""
