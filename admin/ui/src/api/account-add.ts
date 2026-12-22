/**
 * 添加账号（S26）：能力声明 + 各添加方式的接口适配。
 *
 * 旧版实现散在：console-app.js（openAddAccount / submitAddAccount / import* / scan*）、
 * phone-session.js（短信登录）、platform-actions.js（平台动作声明）。
 * 后端：admin/routers/accounts.py（POST /api/accounts、/batch、/import-async、/import-local、
 * /scan-local）与各平台 /api/<平台>/auth/*（krowork / loomy / marvis / raccoon / wps-lingxi）。
 *
 * 设计原则（P6）：**按平台能力声明显示，不在页面里散落 if (platform === 'xxx')**。
 * 平台特有的授权流程**不在前端**：声明在 admin/platform/auth_flows.py，
 * `/api/platforms` 的 `auth` 字段返回，这里只负责编译（`compileFlow()`）。
 * 页面只问 `addMethodsFor()` / `flowOf()`。
 */
import { http, type Query } from './http'
import { fmtTime } from '@/utils/format'
import { t as defaultTranslate, type Translate } from '@/i18n'
import { entriesOf, parseXingchiImportText } from './xingchi-import'

/* ------------------------------------------------------------------ *
 * 类型
 * ------------------------------------------------------------------ */

/** 页面添加方式（对应「添加账号 ▾」的下拉项）。 */
export type AddMethodKey = 'phone' | 'authorize' | 'manual' | 'import' | 'scan' | 'batch-register' | 'browser-login' | 'random-register'

export interface AddMethod {
  key: AddMethodKey
  label: string
  /** 不可用原因（有值时按钮禁用并显示原因，而不是消失——用户能知道为什么）。 */
  disabledReason?: string
}

/** /api/platforms 里本页用到的字段（PlatformSpec 的子集）。 */
export interface PlatformAddSpec {
  id?: string
  label?: string
  storage_platform?: string
  auth_mode?: string
  /** 后端声明的授权流程（唯一来源：admin/platform/auth_flows.py）。 */
  auth?: Record<string, unknown>
  /** 同一份声明反推出的方式清单：phone / authorize / manual / import。 */
  auth_methods?: string[]
  supports_local_scan?: boolean
  actions?: string[]
  notes?: string
}

/** 短信登录表单。 */
export interface PhoneForm {
  country: string
  phone: string
  code: string
  /** 新号注册需要补密码（loomy need_password）。 */
  password?: string
  name?: string
}

/** 浏览器授权的步骤状态。 */
export type AuthState = 'idle' | 'opened' | 'pending' | 'scanned' | 'authorized' | 'failed'

export interface BrowserAuthView {
  state: AuthState
  /** 是否已拿到可打开的授权地址。 */
  url: string
  accountId: number
  message: string
  qrImage?: string
  userCode?: string
  /** 服务端要求「把授权后的回调地址贴回来」（手机端 / 无浏览器部署）。 */
  needCallback?: boolean
  /** 服务端实际走的路：`browser`（无头浏览器扫码）/ `manual`（授权页 + 回调）。 */
  mode?: string
  /**
   * 二维码图是否已经生成好了。
   *
   * 服务端建会话是**立刻返回**的（浏览器要两三秒才把码渲染出来），所以
   * `qrImage` 有值不等于图能打开。`qrReady=false` 时界面显示「正在生成」，
   * 别拿一个 404 的地址去顶 `<img>`（那是一条裂图）。
   */
  qrReady?: boolean
  /** 用户是否已经扫码（等手机确认）。 */
  scanned?: boolean
}

/** 导入解析结果的一行（预览表格）。 */
export interface ImportPreviewRow {
  index: number
  name: string
  uid: string
  /** 该行最终提交的凭证 JSON 原文。 */
  authJson: string
  /** 结构是否像凭证（能 JSON.parse 且非空）。 */
  valid: boolean
  reason: string
  selected: boolean
  /** 来源文件名（从「选择文件」导入时才有；粘贴行为空）。 */
  file?: string
  /** Xingchi 记录在原始来源中的位置；文件合并后仍保留。 */
  sourceIndex?: number
  sourceLine?: number
}

export interface ImportParseResult {
  rows: ImportPreviewRow[]
  /** 可以直接提交的 items（只含结构有效的行）。 */
  items: Array<{ name: string; auth_json: string }>
  /** 非 WB 平台要用原文交给后端（各家备份形态不同）。 */
  text: string
  valid: number
  invalid: number
}

/** GET /api/accounts/scan-local 的一项。 */
export interface ScanLocalItem {
  file?: string
  name?: string
  uid?: string
  nickname?: string
  expires?: string
  expires_at?: string | number
  in_pool?: boolean
  pooled?: boolean
  exists?: boolean
  error?: string
}

export interface ScanLocalPayload {
  dir: string
  exists: boolean
  active_uid: string | null
  items: ScanLocalItem[]
  pool_total?: number
  pool_only?: number
  pool_only_sample?: string[]
}

export interface ScanPreviewRow extends Record<string, unknown> {
  file: string
  name: string
  uid: string
  expires: string
  inPool: boolean
  active: boolean
  error: string
  selected: boolean
}

/* ------------------------------------------------------------------ *
 * 平台授权流程声明（平台特有逻辑集中在这里）
 * ------------------------------------------------------------------ */

export interface AuthFlowSpec {
  kind: 'phone' | 'browser'
  /**
   * 这个平台的授权会产出二维码。
   *
   * 只给**真的扫码**的平台打开（codar / raccoon / marvis）：抽屉在二维码还没
   * 出来时用它决定要不要占一块「正在生成二维码…」的位置。像 AStudio 这种
   * 「手机号 + 验证码」的流程，占位框只会误导（截图见过：用户以为要扫码）。
   */
  qr?: boolean
  /**
   * 步骤条文案（三个 i18n key）。缺省用通用三步「打开授权地址 / 等待确认 / 入池」；
   * 免浏览器流程要换成自己的说法，否则第一步就写着「打开授权地址」而根本没有地址。
   */
  steps?: [string, string, string]
  /** 手机号登录：先准备会话（krowork 需要先 begin 拿 auth_id）。 */
  prepare?: { path: string; body?: (form: PhoneForm) => Record<string, unknown> }
  /**
   * 发送验证码。
   *
   * 第三个参数是**人机验证结果**（目前只有阿里云 Captcha4 用到）：
   * 前端在控制台里拖完滑块，把四元组透传给 `body`，由它拼进请求体。
   * 没有 captcha 声明的平台仍然只收两个参数。
   */
  send?: {
    path: string
    body: (
      form: PhoneForm,
      session: Record<string, unknown>,
      captcha?: Record<string, unknown>,
    ) => Record<string, unknown>
  }
  /** 提交验证码（成功后账号入池）。 */
  verify?: { path: string; body: (form: PhoneForm, session: Record<string, unknown>) => Record<string, unknown> }
  /**
   * 手机号关联多个账号时的选择提交。
   *
   * 一个手机号可能同时挂着个人号与企业号，上游默认回第一个（往往是企业号）——
   * 替用户选等于偷偷把号加进某个租户。所以 verify 返回 `needs_account` 时
   * 必须让用户在这里选一次，`index` 就是 verify 回执里 `accounts[].index`。
   */
  select?: {
    path: string
    body: (form: PhoneForm, session: Record<string, unknown>, index: number) => Record<string, unknown>
  }
  /** 浏览器授权：发起。 */
  begin?: {
    path: string
    body?: (platformId: string, options?: AuthOptions) => Record<string, unknown>
    query?: (platformId: string) => Query
  }
  /** 浏览器授权：轮询会话；session 保存 begin 返回的 auth_id/nonce。 */
  poll?: {
    path: string
    query?: (session: Record<string, unknown>) => Query
  }
  /**
   * 手机号流程的人机验证。
   *
   * 缺省 = 极验 v3（`SmsCaptchaButton`，astudio 那套，两个接口写死在里面）。
   * 声明 `aliyun4` 时抽屉改用 `AliyunCaptcha4Button`：在**控制台页面内**
   * 加载阿里云验证码，用户自己拖一次，拿到
   * `lot_number/captcha_output/pass_token/gen_time` 四元组再发码 ——
   * 不弹外部浏览器、不唤起任何客户端。
   */
  captcha?: {
    kind: 'aliyun4'
    /** 服务端给出 captchaId / sdkUrl 的路径。 */
    configPath: string
  }
  fallback?: {
    /**
     * `sms` = 手机号 + 短信验证码（服务器直接换会话，不开浏览器）。
     * 与 `password` 共用抽屉里的两组输入框，只是标签换成手机号 / 验证码。
     */
    kind: 'callback' | 'cookie' | 'password' | 'sms'
    path: string
    body: (form: AuthFallbackForm, session: Record<string, unknown>) => Record<string, unknown>
    /** 兜底入口的说明文案 key（缺省按 kind 取 i18n 里的通用文案）。 */
    hintKey?: string
  }
  /**
   * 兜底入口：主动切到「授权页 + 回调提交」。
   *
   * 只在平台确实有这条老链路时声明。手机端（APK）与没有 Edge/Chrome 的部署
   * 拿不到服务端浏览器，`begin` 会自己回落；这个入口用于 begin 走了浏览器
   * 但 CDP 起不来（异步失败）时手动切过去。
   */
  manual?: {
    path: string
    body?: (options?: AuthOptions) => Record<string, unknown>
  }
  /**
   * 浏览器授权：取消（可选）。
   *
   * 声明了就在「关抽屉 / 换方式 / 重新发起」时调一次，让服务端立刻收掉会话
   * （headless 浏览器进程、上游连接池都是一个会话一份）。没声明就只能靠
   * 服务端自己的 TTL —— 那意味着用户点了取消之后资源还要躺几分钟。
   */
  cancel?: {
    path: string
    query?: (session: Record<string, unknown>) => Query
    body?: (session: Record<string, unknown>) => Record<string, unknown>
  }
  /**
   * 「浏览器授权登录」这个入口的显示名（缺省用 `add.method.authorize`）。
   *
   * WorkBuddy 那条不是扫码，是「打开官方页 → 在里面登录 → 轮询入池」，
   * 名字得说清楚，否则用户以为要扫码。
   */
  authorizeLabelKey?: string
  /**
   * 发起授权后，前端要不要自己 `window.open` 那个登录地址。
   *
   * 默认 `true`（历史行为）。**服务端已经起了独立浏览器窗口的平台必须设 `false`**：
   * 再开一个标签页等于「同一个登录页开两遍」，而且 `window.open` 在
   * 抽屉 `await` 之后已经丢了用户手势，会被拦或落在错误窗口里 —— 用户看到
   * 一个多余的页面 + 一条无关报错，而他真正该去的是那个独立窗口。
   */
  autoOpenUrl?: boolean
  /**
   * 这个平台的授权有几种登录方式（QQ / 微信…）。
   *
   * 声明了抽屉就渲染选择器，并把选中的 `value` 通过 `AuthOptions.loginType`
   * 传给 `begin` / `manual`；没声明就是单一方式，界面不会多一行出来。
   * Marvis 就是这种情况：QQ 与微信都能登，但早期只给了 QQ。
   */
  loginTypes?: Array<{ value: string; labelKey: string }>
}

/** 授权方式选项（目前只有登录方式一种维度）。 */
export interface AuthOptions {
  /** `QC`=QQ / `WX`=微信（Marvis）；其它平台忽略。 */
  loginType?: string
}

export interface AuthFallbackForm {
  value: string
  username: string
  password: string
}

/**
 * 各平台真实的授权接口（来自 admin/platform/<平台>/routers/accounts.py）。
 *
 * 没收录的平台不会出现对应的添加方式 —— 宁可不显示，也不给一个点了 404 的按钮。
 */
/* ------------------------------------------------------------------ *
 * 平台授权流程：声明只存在后端（admin/platform/auth_flows.py）
 * ------------------------------------------------------------------ */

interface ResolveCtx {
  form: Record<string, unknown>
  session: Record<string, unknown>
  captcha?: Record<string, unknown>
  index?: number
  options?: AuthOptions
  platformId: string
}

/** 解析一个字段值；`session.a|b` 是回退链，`x|=默认值` 给缺省。 */
function tokenValue(token: string, ctx: ResolveCtx): unknown {
  const defIdx = token.indexOf('|=')
  const core = defIdx >= 0 ? token.slice(0, defIdx) : token
  const preset = defIdx >= 0 ? token.slice(defIdx + 2) : undefined
  let value: unknown
  if (core.startsWith('=')) value = core.slice(1)
  else if (core === '@captcha') value = ctx.captcha || {}
  else if (core === '$realm') value = /-intl$/i.test(ctx.platformId) ? 'intl' : 'cn'
  else if (core === 'index') value = ctx.index ?? 0
  else if (core === 'form.countryDigits') value = String(ctx.form.country || '+86').replace(/\D/g, '') || '86'
  else if (core.startsWith('form.')) value = ctx.form[core.slice(5)] ?? ''
  else if (core.startsWith('options.')) {
    const opt = ctx.options as Record<string, unknown> | undefined
    value = opt?.[core.slice(8)] ?? ''
  } else if (core.startsWith('session.')) {
    value = ''
    for (const key of core.slice(8).split('|')) {
      const hit = ctx.session?.[key]
      if (hit !== undefined && hit !== null && String(hit) !== '') {
        value = hit
        break
      }
    }
  } else value = core
  if (typeof value === 'string') value = value.trim()
  if ((value === '' || value === undefined || value === null) && preset !== undefined) return preset
  return value
}

function payloadOf(
  map: Record<string, string> | undefined,
  ctx: ResolveCtx,
): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  if (!map) return out
  for (const [rawKey, token] of Object.entries(map)) {
    const optional = rawKey.startsWith('?')
    const key = optional ? rawKey.slice(1) : rawKey
    const value = tokenValue(token, ctx)
    if (token === '@captcha') {
      if (value && typeof value === 'object') Object.assign(out, value as Record<string, unknown>)
      continue
    }
    if (optional && (value === '' || value === undefined || value === null)) continue
    out[key] = value
  }
  return out
}

/**
 * 把后端声明编译成抽屉用的运行时描述。
 *
 * 为什么前端不再留一张表：改造前这里有一份 `PLATFORM_AUTH_FLOWS`，平台侧又有
 * 一份 `auth_mode`，两份各写各的 —— 同一个平台在平台卡片和「添加账号」抽屉里
 * 给出的方式能对不上（codar 卡片说只能扫本机、抽屉却给手机号；还有平台抽屉
 * 给了二维码，它根本没有扫码入口）。现在唯一声明在
 * `admin/platform/auth_flows.py`，`/api/platforms` 原样返回，这里只做解析。
 */
export function compileFlow(
  auth: Record<string, unknown> | null | undefined,
  platformId?: string,
): AuthFlowSpec | null {
  if (!auth || typeof auth !== 'object') return null
  const raw = auth as Record<string, any>
  if (!raw.kind) return null
  const pid = platformId || ''
  const flow: AuthFlowSpec = { kind: raw.kind === 'phone' ? 'phone' : 'browser' }
  if (raw.qr === true) flow.qr = true
  if (Array.isArray(raw.steps)) flow.steps = raw.steps as [string, string, string]
  if (raw.captcha?.kind) flow.captcha = raw.captcha
  if (Array.isArray(raw.loginTypes)) flow.loginTypes = raw.loginTypes
  if (raw.authorizeLabelKey) flow.authorizeLabelKey = String(raw.authorizeLabelKey)
  if (raw.autoOpenUrl === false) flow.autoOpenUrl = false

  if (raw.prepare?.path) {
    flow.prepare = {
      path: raw.prepare.path,
      body: raw.prepare.body
        ? (form) => payloadOf(raw.prepare.body, { form: form as unknown as Record<string, unknown>, session: {}, platformId: pid })
        : undefined,
    }
  }
  if (raw.send?.path) {
    flow.send = {
      path: raw.send.path,
      body: (form, session, captcha) => payloadOf(raw.send.body, {
        form: form as unknown as Record<string, unknown>, session, captcha, platformId: pid,
      }),
    }
  }
  if (raw.verify?.path) {
    flow.verify = {
      path: raw.verify.path,
      body: (form, session) => payloadOf(raw.verify.body, {
        form: form as unknown as Record<string, unknown>, session, platformId: pid,
      }),
    }
  }
  if (raw.select?.path) {
    flow.select = {
      path: raw.select.path,
      body: (form, session, index) => payloadOf(raw.select.body, {
        form: form as unknown as Record<string, unknown>, session, index, platformId: pid,
      }),
    }
  }
  if (raw.begin?.path) {
    flow.begin = {
      path: raw.begin.path,
      body: raw.begin.body
        ? (_id, options) => payloadOf(raw.begin.body, { form: {}, session: {}, options, platformId: pid })
        : undefined,
      query: raw.begin.query
        ? () => payloadOf(raw.begin.query, { form: {}, session: {}, platformId: pid }) as Query
        : undefined,
    }
  }
  if (raw.poll?.path) {
    flow.poll = {
      path: raw.poll.path,
      query: raw.poll.query
        ? (session) => payloadOf(raw.poll.query, { form: {}, session, platformId: pid }) as Query
        : undefined,
    }
  }
  if (raw.cancel?.path) {
    flow.cancel = {
      path: raw.cancel.path,
      query: raw.cancel.query
        ? (session) => payloadOf(raw.cancel.query, { form: {}, session, platformId: pid }) as Query
        : undefined,
      body: raw.cancel.body
        ? (session) => payloadOf(raw.cancel.body, { form: {}, session, platformId: pid })
        : undefined,
    }
  }
  if (raw.manual?.path) {
    flow.manual = {
      path: raw.manual.path,
      body: raw.manual.body
        ? (options) => payloadOf(raw.manual.body, { form: {}, session: {}, options, platformId: pid })
        : undefined,
    }
  }
  if (raw.fallback?.path) {
    flow.fallback = {
      kind: raw.fallback.kind,
      path: raw.fallback.path,
      body: (form, session) => payloadOf(raw.fallback.body, {
        form: form as unknown as Record<string, unknown>, session, platformId: pid,
      }),
      hintKey: raw.fallback.hintKey,
    }
  }
  return flow
}

export function storageOf(spec: PlatformAddSpec | null | undefined): string {
  const raw = String(spec?.storage_platform || spec?.id || '').toLowerCase()
  if (!raw) return ''
  return raw.replace(/-cn$/, '').replace(/-intl$/, '')
}

export function flowOf(spec: PlatformAddSpec | null | undefined): AuthFlowSpec | null {
  const storage = storageOf(spec)
  if (!storage) return null
  // 声明只来一处：后端 `/api/platforms` 的 auth 字段（admin/platform/auth_flows.py）。
  return compileFlow(spec?.auth, spec?.id)
}

/**
 * 「添加账号 ▾」的方式清单。
 *
 * 规则（与 P6 一致）：
 *   · 手机号登录 / 浏览器授权：只有该平台真的实现了对应接口才出现；
 *   · 手动添加 / 导入：所有平台都有（后端 POST /api/accounts、/import-async 通用）；
 *   · 扫描本机：只在 supports_local_scan 为真时出现（服务端读本机登录目录）；
 *   · import-only 平台不显示通用授权/扫描；显式声明的交互式登录/注册入口仍保留。
 */
/**
 * 添加方式的**部署级**前置条件（不是平台能力）。
 *
 * 目前只有一项：`local_scan`。`APP_ENV=prod` 时后端对
 * `/api/accounts/scan-local`、`/api/accounts/import-local`、`/api/accounts/{id}/inject`
 * 一律返回 404（admin/env_guard.py:PROD_BLOCKED_PREFIXES），而平台能力
 * 声明里 `supports_local_scan` 仍然是 true —— 于是前端画出一个按钮，
 * 点下去只得到「扫描本机失败：Not Found」，用户根本不知道是部署开关。
 *
 * 传 `undefined`（老后端没有 capabilities 字段）= 按可用处理，保持旧行为。
 */
export interface AddMethodContext {
  localScanAllowed?: boolean
  localScanReason?: string
  /** 服务端能不能开人工浏览器登录窗口（星驰登录抓取 / 随机注册）。false 时禁用并给原因。 */
  browserLoginAllowed?: boolean
  browserLoginReason?: string
}

export function addMethodsFor(
  spec: PlatformAddSpec | null | undefined,
  translate?: Translate,
  context?: AddMethodContext,
): AddMethod[] {
  const tr = translate ?? defaultTranslate
  const methods: AddMethod[] = []
  const flow = flowOf(spec)
  const authMode = String(spec?.auth_mode || '').toLowerCase()
  const importOnly = authMode === 'import-only'
  // 方式清单优先用后端同一份声明反推出来的 `auth_methods`：这样「平台卡片」
  // 与「添加账号抽屉」看到的是同一个答案，不会一边说只能扫本机、另一边给手机号。
  const declared = Array.isArray(spec?.auth_methods) ? spec!.auth_methods! : null
  const allowPhone = declared
    ? declared.includes('phone')
    : Boolean(flow?.kind === 'phone' && flow.send && flow.verify)
  const allowAuthorize = declared
    ? declared.includes('authorize')
    : Boolean(flow?.begin && flow.poll)
  if (allowPhone && !importOnly) {
    methods.push({ key: 'phone', label: tr('add.method.phone') })
  }
  // 有 `begin` + `poll` 就给「授权登录」入口 —— 不再要求 `kind === 'browser'`：
  // WorkBuddy 的 `kind` 是 phone（主路径是验证码），但它同时有一条
  // 「官方页接力」的轮询链路，两条都该出现在下拉里。
  if (allowAuthorize && !importOnly) {
    const labelKey = (flow.authorizeLabelKey || 'add.method.authorize') as Parameters<Translate>[0]
    methods.push({ key: 'authorize', label: tr(labelKey) })
  }
  methods.push({ key: 'manual', label: tr('add.method.manual') })
  methods.push({ key: 'import', label: tr('add.method.import') })
  // 平台声明了 batch-register（能程序化注册，例如星驰公益站）时多给一个入口。
  // 为什么不在页面上写 if (id === 'xingchi')：平台能力一律由后端 actions 声明。
  const declaredActions: string[] = Array.isArray((spec as unknown as { actions?: string[] })?.actions)
    ? ((spec as unknown as { actions: string[] }).actions)
    : []
  if (declaredActions.includes('browser-login')) {
    methods.push({
      key: 'browser-login',
      label: tr('add.method.browserLogin'),
      disabledReason: context?.browserLoginAllowed === false
        ? (context.browserLoginReason || tr('add.method.browserLoginBlocked'))
        : undefined,
    })
  }
  if (declaredActions.includes('random-register')) {
    methods.push({
      key: 'random-register',
      label: tr('add.method.randomRegister'),
      disabledReason: context?.browserLoginAllowed === false
        ? (context.browserLoginReason || tr('add.method.browserLoginBlocked'))
        : undefined,
    })
  }
  if (declaredActions.includes('batch-register') && !importOnly) {
    methods.push({ key: 'batch-register', label: tr('add.method.batchRegister') })
  }
  if (spec?.supports_local_scan && !importOnly) {
    // 平台支持 + 部署允许才可用；部署不允许时**仍然显示**，只禁用并给出原因
    // （页面约定：不让用户猜为什么少了一个入口）。
    const blocked = context?.localScanAllowed === false
    methods.push({
      key: 'scan',
      label: tr('add.method.scan'),
      disabledReason: blocked ? context?.localScanReason || tr('add.method.scanBlocked') : undefined,
    })
  }
  return methods
}

/** 该方式对应的声明（没有这个方式时返回 null）。 */
export function methodOf(
  spec: PlatformAddSpec | null | undefined,
  key: AddMethodKey,
  context?: AddMethodContext,
  translate?: Translate,
): AddMethod | null {
  return addMethodsFor(spec, translate, context).find((method) => method.key === key) || null
}

/** 该方式是否可用（存在且没有被部署条件禁用）。 */
export function methodEnabled(
  spec: PlatformAddSpec | null | undefined,
  key: AddMethodKey,
  context?: AddMethodContext,
): boolean {
  const method = methodOf(spec, key, context)
  return Boolean(method) && !method?.disabledReason
}

/* ------------------------------------------------------------------ *
 * 接口
 * ------------------------------------------------------------------ */

export interface AddAccountResult {
  id: number
  name: string
  ok?: boolean
  duplicated?: boolean
  verified?: boolean
  balance_remain?: number
  message?: string
}

/** 手动添加：凭证由服务端做结构校验 + 真实上游验证。 */
export function addAccountManually(input: { name?: string; auth_json: string }): Promise<AddAccountResult> {
  return http<AddAccountResult>('POST', '/api/accounts', {
    body: { name: input.name || '', auth_json: input.auth_json },
  })
}

export interface ImportAsyncInput {
  storage: string
  items?: Array<{ name?: string; auth_json: string }>
  text?: string
  verify?: boolean
}

/** 导入：后台任务（返回 job 快照，进度由页面的 JobProgress 轮询 /api/accounts/job/{id}）。 */
export function importAccountsAsync(input: ImportAsyncInput): Promise<Record<string, unknown>> {
  return http('POST', '/api/accounts/import-async', {
    body: {
      storage: input.storage,
      items: input.items || [],
      text: input.text || '',
      verify: input.verify !== false,
    },
  })
}

export function scanLocalAccounts(): Promise<ScanLocalPayload> {
  return http<ScanLocalPayload>('GET', '/api/accounts/scan-local')
}

export interface ImportLocalResult {
  ok?: boolean
  added?: number
  updated?: number
  skipped?: number
  errors?: string[]
  total?: number
}

/** 把本机登录目录里的 .info 读入号池（服务端读文件，token 不下发前端）。 */
export function importLocalAccounts(files: string[], all = false): Promise<ImportLocalResult> {
  return http<ImportLocalResult>('POST', '/api/accounts/import-local', {
    body: { files, all },
  })
}

/* ------------------------------------------------------------------ *
 * 扫描本机：默认平台 vs 各平台自己的入口（issue #127）
 *
 * `/api/accounts/scan-local` / `import-local` 是**写死默认平台**的：
 * 它们只读 `CLIENT_AUTH_DIR`（WorkBuddy/CodeBuddy 的凭证目录），不接收
 * platform 参数。于是从 CodeArts/Marvis/Trae 的添加抽屉点「扫描本机」，
 * 列出来的是 WorkBuddy 的号，导入也进默认平台号池 —— 用户看到的是
 * 「扫描到了，但导不进这个平台」。
 *
 * 非默认平台改打各自平台的 `/api/<storage>/scan-local` 与
 * `/api/<storage>/import-local`（这些接口本来就有）。
 * ------------------------------------------------------------------ */

export interface ScanTarget {
  storage: string
  prefix: string
  /** 通用扫描接口（默认平台）还是平台自己的接口。 */
  generic: boolean
}

/** 这个抽屉的「扫描本机」该打哪一组接口。 */
export function scanTargetOf(spec: PlatformAddSpec | null | undefined): ScanTarget {
  const storage = storageOf(spec) || 'workbuddy'
  const generic = storage === 'workbuddy' || storage === 'codebuddy'
  return {
    storage,
    prefix: generic ? '/api/accounts' : '/api/' + storage,
    generic,
  }
}

/** 平台自己的 scan-local 回包（各平台字段名不统一，按需取）。 */
export interface PlatformScanPayload extends Record<string, unknown> {
  items?: Array<Record<string, unknown>>
  hint?: string
  error?: string
  exists?: boolean
  can_import?: boolean
  dir?: string
  storage?: string
  config_root?: string
}

export function scanPlatformLocal(prefix: string): Promise<PlatformScanPayload> {
  return http<PlatformScanPayload>('GET', prefix + '/scan-local')
}

/** 平台自己的 import-local：`uids` 是扫描结果里的账号标识。 */
export function importPlatformLocal(
  prefix: string,
  uids: string[],
  all = false,
): Promise<ImportLocalResult> {
  return http<ImportLocalResult>('POST', prefix + '/import-local', {
    body: { uids, all },
  })
}

/** 平台扫描结果 → 预览行（字段名兼容各平台写法）。 */
export function platformScanRows(
  payload: PlatformScanPayload | null,
  translate?: Translate,
): ScanPreviewRow[] {
  const tr = translate ?? defaultTranslate
  return (payload?.items || []).map((item, index) => {
    const uid = pickString(item, ['uid', 'uid_full', 'userid', 'userId', 'account_id', 'id', 'uid_hint'])
    const name = pickString(item, ['user_name', 'userName', 'name', 'nickname', 'label', 'email', 'account'])
    const rawExpires = item.expires ?? item.expires_at ?? item.expiresAt ?? ''
    const error = String(item.error || '')
    const inPool = Boolean(item.in_pool ?? item.pooled ?? item.exists ?? item.imported)
    return {
      file: uid || String(item.source || 'item-' + (index + 1)),
      name: name || uid || tr('page.accounts.scanUnnamed'),
      uid,
      expires: rawExpires ? String(rawExpires) : '',
      inPool,
      active: false,
      error,
      // 没有 uid 的条目导不进去，默认不勾
      selected: !error && !inPool && Boolean(uid),
    }
  })
}

/** 平台扫描汇总文案（没有通用 payload 的 dir / pool_total 字段）。 */
export function platformScanSummary(
  payload: PlatformScanPayload | null,
  rows: ScanPreviewRow[],
  translate?: Translate,
): string {
  if (!payload) return ''
  const tr = translate ?? defaultTranslate
  const problem = String(payload.error || payload.hint || '')
  if (payload.exists === false) {
    return problem || tr('add.scan.noDir', { dir: String(payload.dir || payload.config_root || '') })
  }
  if (!rows.length && problem) return problem
  const dir = String(payload.dir || payload.storage || payload.config_root || '')
  return tr('add.scan.found', { count: rows.length }) + (dir ? tr('add.scan.dir', { dir }) : '')
}

/** 手机号登录：准备会话（可选，krowork 用）。 */
export function preparePhoneFlow(spec: PlatformAddSpec | null | undefined, form: PhoneForm): Promise<Record<string, unknown>> {
  const flow = flowOf(spec)
  if (!flow?.prepare) return Promise.resolve({})
  return http('POST', flow.prepare.path, { body: flow.prepare.body ? flow.prepare.body(form) : {} })
}

export function sendPhoneCode(
  spec: PlatformAddSpec | null | undefined,
  form: PhoneForm,
  session: Record<string, unknown>,
  translate?: Translate,
  captcha?: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  const tr = translate ?? defaultTranslate
  const flow = flowOf(spec)
  if (!flow?.send) return Promise.reject(new Error(tr('add.phone.noSms')))
  return http('POST', flow.send.path, { body: flow.send.body(form, session, captcha) })
}

export function verifyPhoneCode(
  spec: PlatformAddSpec | null | undefined,
  form: PhoneForm,
  session: Record<string, unknown>,
  translate?: Translate,
): Promise<Record<string, unknown>> {
  const tr = translate ?? defaultTranslate
  const flow = flowOf(spec)
  if (!flow?.verify) return Promise.reject(new Error(tr('add.phone.noSms')))
  return http('POST', flow.verify.path, { body: flow.verify.body(form, session) })
}

/**
 * 多账号时提交用户的选择。
 *
 * `index` 来自 verify 回执里的 `accounts[].index`（服务端不暴露 OneID 的
 * account_id；下标只在本次会话内有效）。
 */
export function selectPhoneAccount(
  spec: PlatformAddSpec | null | undefined,
  form: PhoneForm,
  session: Record<string, unknown>,
  index: number,
  translate?: Translate,
): Promise<Record<string, unknown>> {
  const tr = translate ?? defaultTranslate
  const flow = flowOf(spec)
  if (!flow?.select) return Promise.reject(new Error(tr('add.phone.noSms')))
  return http('POST', flow.select.path, { body: flow.select.body(form, session, index) })
}

export function beginBrowserAuth(
  spec: PlatformAddSpec | null | undefined,
  translate?: Translate,
  options?: AuthOptions,
): Promise<Record<string, unknown>> {
  const tr = translate ?? defaultTranslate
  const flow = flowOf(spec)
  if (!flow?.begin) return Promise.reject(new Error(tr('add.phone.noBrowser')))
  const platformId = String(spec?.id || storageOf(spec))
  return http('POST', flow.begin.path, {
    body: flow.begin.body ? flow.begin.body(platformId, options) : {},
    query: flow.begin.query?.(platformId),
  })
}

export function pollBrowserAuth(
  spec: PlatformAddSpec | null | undefined,
  session: Record<string, unknown> = {},
  translate?: Translate,
): Promise<Record<string, unknown>> {
  const tr = translate ?? defaultTranslate
  const flow = flowOf(spec)
  if (!flow?.poll) return Promise.reject(new Error(tr('add.phone.noBrowser')))
  return http('GET', flow.poll.path, { query: flow.poll.query ? flow.poll.query(session) : {} })
}

export function submitAuthFallback(
  spec: PlatformAddSpec | null | undefined,
  form: AuthFallbackForm,
  session: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  const fallback = flowOf(spec)?.fallback
  if (!fallback) return Promise.reject(new Error('Unsupported authorization method'))
  return http('POST', fallback.path, { body: fallback.body(form, session) })
}

/**
 * 主动切到「授权页 + 回调提交」链路（返回体与 `begin` 同形）。
 *
 * 手机端（APK）里服务端没有浏览器，`begin` 本来就会回落；这个入口用于
 * `begin` 走了浏览器那条路、但无头浏览器后来异常（异步失败）时手动切过去。
 */
export function beginManualAuth(
  spec: PlatformAddSpec | null | undefined,
  translate?: Translate,
  options?: AuthOptions,
): Promise<Record<string, unknown>> {
  const tr = translate ?? defaultTranslate
  const manual = flowOf(spec)?.manual
  if (!manual) return Promise.reject(new Error(tr('add.phone.noBrowser')))
  return http('POST', manual.path, { body: manual.body ? manual.body(options) : {} })
}

/**
 * 取消当前授权会话（尽力而为）。
 *
 * 没声明 `cancel` 的平台直接返回 —— 那不叫失败，是它只靠服务端 TTL 回收。
 * 调用方**不要** await 它的失败：用户点取消时，网络抖一下不该弹错误。
 */
export function cancelBrowserAuth(
  spec: PlatformAddSpec | null | undefined,
  session: Record<string, unknown> = {},
): Promise<Record<string, unknown>> {
  const cancel = flowOf(spec)?.cancel
  if (!cancel) return Promise.resolve({ ok: true, canceled: false })
  return http('POST', cancel.path, {
    query: cancel.query?.(session),
    body: cancel.body ? cancel.body(session) : {},
  })
}

/* ------------------------------------------------------------------ *
 * 纯函数：解析 / 归一 / 校验（单测覆盖）
 * ------------------------------------------------------------------ */

function pickString(source: Record<string, unknown>, keys: string[]): string {
  for (const key of keys) {
    const value = source[key]
    if (typeof value === 'string' && value.trim()) return value.trim()
    if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  }
  return ''
}

/**
 * 导入文本 → 预览行 + 待提交 items。
 *
 * 支持旧版三种粘贴形态：
 *   1. 每行一个 JSON（JSONL）；
 *   2. 一个 JSON 数组；
 *   3. 单个 JSON 对象（含 auth_json 字段，或本身就是凭证）。
 * 结构解析失败的行走 invalid，导入时跳过（不偷偷丢数据）。
 */
export function parseImportText(text: string, translate?: Translate): ImportParseResult {
  const tr = translate ?? defaultTranslate
  const raw = String(text || '').trim()
  if (!raw) return { rows: [], items: [], text: '', valid: 0, invalid: 0 }

  const records: Array<{ value: unknown; raw: string }> = []
  const errors: string[] = []
  try {
    const parsed = JSON.parse(raw) as unknown
    if (Array.isArray(parsed)) {
      for (const value of entriesOf(raw)) records.push({ value: JSON.parse(value), raw: value })
    } else records.push({ value: parsed, raw })
  } catch {
    for (const line of raw.split(/\r?\n/)) {
      const item = line.trim().replace(/,$/, '')
      if (!item) continue
      try {
        records.push({ value: JSON.parse(item), raw: item })
      } catch {
        errors.push('invalid_json')
      }
    }
  }

  const rows: ImportPreviewRow[] = []
  const items: Array<{ name: string; auth_json: string }> = []
  let index = 0
  for (const entry of records) {
    const record = entry.value
    index += 1
    if (!record || typeof record !== 'object' || Array.isArray(record)) {
      rows.push({
        index,
        name: '',
        uid: '',
        authJson: '',
        valid: false,
        reason: tr('add.import.notObject'),
        selected: false,
      })
      continue
    }
    const object = record as Record<string, unknown>
    const explicit = typeof object.auth_json === 'string' ? object.auth_json : ''
    const authJson = explicit || entry.raw
    const credential = explicit ? safeParse(explicit) : object
    const name = pickString(object, ['name', 'nickname', 'display_name'])
    const uid = pickString(credential || {}, ['uid', 'account_id', 'id']) || pickString(object, ['uid'])
    const valid = Boolean(authJson) && Boolean(credential && typeof credential === 'object' && !Array.isArray(credential))
    rows.push({
      index,
      name,
      uid,
      authJson,
      valid,
      reason: valid ? '' : tr('add.import.missingCredential'),
      selected: valid,
    })
    if (valid) items.push({ name, auth_json: authJson })
  }
  for (const error of errors) {
    index += 1
    rows.push({
      index,
      name: '',
      uid: '',
      authJson: '',
      valid: false,
      reason: tr('add.import.parseFailed', { error }),
      selected: false,
    })
  }
  const valid = rows.filter((row) => row.valid).length
  return { rows, items, text: raw, valid, invalid: rows.length - valid }
}

function safeParse(text: string): Record<string, unknown> | null {
  try {
    const value = JSON.parse(text) as unknown
    return value && typeof value === 'object' ? (value as Record<string, unknown>) : null
  } catch {
    return null
  }
}

export interface ImportTextFile {
  name: string
  size: number
  text: string
}

/** 文件与粘贴使用相同的按平台解析器；星驰保留 C01 的包装和坏记录顺序。 */
export function parseImportSources(
  text: string,
  files: ImportTextFile[],
  spec: PlatformAddSpec | null | undefined,
  translate?: Translate,
): ImportParseResult {
  const tr = translate ?? defaultTranslate
  const parse = importStorageOf(spec) === 'xingchi' ? parseXingchiImportText : parseImportText
  if (!files.length) return parse(text, tr)
  const rows: ImportPreviewRow[] = []
  for (const file of files) {
    const parsed = parse(file.text, tr)
    if (!parsed.rows.length) {
      rows.push({ index: rows.length + 1, name: file.name, uid: '', authJson: '', valid: false,
        reason: tr('page.accounts.importFileEmpty'), selected: false, file: file.name })
      continue
    }
    for (const row of parsed.rows) {
      rows.push({ ...row, index: rows.length + 1, name: row.name || file.name, file: file.name })
    }
  }
  const valid = rows.filter((row) => row.valid).length
  return { rows, items: [], text: '', valid, invalid: rows.length - valid }
}

/** 所有平台只提交预览中勾选的记录；保留原始凭证中的大整数。 */
export function buildImportSubmission(
  spec: PlatformAddSpec | null | undefined,
  previewRows: ImportPreviewRow[],
  selected: number[],
  originalText: string,
  fromFiles: boolean,
  verify: boolean,
): ImportAsyncInput | null {
  const selectedSet = new Set(selected)
  const rows = previewRows.filter((row) => row.valid && selectedSet.has(row.index))
  if (!rows.length) return null
  const storage = importStorageOf(spec)
  const mode = importModeOf(spec)
  return {
    storage,
    items: mode === 'items' ? rows.map((row) => ({ name: row.name, auth_json: row.authJson })) : [],
    // 包成一个 JSON 数组，保留每条原文及大整数，兼容多行格式化对象。
    text: mode !== 'text' ? '' : '[' + rows.map((row) => row.authJson).join(',\n') + ']',
    verify,
  }
}

/** 扫描结果 → 预览行（默认全选可导入项，已在池子里的不勾选）。 */
export function scanPreviewRows(
  payload: ScanLocalPayload | null,
  translate?: Translate,
): ScanPreviewRow[] {
  const tr = translate ?? defaultTranslate
  const activeUid = String(payload?.active_uid || '')
  return (payload?.items || []).map((item, index) => {
    const uid = String(item.uid || '')
    const rawExpires = item.expires ?? item.expires_at ?? ''
    return {
      file: String(item.file || 'item-' + (index + 1)),
      name: String(item.nickname || item.name || uid || tr('page.accounts.scanUnnamed')),
      uid,
      expires: rawExpires ? String(rawExpires) : '',
      inPool: Boolean(item.in_pool ?? item.pooled ?? item.exists),
      active: Boolean(uid && uid === activeUid),
      error: String(item.error || ''),
      selected: !item.error && !(item.in_pool ?? item.pooled ?? item.exists),
    }
  })
}

/** 扫描汇总文案（旧版「发现 N 个，其中 M 个已在池子里」）。 */
export function scanSummary(
  payload: ScanLocalPayload | null,
  rows: ScanPreviewRow[],
  translate?: Translate,
): string {
  if (!payload) return ''
  const tr = translate ?? defaultTranslate
  if (!payload.exists) {
    return tr('add.scan.noDir', { dir: payload.dir || tr('add.scan.unknownPath') })
  }
  return (
    tr('add.scan.found', { count: rows.length }) +
    (payload.pool_only ? tr('add.scan.poolOnly', { count: payload.pool_only }) : '') +
    tr('add.scan.dir', { dir: payload.dir })
  )
}

/**
 * 授权接口返回 → 步骤条状态。
 *
 * 各家字段不统一（status / pending / state / ok / authorized），这里做一次归一；
 * 认不出来就当 pending（继续轮询），不会误报成功。
 */
export function authStateOf(payload: Record<string, unknown> | null): BrowserAuthView {
  const data = payload || {}
  const rawStatus = String(data.status || data.state || '').toLowerCase()
  const url = pickString(data, ['auth_url', 'url', 'verification_uri_complete', 'verification_uri', 'login_url', 'qr_url', 'qr_svg_url'])
  const message = pickString(data, ['message', 'detail', 'error', 'reason', 'hint'])
  const accountId = Number(data.account_id || (data.account as Record<string, unknown> | undefined)?.id || 0) || 0
  let state: AuthState = 'pending'
  if (['failed', 'error', 'expired', 'denied', 'canceled', 'cancelled'].includes(rawStatus) || data.ok === false) state = 'failed'
  else if (rawStatus === 'authorized' || rawStatus === 'done' || rawStatus === 'success' || rawStatus === 'completed' || accountId) {
    state = 'authorized'
  } else if (rawStatus === 'scanned' || data.scanned === true) state = 'scanned'
  else if (url) state = 'opened'
  else if (rawStatus === 'pending' || rawStatus === 'waiting' || rawStatus === '') state = 'pending'
  // `qr` 是 Marvis 那两个链路的字段名（同源图片地址：`/api/marvis/auth/qr.*`）。
  // 原来只认 `qr_image` / `qr_svg_url`，于是 Marvis 的二维码永远不显示。
  const qrImage = pickString(data, ['qr_image', 'qr_svg_url', 'qr'])
  const userCode = pickString(data, ['user_code'])
  const mode = pickString(data, ['mode'])
  const needCallback = Boolean(data.need_callback) || mode === 'manual'
  // `ready` 缺省按「有图就算好了」处理：老后端 / 别的平台没有这个字段。
  const qrReady = data.ready === undefined ? Boolean(qrImage) : Boolean(data.ready)
  return {
    state,
    url,
    accountId,
    message,
    ...(qrImage ? { qrImage } : {}),
    ...(userCode ? { userCode } : {}),
    needCallback,
    ...(mode ? { mode } : {}),
    qrReady,
    ...(data.scanned === true ? { scanned: true } : {}),
  }
}

/** 步骤条文案（授权流程）。 */
export const AUTH_STEPS = ['打开授权地址', '等待确认 / 回调', '账号入池'] as const

export function authStepIndex(view: BrowserAuthView): number {
  if (view.state === 'idle') return 0
  if (view.state === 'opened' || view.state === 'pending') return 1
  if (view.state === 'scanned') return 1
  if (view.state === 'authorized') return 2
  return 1
}

/** 手机号校验（宽松：只挡空值与明显不合法；真实校验在上游）。 */
export function validatePhoneForm(
  form: PhoneForm,
  needsPassword = false,
  translate?: Translate,
): Record<string, string> {
  const tr = translate ?? defaultTranslate
  const errors: Record<string, string> = {}
  const digits = String(form.phone || '').replace(/\D/g, '')
  if (!digits) errors.phone = tr('add.phone.missing')
  else if (digits.length < 6 || digits.length > 15) errors.phone = tr('add.phone.length')
  if (!String(form.code || '').trim()) errors.code = tr('add.phone.code')
  if (needsPassword && !String(form.password || '').trim()) errors.password = tr('add.phone.password')
  return errors
}

/** 手机号打码（列表/提示里不显示完整号码）。 */
export function maskPhone(phone: string): string {
  const digits = String(phone || '').replace(/\D/g, '')
  if (!digits) return ''
  if (digits.length <= 7) return digits.slice(0, 2) + '****'
  return digits.slice(0, 3) + '****' + digits.slice(-4)
}

/** 手动添加的凭证提示（按平台给出可复制的说明，不含平台分支逻辑的副作用）。 */
export function manualHint(
  spec: PlatformAddSpec | null | undefined,
  translate?: Translate,
): string {
  const tr = translate ?? defaultTranslate
  const storage = storageOf(spec)
  if (storage === 'workbuddy' || storage === 'codebuddy') return tr('add.manual.hintWorkbuddy')
  if (storage === 'xingchi') return tr('add.manual.hintXingchi')
  return tr('add.manual.hintOther')
}

/** 导入时后端要的 storage 键。 */
export function importStorageOf(spec: PlatformAddSpec | null | undefined): string {
  return storageOf(spec) || 'workbuddy'
}

/** 导入方式说明（WB 走 items，其余平台走原文 text）。 */
export function importModeOf(spec: PlatformAddSpec | null | undefined): 'items' | 'text' {
  const storage = importStorageOf(spec)
  return storage === 'workbuddy' || storage === 'codebuddy' ? 'items' : 'text'
}

/** 导入时是否跳过上游验证（只允许「刚导出的备份」场景）。 */
export function defaultVerify(spec: PlatformAddSpec | null | undefined): boolean {
  return importModeOf(spec) === 'items'
}

/** 国家区号候选（旧版 phone-session 的常用区号）。 */
export const COUNTRY_CODES: Array<{ label: string; value: string }> = [
  { label: '+86 中国大陆', value: '+86' },
  { label: '+852 中国香港', value: '+852' },
  { label: '+853 中国澳门', value: '+853' },
  { label: '+886 中国台湾', value: '+886' },
  { label: '+1 美国/加拿大', value: '+1' },
  { label: '+81 日本', value: '+81' },
  { label: '+65 新加坡', value: '+65' },
]

const COUNTRY_KEY: Record<string, Parameters<Translate>[0]> = {
  '+86': 'add.country.cn',
  '+852': 'add.country.hk',
  '+853': 'add.country.mo',
  '+886': 'add.country.tw',
  '+1': 'add.country.na',
  '+81': 'add.country.jp',
  '+65': 'add.country.sg',
}

/** 区号候选（文案跟随语言；value 不变）。 */
export function countryCodes(translate?: Translate): Array<{ label: string; value: string }> {
  const tr = translate ?? defaultTranslate
  return COUNTRY_CODES.map((item) => ({
    label: COUNTRY_KEY[item.value] ? tr(COUNTRY_KEY[item.value]) : item.label,
    value: item.value,
  }))
}

/** 添加成功后的账号文案（旧版 submitAddAccount 的三种结果）。 */
export function addResultText(
  result: AddAccountResult,
  platformLabel: string,
  translate?: Translate,
): string {
  const tr = translate ?? defaultTranslate
  if (result.duplicated) return tr('add.result.duplicated', { id: result.id })
  return tr('add.result.added', {
    name: result.name || tr('add.result.account'),
    platform: platformLabel,
  })
}

/** 导入结果文案（added / updated / skipped / errors）。 */
export function importLocalText(result: ImportLocalResult, translate?: Translate): string {
  const tr = translate ?? defaultTranslate
  const parts = [
    tr('add.import.added', { count: result.added || 0 }),
    tr('add.import.updated', { count: result.updated || 0 }),
    tr('add.import.skipped', { count: result.skipped || 0 }),
  ]
  if (result.errors && result.errors.length) {
    parts.push(tr('add.import.failed', { count: result.errors.length }))
  }
  return parts.join(' · ')
}

/** 扫描项到期时间展示。 */
export function scanExpiresText(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === '') return ''
  if (typeof value === 'number') return fmtTime(value)
  return String(value)
}
