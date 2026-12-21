# AStudio 浏览器授权（本地授权网关）

> 目标：点一次「浏览器授权登录」，用户在自己看得见的窗口里登录完，账号自动进池子，
> **全程不复制 Cookie**。

## 为什么不能走「官方回调」

AStudio 的登录态是 `agent.xfyun.cn` 上的网页会话 Cookie
（`token` + `account_id` + 可选的 `ssoSessionId`）。它没有给第三方留 OAuth /
设备码端点，也没有可回调的 redirect 白名单 —— 官方桌面端自己也是
「打开登录页 → 把 Cookie 和换来的模型凭据写进本机 JSON」。

所以「登录必须发生在浏览器里」这件事绕不开；能省掉的是**取回**那一步。

## 链路

```
管理台「授权登录」
   │  POST /api/astudio/auth/begin
   └─ 只起本地授权网关  services/local_gateway.py
        127.0.0.1:<内核分配端口>/<一次性令牌>/      进度页
        （**不在这里弹浏览器** —— 用户可能只是想看看有哪些登录方式）
   │
   ├─ 用户在进度页上点「打开 AStudio 登录窗口」
   │    POST /<令牌>/start → 起本机浏览器 platform/browser_cdp.LocalBrowser
   │    独立临时 profile + 隔离 browser context + 动态调试端口
   │    打开 https://agent.xfyun.cn/
   │
   ├─ 用户在那扇窗口里登录（密码 / 扫码 / 手机号由官方页面自己处理）
   │
   ├─ 抓取线程每 1 秒：CDP 读**页面前端存储**（`token` / `ssoSessionId` /
   │  `accountId`；精确键名没命中就按键名语义兜底）→ 读不到再退 Cookie
   │  → 三件套齐了吗
   │
   ├─ 齐了 → POST auth/bearer-token 换 modelBearerToken → 入库（source=browser）
   │
   └─ 状态 done：浏览器窗口关掉，进度页显示「已导入」，前端下一次 poll 判定成功
```

前端只做两件事：`window.open(回执.url)`（后端已开窗口，回执里 `opened: true`
时前端**不再**多开一个标签页）和每 2 秒 `GET /auth/poll`。

## 端点

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| POST | `/api/astudio/auth/begin` | 管理台 | 起网关 + 浏览器；起不来自动回落到「扫描本机登录态」 |
| GET | `/api/astudio/auth/poll?auth_id=` | 管理台 | `pending / done / failed / canceled`，done 带 `account_id` |
| POST | `/api/astudio/auth/cancel` | 管理台 | 关浏览器 + 关网关，标记 canceled |
| POST | `/api/astudio/auth/cookie` | 管理台 | 兜底：粘贴网页 Cookie 换票 |
| GET | `/api/astudio/auth/local-gateway` | 管理台 | 诊断：能不能起、现在开着几个 |

**进度页不是凭据通道**：它只显示状态，凭据始终走 CDP，从不经过那个端口。

进度页自己还有两个端点（都以令牌为路径第一段，没有别的鉴权）：

    GET  /<令牌>/          进度页
    GET  /<令牌>/status    状态 JSON（页面每 1.5 秒刷一次）
    POST /<令牌>/start     在本机打开授权浏览器（唯一写操作，幂等）

## 入口顺序（2026-12-19 起）

1. **手机号 + 验证码** —— `/auth/begin` 的默认路径，**不开任何浏览器**，
   发码与登录都在服务端；滑块嵌在控制台里（见下一节）。云上部署照用。
2. **改用浏览器授权** —— `/auth/browser/start`（抽屉里的「改用浏览器授权」）：
   本机网关 + 本机浏览器，给收不到短信的号兜底；云上可设
   `ASTUDIO_BROWSER_AUTH=0` 直接关掉。
3. **本机登录态扫描** —— 装了 AStudio 桌面端并登录过，直接读
   `<DataRoot>/userdata/astron-session.json`。
4. **粘贴** —— 网页 Cookie 或 `modelBearerToken`（只有模型面）。

为什么把浏览器从默认位置撤下来：它要求「网关跑在用户能看见窗口的机器上」，
云上没有任何意义；而点一下「授权登录」莫名多一个窗口，体验也差。

## 免浏览器：手机号 + 验证码（`services/sms_auth.py`）

官方网页登录本身就是「手机号 + 短信验证码」，接口纯 HTTP，所以这条路
**不需要任何浏览器**，云上部署照样能用：

    POST /xingchen-studio/login/phone-quick-login?mobile=…&verifyCode=…
         → Set-Cookie: ssoSessionId=…; account_id=…    ← 就是网页会话

    控制台：POST /api/astudio/auth/sms/login {mobile, code}
            → 取会话 → 换 modelBearerToken → 入库（source=sms）

**发码前的极验滑块已经嵌进控制台**（2026-12-19）：

    POST /api/astudio/auth/sms/captcha   → 服务端领挑战（持有同一 JSESSIONID）
         ← {sid, gt, challenge, new_captcha, success}
    浏览器：static.geetest.com 的 v3 SDK + initGeetest({product:'bind'})
         用户拖一次滑块 → getValidate() → 三个字段
    POST /api/astudio/auth/sms/send {sid, mobile, geetest_*} → 服务端发码
    POST /api/astudio/auth/sms/login {mobile, code}          → 会话 + 换票 + 入库

`geetest_seccode` **必须 base64 再发**：官网前端是
`geetest_seccode: Pu.encode($.geetest_seccode)`，而 `Pu.encode` 就是
base64-js 的 `toBase64`。发原文上游一律回「geetest verify failed」。

**整条链没有一处需要本机浏览器**：浏览器只负责「人过一次滑块」，发码与登录
都在服务端。CSP 开的是**最小必要口子**（见 `admin/server.py` 的 `_ADMIN_CSP`），
踩过的三条：

    script-src  + static.geetest.com / dn-staticdown.qbox.me / *.geevisit.com
    style-src   + 同上        ← 极验的「皮肤」是外链 CSS，不放会报
                                「皮肤加载失败」，滑块容器高度 0
    connect-src + api.geetest.com / monitor.geetest.com / *.geevisit.com
    img/font-src+ static.geetest.com / dn-staticdown.qbox.me

`http://` 与 `https://` **都要列**：控制台走回环 http 时，v3 SDK 内部拼的是
`http://api.geetest.com/gettype.php`，只放 https 会被拦，表现是极验内部 508。

实测一次通过（服务端换票 + 入库）：

    sms_auth.login(db, "139****2963", "<6位码>")
    → status=done, 更新既有账号行（同一 uid），source=sms，会话已刷新

不想要浏览器那条路（云上不想装 Chromium）就设 `ASTUDIO_BROWSER_AUTH=0`：
`available()` 直接返回不可用，`begin` 回落到本机登录态扫描，前端仍可用手机号验证码。

## 为什么不做「中继页」

有的平台能走**中继页 + iframe + postMessage**：把它的登录页嵌进我们自己的
页面，登录页在 iframe 里主动把凭据 `postMessage` 给父页。这条路要求上游配合 ——
它得愿意被 iframe，还得主动往父页发消息，两样缺一不可。

AStudio 不配合，而且更根本的问题在**域**：

    https://agent.xfyun.cn/  →  登录跳  https://sso.xfyun.cn/（SSO）
    实测 Cookie：SESSION @ sso.xfyun.cn；agent.xfyun.cn 上只有 WAF 那些

跨域之后父页既拿不到 iframe 的 Cookie（同源策略），也收不到 postMessage
（上游不发）。所以「在用户自己的浏览器里点一下就好」这条路对 AStudio 走不通，
只能由本机启动一台受控浏览器，把那次登录的会话读回来 —— 用户依然不用复制
任何东西，但会多一个窗口。这一点写进了回执的 `hint` 和进度页里，不装作没有。

## 实现上几个必须这样做的点

* **端口动态**：调试端口由 `free_port()` 现取，不写死 9222/9333。用户机器上跑着
  一堆 Chromium 系应用，固定端口轻则抢不到，重则连到别人的浏览器上。
* **临时 profile**：`tempfile.mkdtemp()`，`close()` 里 `rmtree`。一次授权一份，
  关闭即焚 —— 不会把用户日常浏览器的登录态带进来，也不会留下来。
* **隔离 browser context**：`Target.createBrowserContext`，Cookie 按 context 读，
  避免和同 profile 里别的标签页串味。
* **Cookie 里本来就没有 `token`**（2026-12-19 用真实登录态实测，踩过两次）：

      登录后 agent.xfyun.cn 上的会话 Cookie 只有两条有用：
          ssoSessionId   (36 位)
          account_id     (11 位，就是 uid)
      其余 appid / daas_st / di_c_mti / JSESSIONID 都是 WAF 或埋点。
      拿 `ssoSessionId` + `account_id` 直接打 points/balance、
      membership/me、auth/bearer-token **全部通过**（换到的 JWT 155 位）。

  所以判定规则是「`account_id` 必需 + `token`/`ssoSessionId` 有其一」，
  写成「token 必需」会表现成「登录成功却一直等待」。前端存储仍然会先读一遍
  （换版后会话可能挪进 localStorage），但**不是主要来源**。
* **模糊兜底只在精确键名全落空时启用**：`accessToken` / `uid` 这类变体也认，
  但真正的判据是随后的换票 —— 猜错只会换票失败并如实报错，不会把别人的号认进来。
* **现场日志**：等待中的第一秒会打一条「存储键名 + Cookie 域名」（不含值），
  超时时再打最近一次现场。排查「登录了没反应」先看这两条。
* **换票重试 3 次**：用户刚登录时 Cookie 已种下、服务端可能还没认；前两次失败
  继续等，第三次才判 failed（并且如实把上游文案带回界面）。
* **窗口一关立即失败**：`browser.alive` 为假就判 failed 并给出「再点一次」的提示，
  不让用户对着一个已经关掉的窗口等 5 分钟。
* **TTL 5 分钟**：到点把浏览器和回环端口都收掉。成功之后网关还留 90 秒，
  让进度页把「已导入」显示出来。

## 安全边界

* 网关只 `bind(("127.0.0.1", 0))`，只实现 `GET`，无上传、无落盘、不读库。
* 路径第一段必须是本次的一次性令牌（`secrets.token_urlsafe(24)`，`hmac.compare_digest`
  比对）；不对就 404，不透露入口存在性。
* 进度页里的账号名用 `textContent` 落进 DOM（账号名来自上游，拼进 HTML 就是
  stored XSS）；令牌通过 `<script type="application/json">` 传，不拼进可执行代码。
* CDP 握手不带 `Origin`（Chromium 会 403 白名单外的 Origin）；调试端点只监听回环。

## 本地验证

```bash
# 单测（18 条，纯离线：Cookie→会话、网关令牌门禁、状态机）
python -m pytest admin/platform/astudio/tests/test_browser_auth.py -q
```

另外三个**本机诊断脚本**放在 `_tmp/`（该目录在 `.gitignore` 里，不入库），
需要时照着写或直接跑：

| 脚本 | 验证什么 |
|---|---|
| `_tmp/smoke_browser_cdp.py` | 起 headless 浏览器跑通 CDP：启动/建标签页/读 Cookie/关进程/删 profile |
| `_tmp/smoke_cookie_roundtrip.py` | 真 origin（本地网关页）上种 Cookie 再用 CDP 读回来 |
| `_tmp/smoke_auth_flow.py` | 整条 `browser_auth` 链路：真网关 + 真浏览器 + 假上游，begin → done |
