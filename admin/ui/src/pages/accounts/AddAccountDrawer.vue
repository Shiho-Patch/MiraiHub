<script setup lang="ts">
/**
 * 账号池 · 添加账号抽屉（S26 的全部添加方式，从 AccountsPage 拆出）。
 *
 * 一个抽屉按 kind 切换内容：手动添加 / 导入（粘贴 → 预览 → 勾选）/ 扫描本机 / 手机号登录 / 浏览器授权。
 * 方式是否可用来自平台能力声明（api/account-add.ts:addMethodsFor），页面不写 if(platform==)。
 *
 * 事件：
 *   · added —— 账号已入池（页面刷新列表）；
 *   · job   —— 导入是后台任务，把 job 快照交给页面的进度条 / JobProgress 轮询。
 * 关闭或卸载时停掉倒计时与授权轮询。
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { NCheckbox, NInput, NModal, NSelect } from 'naive-ui'
import { Btn, ErrorBlock, FormDrawer, FormField } from '@/components'
import SmsCaptchaButton from '@/components/SmsCaptchaButton.vue'
import AliyunCaptcha4Button from '@/components/AliyunCaptcha4Button.vue'
import { http } from '@/api/http'
import { useToast } from '@/composables'
import { copyText } from '@/composables/useCopy'
import { failureText } from '@/utils/error'
import { useI18n } from '@/i18n'
import type { Translate } from '@/i18n'
import type { AccountJobSnapshot } from '@/api/accounts'
import {
  addAccountManually,
  addResultText,
  authStateOf,
  authStepIndex,
  beginBrowserAuth,
  beginManualAuth,
  cancelBrowserAuth,
  buildImportSubmission,
  countryCodes,
  defaultVerify,
  flowOf,
  importAccountsAsync,
  importLocalAccounts,
  importLocalText,
  importModeOf,
  importPlatformLocal,
  importStorageOf,
  manualHint,
  maskPhone,
  parseImportSources,
  platformScanRows,
  platformScanSummary,
  pollBrowserAuth,
  preparePhoneFlow,
  scanLocalAccounts,
  scanPlatformLocal,
  scanPreviewRows,
  scanSummary,
  scanTargetOf,
  storageOf,
  submitAuthFallback,
  sendPhoneCode,
  selectPhoneAccount,
  validatePhoneForm,
  verifyPhoneCode,
  type BrowserAuthView,
  type ImportParseResult,
  type ImportTextFile,
  type PhoneForm,
  type PlatformAddSpec,
  type PlatformScanPayload,
  type ScanLocalPayload,
  type ScanPreviewRow,
} from '@/api/account-add'
import type { AddDrawerKind } from './types'

const props = defineProps<{
  show: boolean
  kind: AddDrawerKind
  spec: PlatformAddSpec | null
  platformName: string
  /**
   * 部署级能力：本机扫描是否可用（`/api/platforms` 的 `capabilities.local_scan`）。
   *
   * 由页面传进来而不是在抽屉里读 store：抽屉要能被单独挂载（单测 / 预览），
   * 依赖 Pinia store 会让「没有 app.use(pinia)」的宿主直接抛错。
   * `undefined`（老后端 / 老调用方）= 按可用处理。
   */
  localScanAllowed?: boolean
  /** 不可用时展示给用户的原因（后端 `capabilities.local_scan.reason`）。 */
  localScanReason?: string
}>()

const emit = defineEmits<{
  (event: 'update:show', value: boolean): void
  (event: 'added'): void
  (event: 'job', snapshot: AccountJobSnapshot): void
}>()

const { t } = useI18n()
const toast = useToast()

/**
 * 部署级能力：`APP_ENV=prod` 时后端把 `scan-local` / `import-local` / `inject`
 * 一律 404（admin/env_guard.py）。这里在**发请求之前**就拦住并说明原因，
 * 不要让用户看到「扫描本机失败：Not Found」。
 */
const localScanBlocked = computed(() => props.localScanAllowed === false)
const localScanReason = computed(
  () => props.localScanReason || t('add.method.scanBlocked'),
)

const countryOptions = computed(() => countryCodes(t))
/**
 * 步骤条：平台可以在流程里声明自己的三步（`flow.steps`）。
 *
 * 免浏览器流程（AStudio 手机号 + 验证码）没有「授权地址」这一步，
 * 用通用文案会让第一步就写着「打开授权地址」而页面上根本没有地址。
 */
const authSteps = computed(() => {
  const keys = flowOf(props.spec)?.steps
  const list = keys && keys.length === 3
    ? keys
    : ['page.accounts.authStepOpen', 'page.accounts.authStepWait',
       'page.accounts.authStepPool']
  return list.map((key) => t(key as Parameters<Translate>[0]))
})

const TITLE_KEY = {
  manual: 'page.accounts.addModeManual',
  import: 'page.accounts.importAccounts',
  scan: 'page.accounts.scan',
  phone: 'add.method.phone',
  authorize: 'add.method.authorize',
} as const

/** 授权入口的标题：平台给了 `authorizeLabelKey` 就用它（WorkBuddy 不是扫码）。 */
function titleOf(kind: AddDrawerKind): string {
  const flow = flowOf(props.spec)
  if (kind === 'authorize' && flow?.authorizeLabelKey) {
    return t(flow.authorizeLabelKey as Parameters<Translate>[0])
  }
  return t(TITLE_KEY[kind])
}

const title = computed(() =>
  t('page.accounts.addJoin', { title: titleOf(props.kind), platform: props.platformName }),
)

function close(): void {
  emit('update:show', false)
}

/* ---------------- 手动添加 ---------------- */
const manualName = ref('')
const manualJson = ref('')
const manualBusy = ref(false)

async function submitManual(): Promise<void> {
  const text = manualJson.value.trim()
  if (!text) {
    toast.error(t('page.accounts.manualJsonRequired'))
    return
  }
  manualBusy.value = true
  try {
    const result = await addAccountManually({ name: manualName.value.trim(), auth_json: text })
    toast.success(addResultText(result, props.platformName, t))
    close()
    emit('added')
  } catch (error) {
    toast.error(failureText(t('page.accounts.addSubmit'), error))
  } finally {
    manualBusy.value = false
  }
}

/* ---------------- 导入 ---------------- */
/**
 * 两种入口**必须分开**（用户 2026-12-02 报障）：
 *   · 导入账号 = 从本机**选 .info 文件**（WorkBuddy 客户端 data 目录里就是这种东西，
 *     一个文件一个号），选完预览、勾选、入库；
 *   · 手动添加 = 把凭证 JSON **粘贴**进文本框。
 * 之前两者都是「一个文本框 + 粘贴」，用户看到的是「这俩不是一个功能吗」。
 *
 * 粘贴仍然保留，但收进「或粘贴文本」折叠区 —— 有些平台导出的是 JSONL 文本，
 * 没有可选的单文件；主路径是文件。
 */
const importText = ref('')
const importVerify = ref(true)
const importBusy = ref(false)
const importSelected = ref<number[]>([])
/** 已选中的文件（读成文本后统一走预览；`.info` 每份就是一个凭证）。 */
const importFiles = ref<ImportTextFile[]>([])
const importFileInput = ref<HTMLInputElement | null>(null)
const importPasting = ref(false)
const importReading = ref(false)
const importMode = computed(() => importModeOf(props.spec))
const importXingchi = computed(() => importStorageOf(props.spec) === 'xingchi')

/** 文件优先；没有文件才解析粘贴文本。 */
const importPreview = computed<ImportParseResult>(() =>
  parseImportSources(importText.value, importFiles.value, props.spec, t),
)
const importRows = computed(() => importPreview.value.rows)

watch(importRows, (rows) => {
  importSelected.value = rows.filter((row) => row.selected).map((row) => row.index)
})

function pickImportFiles(): void {
  importFileInput.value?.click()
}

/** 文件大小（.info 通常几 KB，这里只要求「看得出大小」，不追求单位换行）。 */
function formatFileSize(bytes: number): string {
  const value = Number(bytes) || 0
  if (value < 1024) return value + ' B'
  if (value < 1024 * 1024) return (value / 1024).toFixed(1) + ' KB'
  return (value / 1048576).toFixed(1) + ' MB'
}

async function onImportFilesPicked(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement | null
  const list = Array.from(input?.files || [])
  if (!list.length) return
  importReading.value = true
  try {
    const added: ImportTextFile[] = []
    let totalBytes = importFiles.value.reduce((sum, file) => sum + file.size, 0)
    for (const file of list) {
      // JSONL backups can contain thousands of credentials. Bound the whole
      // selection rather than treating every large backup as an invalid file.
      if (totalBytes + file.size > 32 * 1024 * 1024) {
        toast.error(t('page.accounts.importFileTooBig', { name: file.name }))
        continue
      }
      try {
        added.push({ name: file.name, size: file.size, text: await file.text() })
        totalBytes += file.size
      } catch {
        toast.error(t('page.accounts.importFileUnreadable', { name: file.name }))
      }
    }
    if (added.length) {
      importFiles.value = [...importFiles.value, ...added]
      importPasting.value = false
    }
  } finally {
    importReading.value = false
    // 允许再次选择同名文件（否则第二次选同一个文件不触发 change）
    if (input) input.value = ''
  }
}

function removeImportFile(index: number): void {
  importFiles.value = importFiles.value.filter((_, item) => item !== index)
}

function toggleImportRow(index: number, checked: boolean): void {
  const next = new Set(importSelected.value)
  if (checked) next.add(index)
  else next.delete(index)
  importSelected.value = [...next]
}

async function submitImport(): Promise<void> {
  if (importBusy.value || importReading.value) return
  const input = buildImportSubmission(props.spec, importRows.value, importSelected.value,
    importText.value, importFiles.value.length > 0, importVerify.value)
  if (!input) {
    toast.error(t('page.accounts.importNone'))
    return
  }
  importBusy.value = true
  try {
    const snapshot = await importAccountsAsync(input)
    close()
    emit('job', snapshot as unknown as AccountJobSnapshot)
  } catch (error) {
    toast.error(failureText(t('page.accounts.importFailed'), error))
  } finally {
    importBusy.value = false
  }
}

/* ---------------- 扫描本机 ---------------- */
const scanLoading = ref(false)
const scanPayload = ref<ScanLocalPayload | null>(null)
const scanPlatformPayload = ref<PlatformScanPayload | null>(null)
const scanRows = ref<ScanPreviewRow[]>([])
const scanSelected = ref<string[]>([])
const scanError = ref('')
const scanBusy = ref(false)

/**
 * 「扫描本机」打哪一组接口（issue #127）。
 *
 * 默认平台走 `/api/accounts/scan-local`（通用接口，只认 WorkBuddy 凭证目录）；
 * 其余平台走各自的 `/api/<storage>/scan-local`，否则 CodeArts 抽屉里会列出
 * 并「导入」WorkBuddy 的号 —— 用户看到的是「扫描到了但导不进这个平台」。
 */
const scanTarget = computed(() => scanTargetOf(props.spec))

async function loadScan(): Promise<void> {
  scanLoading.value = true
  scanError.value = ''
  if (localScanBlocked.value) {
    // 部署关掉了这一族：不发请求（一定是 404），直接把原因写在抽屉里。
    scanRows.value = []
    scanPayload.value = null
    scanPlatformPayload.value = null
    scanLoading.value = false
    scanError.value = localScanReason.value
    return
  }
  try {
    if (scanTarget.value.generic) {
      const payload = await scanLocalAccounts()
      scanPayload.value = payload
      scanPlatformPayload.value = null
      scanRows.value = scanPreviewRows(payload, t)
    } else {
      const payload = await scanPlatformLocal(scanTarget.value.prefix)
      scanPayload.value = null
      scanPlatformPayload.value = payload
      scanRows.value = platformScanRows(payload, t)
    }
    scanSelected.value = scanRows.value.filter((row) => row.selected).map((row) => row.file)
  } catch (error) {
    scanError.value = failureText(t('page.accounts.scanScanFailed'), error)
    toast.error(scanError.value)
  } finally {
    scanLoading.value = false
  }
}

const scanSummaryText = computed(() =>
  scanTarget.value.generic
    ? scanSummary(scanPayload.value, scanRows.value, t)
    : platformScanSummary(scanPlatformPayload.value, scanRows.value, t),
)

function toggleScanRow(file: string, checked: boolean): void {
  const next = new Set(scanSelected.value)
  if (checked) next.add(file)
  else next.delete(file)
  scanSelected.value = [...next]
}

async function submitScan(): Promise<void> {
  if (localScanBlocked.value) {
    toast.warning(localScanReason.value)
    return
  }
  if (!scanSelected.value.length) {
    toast.error(t('page.accounts.scanSelectFirst'))
    return
  }
  scanBusy.value = true
  try {
    const result = scanTarget.value.generic
      ? await importLocalAccounts(scanSelected.value)
      : await importPlatformLocal(scanTarget.value.prefix, scanSelected.value)
    toast.success(t('page.accounts.scanImported', { summary: importLocalText(result, t) }))
    close()
    emit('added')
  } catch (error) {
    toast.error(failureText(t('page.accounts.scanFailed'), error))
  } finally {
    scanBusy.value = false
  }
}

/* ---------------- 手机号登录 ---------------- */
const phoneCountry = ref('+86')
const phoneNumber = ref('')
const phoneCode = ref('')
const phonePassword = ref('')
const phoneName = ref('')
const phoneSession = ref<Record<string, unknown>>({})
const phoneSending = ref(false)
const phoneBusy = ref(false)
/**
 * 手机号流程的人机验证声明（目前只有科搭 Codar 用：阿里云 Captcha4）。
 *
 * 有声明就在抽屉里内嵌验证码控件，用户自己拖一次 —— 不弹外部浏览器、
 * 不唤起客户端。没声明的平台继续用原来的极验按钮 / 直接发码。
 */
const phoneCaptcha = computed(() => flowOf(props.spec)?.captcha || null)
const captchaConfig = ref<{ captcha_id: string; sdk_url: string } | null>(null)

async function ensureCaptchaConfig(): Promise<void> {
  const conf = phoneCaptcha.value
  if (!conf || captchaConfig.value) return
  try {
    captchaConfig.value = await http<{ captcha_id: string; sdk_url: string }>(
      'GET', conf.configPath)
  } catch {
    // 拿不到就用普通按钮：发码会被人机验证挡下，但服务端给的是具体文案
    // （「人机验证结果不完整（缺 …）」），比静默失败强。
    captchaConfig.value = null
  }
}
const phoneCountdown = ref(0)
const phoneErrors = ref<Record<string, string>>({})
const phoneNeedsPassword = ref(false)
//: 手机号关联多个账号时的候选（个人号 / 企业号），由前端弹框让用户选。
const phoneChoices = ref<Array<{ index: number; name: string; hint: string }>>([])
const phoneChoiceOpen = ref(false)
const phoneChoiceBusy = ref(false)
let countdownTimer: ReturnType<typeof setInterval> | null = null

/**
 * 归一化后端给的候选账号。
 *
 * `index` 是服务端会话里的下标（不是 OneID 的 account_id）；只认整数，
 * 因为提交时原样回给 `/api/login/select`。
 */
function normalizeChoices(raw: unknown): Array<{ index: number; name: string; hint: string }> {
  if (!Array.isArray(raw)) return []
  return raw.map((item, pos) => {
    const row = (item || {}) as Record<string, unknown>
    return {
      index: Number(row.index ?? pos),
      name: String(row.name || '').trim() || `账号 ${pos + 1}`,
      hint: String(row.hint || '').trim(),
    }
  }).filter(row => Number.isInteger(row.index) && row.index >= 0)
}

function stopCountdown(): void {
  if (countdownTimer) {
    clearInterval(countdownTimer)
    countdownTimer = null
  }
}

function startCountdown(): void {
  stopCountdown()
  phoneCountdown.value = 60
  countdownTimer = setInterval(() => {
    if (phoneCountdown.value <= 1) {
      phoneCountdown.value = 0
      stopCountdown()
      return
    }
    phoneCountdown.value -= 1
  }, 1000)
}

function resetPhone(): void {
  stopCountdown()
  phoneNumber.value = ''
  phoneCode.value = ''
  phonePassword.value = ''
  phoneName.value = ''
  phoneSession.value = {}
  phoneErrors.value = {}
  phoneCountdown.value = 0
  phoneNeedsPassword.value = false
  phoneChoices.value = []
  phoneChoiceOpen.value = false
  phoneChoiceBusy.value = false
}

function phoneForm(): PhoneForm {
  return {
    country: phoneCountry.value,
    phone: phoneNumber.value,
    code: phoneCode.value,
    password: phonePassword.value,
    name: phoneName.value,
  }
}

/**
 * 发码。
 *
 * `extra` 是人机验证结果（目前只有阿里云 Captcha4 会传四元组）：
 * 舱里内嵌的验证码控件拖完 → 四元组 → 这里 → 拼进 `send.body` 第三参。
 */
async function onSendCode(extra?: Record<string, unknown>): Promise<void> {
  const form = phoneForm()
  const errors = validatePhoneForm({ ...form, code: 'pending' }, false, t)
  delete errors.code
  phoneErrors.value = errors
  if (Object.keys(errors).length) return
  phoneSending.value = true
  try {
    if (!Object.keys(phoneSession.value).length) {
      phoneSession.value = await preparePhoneFlow(props.spec, form)
    }
    const result = await sendPhoneCode(props.spec, form, phoneSession.value, t, extra)
    phoneSession.value = { ...phoneSession.value, ...result }
    startCountdown()
    toast.success(t('page.accounts.phoneSent', { phone: maskPhone(form.phone) }))
  } catch (error) {
    toast.error(failureText(t('page.accounts.phoneSendFailed'), error))
  } finally {
    phoneSending.value = false
  }
}

async function onVerifyPhone(): Promise<void> {
  const form = phoneForm()
  const errors = validatePhoneForm(form, phoneNeedsPassword.value, t)
  phoneErrors.value = errors
  if (Object.keys(errors).length) return
  phoneBusy.value = true
  try {
    const result = await verifyPhoneCode(props.spec, form, phoneSession.value, t)
    if (result.need_password || result.needs_password) {
      phoneNeedsPassword.value = true
      toast.info(t('page.accounts.phoneNeedPassword'))
      return
    }
    // 多账号：不能替用户选（上游默认给的第一个常常是企业号）。
    if (result.needs_account || result.needsAccount) {
      const rows = normalizeChoices(result.accounts)
      if (!rows.length) throw new Error(t('page.accounts.phoneChooseFailed'))
      phoneChoices.value = rows
      phoneChoiceOpen.value = true
      return
    }
    finishPhone(result)
  } catch (error) {
    toast.error(failureText(t('page.accounts.phoneFailed'), error))
  } finally {
    phoneBusy.value = false
  }
}

/** 用户选好账号后继续登录（与验证码成功后的收尾完全一致）。 */
async function onChooseAccount(index: number): Promise<void> {
  if (phoneChoiceBusy.value) return
  phoneChoiceBusy.value = true
  try {
    const result = await selectPhoneAccount(props.spec, phoneForm(), phoneSession.value, index, t)
    if (result.needs_account || result.needsAccount) {
      const rows = normalizeChoices(result.accounts)
      if (rows.length) phoneChoices.value = rows
      return
    }
    phoneChoiceOpen.value = false
    finishPhone(result)
  } catch (error) {
    toast.error(failureText(t('page.accounts.phoneFailed'), error))
  } finally {
    phoneChoiceBusy.value = false
  }
}

function finishPhone(result: Record<string, unknown>): void {
  // 服务端把账号名放在 account.name 里；也兼容直接回 name 的实现。
  const account = (result.account || {}) as Record<string, unknown>
  const name = typeof account.name === 'string'
    ? account.name
    : (typeof result.name === 'string' ? result.name : '')
  toast.success(name ? t('page.accounts.phoneAddedNamed', { name }) : t('page.accounts.phoneAdded'))
  close()
  resetPhone()
  emit('added')
}

/* ---------------- 浏览器授权 ---------------- */
const authView = ref<BrowserAuthView>({ state: 'idle', url: '', accountId: 0, message: '' })
const authSession = ref<Record<string, unknown>>({})
const authBusy = ref(false)
const fallbackValue = ref('')
const fallbackUsername = ref('')
const fallbackPassword = ref('')
const authFallback = computed(() => flowOf(props.spec)?.fallback)
const fallbackReady = computed(() => (
  authFallback.value?.kind === 'password' || authFallback.value?.kind === 'sms'
) ? Boolean(fallbackUsername.value.trim() && fallbackPassword.value)
  : Boolean(fallbackValue.value.trim()))

/**
 * 登录方式（QQ / 微信…）。
 *
 * 由平台声明驱动（`flowOf(spec).loginTypes`），页面不写 `if (platform === 'marvis')`。
 * Marvis 两种都能登 —— 早期只有 QQ，微信根本没入口，用户看到的就是
 * 「微信的二维码显示不出来」。切换时如果已经发起过，直接重新发起：
 * 让用户自己再找一次按钮是把简单事变复杂。
 */
const authLoginTypes = computed(() => flowOf(props.spec)?.loginTypes || [])
const authLoginType = ref('')

function defaultLoginType(): string {
  return authLoginTypes.value[0]?.value || ''
}

/** 选中的登录方式是不是「行内切换」有意义（只有一种就不显示选择器）。 */
const showLoginTypes = computed(() => authLoginTypes.value.length > 1)
const loginTypeOptions = computed(() => authLoginTypes.value.map((item) => ({
  value: item.value,
  label: t(item.labelKey as Parameters<Translate>[0]),
})))

watch(authLoginTypes, (list) => {
  if (!list.some((item) => item.value === authLoginType.value)) {
    authLoginType.value = list[0]?.value || ''
  }
}, { immediate: true })

/** 二维码图的第几次重试（服务端首图要 2~10 秒，`<img>` 早请求会 404）。 */
const qrRetry = ref(0)
const qrSrc = computed(() => {
  const base = authView.value.qrImage || ''
  if (!base) return ''
  return qrRetry.value ? `${base}${base.includes('?') ? '&' : '?'}r=${qrRetry.value}` : base
})
/** 二维码还没出来时占的地方（不能留白，否则用户以为卡死了）。 */
const showQrPlaceholder = computed(() => (
  // 只有**声明了二维码**的平台才占位：AStudio 这种手机号 + 验证码的流程
  // 永远不会有二维码，占个「正在生成二维码…」的框纯属误导。
  Boolean(flowOf(props.spec)?.qr)
  && !authView.value.qrImage
  // 已经有「打开授权页」地址的（WorkBuddy 官方页接力那种）根本不是扫码流程，
  // 给它挂个「正在生成二维码」是纯误导。
  && !authView.value.url
  && authView.value.state !== 'idle'
  && authView.value.state !== 'failed'
  && authView.value.state !== 'authorized'
))

watch(() => authView.value.qrImage, () => {
  qrRetry.value = 0
})

function onQrError(): void {
  // 12 次 × 700ms ≈ 8 秒，覆盖 QQ 首图最慢的那一档
  if (qrRetry.value >= 12) return
  qrRetry.value += 1
}

/**
 * 是否跑在安卓壳（APK）里。
 *
 * APK 的 WebView 在 `await` 之后调 `window.open` 会丢掉「用户手势」，
 * `MainActivity.onCreateWindow` 直接 `return false` —— 现象就是点了没反应。
 * 所以壳里必须用**同窗口** `<a href>` 跳转：WebView 的
 * `shouldOverrideUrlLoading → route() → external()` 会把它交给系统浏览器，
 * 而页面本身留在原地（`route()` 返回 true，导航被拦下）。
 */
const androidShell = typeof window !== 'undefined'
  && Boolean((window as unknown as { WBAndroid?: unknown }).WBAndroid)
const authOpenTarget = computed(() => (androidShell ? '_self' : '_blank'))

/** 平台是否提供「授权页 + 回调提交」这条兜底链路（Marvis 有）。 */
const authManualFlow = computed(() => flowOf(props.spec)?.manual)
const canSwitchManual = computed(() => Boolean(authManualFlow.value) && !authView.value.needCallback)

/**
 * 服务端浏览器的实时画面（只有 `mode=screen` 才有）。
 *
 * 平台在**服务器上**开了浏览器、但服务器没有桌面（Linux + Xvfb）时，
 * 后端回执带 `mode: 'screen'` 和画面页地址。这一档必须内嵌：
 * 画面页在用户自己的浏览器里是打不开图面的（帧来自服务端会话），
 * 弹新标签页只会给用户一个 `sid` 失效的 410。
 */
const authScreenUrl = computed(() => (
  authView.value.mode === 'screen' ? authView.value.url || '' : ''
))

/**
 * 回调输入框是否显示。
 *
 * `callback` 类的兜底原先只在会话里有 `nonce` 时才显示（Trae 的写法），
 * 而 Marvis 用的是 `auth_id` —— 手机端整条路都靠这个输入框收尾，
 * 所以再认服务端明确的 `need_callback` / `mode=manual`。
 */
const authFallbackVisible = computed(() => {
  const fallback = authFallback.value
  if (!fallback) return false
  if (fallback.kind !== 'callback') return true
  return Boolean(authSession.value.nonce || authView.value.needCallback || authView.value.mode === 'manual')
})

/** 兜底入口的种类（模板里用；`authFallback` 本身可能是 undefined）。 */
const authFallbackKind = computed(() => authFallback.value?.kind || 'callback')

/** 兜底入口的说明文案：平台给了 hintKey 就用它，否则用通用文案。 */
const authFallbackHint = computed(() => (
  authFallback.value?.hintKey
  || `page.accounts.authFallback.${authFallbackKind.value}`
) as Parameters<Translate>[0])

const authTicks = ref(0)
let authTimer: ReturnType<typeof setInterval> | null = null
let authGeneration = 0
let authPolling = false

function stopAuthPoll(): void {
  authGeneration += 1
  authPolling = false
  if (authTimer) {
    clearInterval(authTimer)
    authTimer = null
  }
}

function resetAuth(): void {
  stopAuthPoll()
  authTicks.value = 0
  authView.value = { state: 'idle', url: '', accountId: 0, message: '' }
  authSession.value = {}
  fallbackValue.value = ''
  fallbackUsername.value = ''
  fallbackPassword.value = ''
  qrRetry.value = 0
  authLoginType.value = defaultLoginType()
}

/**
 * 收掉服务端那条授权会话。
 *
 * 为什么不靠服务端 TTL：Marvis 一个会话就是一个 headless 浏览器进程，
 * WorkBuddy 一个会话是一个上游连接池。用户点「取消 / 重新发起」之后还让它们
 * 躺几分钟，等于把「点了取消」当半个假的（实测残留几十个 msedge 之后，
 * 新的扫码会话直接出不了码）。
 *
 * 只在**还没成功**时发：已经入池的会话再取消一次没意义。
 */
function cancelAuthSession(): void {
  const session = authSession.value
  const id = String(session.sid || session.auth_id || '')
  authSession.value = {}
  if (!id || authView.value.state === 'authorized') return
  // fire-and-forget：取消失败不该弹错误打断用户
  void cancelBrowserAuth(props.spec, { ...session }).catch(() => undefined)
}

/** 短信验证码已由服务端发出（滑块那一步在 SmsCaptchaButton 里）。 */
function onSmsSent(): void {
  toast.success(t('page.accounts.phoneSent', { phone: maskPhone(fallbackUsername.value) }))
}

/** 滑块 / 发码出错：如实显示上游或 SDK 的话，不吞掉。 */
function onSmsError(message: string): void {
  toast.error(message)
}

async function onSubmitAuthFallback(): Promise<void> {
  if (authBusy.value || !fallbackReady.value) return
  const generation = authGeneration
  authBusy.value = true
  try {
    const payload = await submitAuthFallback(props.spec, {
      value: fallbackValue.value, username: fallbackUsername.value, password: fallbackPassword.value,
    }, authSession.value)
    if (generation !== authGeneration || !props.show) return
    const view = authStateOf(payload)
    if (view.state === 'authorized') {
      stopAuthPoll()
      toast.success(t('page.accounts.authSuccess'))
      close()
      resetAuth()
      emit('added')
    } else {
      authSession.value = { ...authSession.value, ...payload }
      authView.value = authStateOf(authSession.value)
      if (view.state === 'failed') stopAuthPoll()
    }
  } catch (error) {
    if (generation === authGeneration && props.show) toast.error(failureText(t('page.accounts.authBeginFailed'), error))
  } finally {
    authBusy.value = false
  }
}

async function onBeginAuth(): Promise<void> {
  stopAuthPoll()
  const generation = authGeneration
  authBusy.value = true
  qrRetry.value = 0
  cancelAuthSession()          // 换方式 / 重开之前，先放掉上一条会话
  try {
    const payload = await beginBrowserAuth(props.spec, t, {
      loginType: authLoginType.value || undefined,
    })
    if (generation !== authGeneration || !props.show) return
    if (storageOf(props.spec) === 'codar' && payload.auth_id) {
      payload.qr_image = '/api/codar/auth/qr.png?auth_id=' + encodeURIComponent(String(payload.auth_id))
    }
    // 小浣熊：后端 begin 回执可能只有原始内容 `qr_value`（没带图片地址）。
    // 抽屉只渲染 `qr_image`，缺了它就会一直停在「正在生成二维码…」。
    if (storageOf(props.spec) === 'raccoon' && payload.auth_id && !payload.qr_image) {
      payload.qr_image = '/api/raccoon/auth/qr.svg?auth_id=' + encodeURIComponent(String(payload.auth_id))
    }
    authSession.value = { ...payload }
    const view = authStateOf(payload)
    authView.value = view
    // 手机端别指望 window.open：`await` 之后用户手势已经丢了，WebView 的
    // `onCreateWindow` 会直接拒掉（点了没反应）。壳里交给下面那个
    // `<a :href>` 的同窗口跳转 → `shouldOverrideUrlLoading` → 系统浏览器。
    // 服务端已经起了独立浏览器（`opened`）或该平台明确声明 `autoOpenUrl: false`
    // 时，前端不再开标签页：那只会多一个登录页 + 一条无关报错。
    // 用户真正该操作的是那个独立窗口，界面上有链接可以点开。
    const serverOpened = payload.opened === true || flowOf(props.spec)?.autoOpenUrl === false
    if (!androidShell && view.url && !view.qrImage && !serverOpened) {
      try {
        window.open(view.url, '_blank', 'noopener,noreferrer')
      } catch {
        /* 弹窗被拦就只显示链接 */
      }
    }
    startAuthPoll()
  } catch (error) {
    toast.error(failureText(t('page.accounts.authBeginFailed'), error))
  } finally {
    authBusy.value = false
  }
}

/**
 * 主动切到「授权页 + 回调提交」。
 *
 * 手机端服务端本来就没有浏览器，`begin` 会自己回落；这个按钮用于 begin
 * 走了浏览器但无头浏览器后来异常（异步失败，前端只看到 failed）时手动切过去 ——
 * 否则用户只能干看着一个错误，没有任何可点的下一步。
 */
async function onBeginManual(): Promise<void> {
  stopAuthPoll()
  const generation = authGeneration
  authBusy.value = true
  cancelAuthSession()
  try {
    const payload = await beginManualAuth(props.spec, t, {
      loginType: authLoginType.value || undefined,
    })
    if (generation !== authGeneration || !props.show) return
    authSession.value = { ...payload }
    authView.value = authStateOf(payload)
    startAuthPoll()
  } catch (error) {
    toast.error(failureText(t('page.accounts.authBeginFailed'), error))
  } finally {
    authBusy.value = false
  }
}

/** 切换登录方式：已经发起过就直接按新方式重开，别让用户再找一次按钮。 */
async function onPickLoginType(value: string): Promise<void> {
  if (authBusy.value || value === authLoginType.value) return
  authLoginType.value = value
  const started = authView.value.state !== 'idle'
  if (!started) return
  const manualMode = authView.value.mode === 'manual' || Boolean(authView.value.needCallback)
  if (manualMode) await onBeginManual()
  else await onBeginAuth()
}

async function pollAuthOnce(): Promise<void> {
  if (authPolling || !props.show || props.kind !== 'authorize') return
  const generation = authGeneration
  authPolling = true
  try {
    const payload = await pollBrowserAuth(props.spec, authSession.value, t)
    if (generation !== authGeneration || !props.show) return
    authTicks.value = 0
    authSession.value = { ...authSession.value, ...payload }
    const view = authStateOf(authSession.value)
    authView.value = view
    if (view.state === 'authorized') {
      stopAuthPoll()
      toast.success(t('page.accounts.authSuccess'))
      close()
      resetAuth()
      emit('added')
    } else if (view.state === 'failed') {
      stopAuthPoll()
      toast.error(t('page.accounts.authFailed', { reason: view.message || t('page.accounts.authUnknownReason') }))
    }
  } catch (error) {
    if (generation !== authGeneration || !props.show) return
    authTicks.value += 1
    if (authTicks.value >= 3) {
      stopAuthPoll()
      toast.error(failureText(t('page.accounts.authPollFailed'), error))
    }
  } finally {
    if (generation === authGeneration) authPolling = false
  }
}

function startAuthPoll(): void {
  stopAuthPoll()
  authTicks.value = 0
  const deadline = Date.now() + Math.max(30, Number(authSession.value.expires_in) || 300) * 1000
  // 服务端给的键名是 `poll_interval`；`interval` 是早期约定，两个都认。
  // 原来只读 `interval`，于是无论后端说什么前端都按 2 秒轮（二维码换码后
  // 要晚一拍才能在界面上看见）。
  const interval = Math.max(1.5, Number(authSession.value.poll_interval)
    || Number(authSession.value.interval) || 2) * 1000
  authTimer = setInterval(() => {
    if (Date.now() >= deadline) {
      // 服务端那边同样会在 expires_in 到点时收掉会话并把状态判成 failed；
      // 这里先停下轮询，别让前端继续打一个已经没意义的接口。
      stopAuthPoll()
      authView.value = { ...authView.value, state: 'failed', message: t('page.accounts.authExpired') }
      return
    }
    void pollAuthOnce()
  }, interval)
}

async function copyAuthUrl(): Promise<void> {
  if (!authView.value.url) return
  const ok = await copyText(authView.value.url)
  if (ok) toast.success(t('page.accounts.authCopied'))
  else toast.error(t('common.copyFailed'))
}

const authStep = computed(() => authStepIndex(authView.value))

const authStateText = computed(() => {
  const state = authView.value.state
  if (state === 'authorized') return t('page.accounts.authAuthorized')
  if (state === 'failed') return t('page.accounts.authFailedState')
  if (state === 'idle') return t('page.accounts.authIdle')
  if (authView.value.scanned) return t('page.accounts.authScanned')
  return t('page.accounts.authWaiting')
})

/* ---------------- 打开 / 切换 / 提交 ---------------- */

function prepare(kind: AddDrawerKind): void {
  // 上一次没走完的授权会话先收掉（换方式 / 重新打开抽屉都会走到这里）
  cancelAuthSession()
  if (kind === 'scan') void loadScan()
  if (kind === 'phone') {
    resetPhone()
    // 内嵌验证码控件要先去服务端拿 captchaId / SDK 地址
    void ensureCaptchaConfig()
  }
  if (kind === 'authorize') resetAuth()
  if (kind === 'import') {
    importText.value = ''
    importSelected.value = []
    importFiles.value = []
    importPasting.value = false
    importVerify.value = defaultVerify(props.spec)
  }
  if (kind === 'manual') {
    manualName.value = ''
    manualJson.value = ''
  }
}

watch(
  () => [props.show, props.kind] as const,
  ([show, kind], previous) => {
    const [wasShown, previousKind] = previous || [false, undefined]
    if (!show) {
      // 关闭：停掉倒计时与授权轮询（离开流程就不要再打上游）。
      stopCountdown()
      stopAuthPoll()
      // 服务端那条会话也一起收掉：Marvis 是一个 headless 浏览器进程，
      // WorkBuddy 是一个上游连接池，只靠 TTL 回收会攒着不放。
      cancelAuthSession()
      fallbackValue.value = ''
      fallbackUsername.value = ''
      fallbackPassword.value = ''
      return
    }
    if (!wasShown || previousKind !== kind) prepare(kind)
    // 浏览器授权：点开就直接起浏览器，不让人再找一次「开始授权」按钮。
    // 只在这个入口自动发起一次（切回同一种方式不重复弹窗）。
    if (kind === 'authorize' && (!wasShown || previousKind !== kind)) {
      void onBeginAuth()
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  stopAuthPoll()
  stopCountdown()
  cancelAuthSession()
})

const submitText = computed(() => {
  if (props.kind === 'import') return t('page.accounts.addSubmitImport', { count: importSelected.value.length })
  if (props.kind === 'scan') return t('page.accounts.addSubmitScan', { count: scanSelected.value.length })
  if (props.kind === 'phone') return t('page.accounts.addSubmitPhone')
  if (props.kind === 'authorize') {
    return authView.value.state === 'idle' ? t('page.accounts.addSubmitAuthorizeStart') : t('page.accounts.addSubmitAuthorize')
  }
  return t('page.accounts.addSubmit')
})

const submitLoading = computed(
  () => manualBusy.value || importBusy.value || importReading.value || scanBusy.value || phoneBusy.value || authBusy.value,
)

function submit(): void {
  if (props.kind === 'manual') return void submitManual()
  if (props.kind === 'import') return void submitImport()
  if (props.kind === 'scan') return void submitScan()
  if (props.kind === 'phone') return void onVerifyPhone()
  if (props.kind === 'authorize') return void onBeginAuth()
}
</script>

<template>
  <FormDrawer
    :show="show"
    :title="title"
    size="lg"
    :submit-text="submitText"
    :submit-loading="submitLoading"
    @update:show="(value: boolean) => emit('update:show', value)"
    @submit="submit"
  >
    <template v-if="kind === 'manual'">
      <FormField :label="t('page.accounts.manualName')" :hint="t('page.accounts.manualNameHint')">
        <n-input
          v-model:value="manualName"
          :placeholder="t('page.accounts.manualNamePlaceholder')"
          maxlength="120"
          clearable
        />
      </FormField>
      <FormField :label="t('page.accounts.manualJson')" required :hint="manualHint(spec, t)">
        <n-input
          v-model:value="manualJson"
          type="textarea"
          :rows="10"
          class="acc-json"
          :placeholder="t('page.accounts.manualJsonPlaceholder')"
        />
      </FormField>
    </template>

    <template v-else-if="kind === 'import'">
      <!-- 主路径：选 .info 文件（工作台/客户端 data 目录里的那种，一个文件一个号） -->
      <div class="acc-filebar">
        <Btn variant="default" size="sm" :loading="importReading" @click="pickImportFiles">
          {{ t(importXingchi ? 'page.accounts.importPickBackupFiles' : 'page.accounts.importPickFiles') }}
        </Btn>
        <span class="acc-hint acc-hint--flat">{{ t(importXingchi ? 'page.accounts.importXingchiHint' : 'page.accounts.importPickHint') }}</span>
      </div>
      <input
        ref="importFileInput"
        class="hidden-input"
        type="file"
        multiple
        :accept="importXingchi ? '.info,.json,.jsonl,.txt,application/json,application/x-ndjson,text/plain' : '.info,.json,.txt,application/json,text/plain'"
        @change="onImportFilesPicked"
      />
      <ul v-if="importFiles.length" class="acc-files">
        <li v-for="(file, index) in importFiles" :key="file.name + index" class="acc-files__row">
          <span class="acc-files__name" :title="file.name">{{ file.name }}</span>
          <span class="acc-muted tnum">{{ formatFileSize(file.size) }}</span>
          <Btn variant="quiet" size="sm" @click="removeImportFile(index)">
            {{ t('page.accounts.importFileRemove') }}
          </Btn>
        </li>
      </ul>

      <button
        type="button"
        class="acc-paste-toggle"
        @click="importPasting = !importPasting"
      >
        {{ importPasting ? t('page.accounts.importPasteHide') : t('page.accounts.importOrPaste') }}
      </button>
      <FormField
        v-if="importPasting && !importFiles.length"
        :label="t('page.accounts.importPaste')"
        :hint="importXingchi ? t('page.accounts.importXingchiHint') : importMode === 'items' ? t('page.accounts.importHintItems') : t('page.accounts.importHintText')"
      >
        <n-input
          v-model:value="importText"
          type="textarea"
          :rows="8"
          class="acc-json"
          placeholder='{"uid":"...","auth":{...}}'
        />
      </FormField>

      <p class="acc-hint">
        {{ t('page.accounts.importParsed', { valid: importPreview.valid }) }}<template v-if="importPreview.invalid">{{
          t('page.accounts.importParsedInvalid', { invalid: importPreview.invalid })
        }}</template>
      </p>
      <ul v-if="importRows.length" class="acc-scan">
        <li v-for="row in importRows" :key="row.index" class="acc-scan__row" :class="{ 'is-invalid': !row.valid }">
          <n-checkbox
            :checked="importSelected.includes(row.index)"
            :disabled="!row.valid"
            @update:checked="(checked: boolean) => toggleImportRow(row.index, checked)"
          />
          <span class="acc-scan__name">
            {{ row.name || row.uid || t('page.accounts.importRowName', { index: row.index }) }}
            <small v-if="row.sourceIndex" class="acc-muted acc-import-source">
              {{ row.file ? row.file + ' · ' : '' }}{{ t('page.accounts.importSourceRecord', { index: row.sourceIndex }) }}<template v-if="row.sourceLine"> · {{
                t('page.accounts.importSourceLine', { line: row.sourceLine })
              }}</template>
            </small>
          </span>
          <span class="acc-muted">
            <template v-if="row.valid && row.uid">uid <span class="mono">{{ row.uid }}</span></template>
            <template v-else>{{ row.valid ? t('page.accounts.importStructureOk') : row.reason }}</template>
          </span>
        </li>
      </ul>
      <n-checkbox v-model:checked="importVerify" class="acc-verify">
        {{ t('page.accounts.importVerify') }}
      </n-checkbox>
    </template>

    <template v-else-if="kind === 'scan'">
      <div class="acc-scan__bar">
        <p class="acc-hint acc-hint--flat">
          {{ scanLoading ? t('page.accounts.scanLoading') : scanSummaryText }}
        </p>
        <Btn variant="quiet" size="sm" :loading="scanLoading" @click="loadScan()">
          {{ t('page.accounts.scanRescan') }}
        </Btn>
      </div>
      <ErrorBlock v-if="scanError" :title="scanError" :retry="false" compact />
      <ul v-if="scanRows.length" class="acc-scan">
        <li v-for="row in scanRows" :key="row.file" class="acc-scan__row">
          <n-checkbox
            :checked="scanSelected.includes(row.file)"
            :disabled="Boolean(row.error) || row.inPool"
            @update:checked="(checked: boolean) => toggleScanRow(row.file, checked)"
          />
          <span class="acc-scan__name">{{ row.name || row.uid || row.file }}</span>
          <span class="acc-muted">
            {{
              row.error
                ? row.error
                : row.inPool
                  ? t('page.accounts.scanInPool')
                  : row.active
                    ? t('page.accounts.scanActive')
                    : ''
            }}<template v-if="row.expires">{{ t('page.accounts.scanExpires', { time: row.expires }) }}</template>
          </span>
        </li>
      </ul>
      <p class="acc-hint">{{ t('page.accounts.scanNotice') }}</p>
    </template>

    <template v-else-if="kind === 'phone'">
      <FormField :label="t('page.accounts.phoneNumber')" :error="phoneErrors.phone">
        <div class="acc-phone">
          <n-select v-model:value="phoneCountry" :options="countryOptions" class="acc-phone__country" />
          <n-input
            v-model:value="phoneNumber"
            :placeholder="t('page.accounts.phonePlaceholderNumber')"
            maxlength="20"
          />
        </div>
      </FormField>
      <FormField :label="t('page.accounts.phoneCode')" :error="phoneErrors.code">
        <div class="acc-phone">
          <n-input
            v-model:value="phoneCode"
            :placeholder="t('page.accounts.phonePlaceholderCode')"
            maxlength="8"
          />
          <!-- 内嵌人机验证（阿里云 Captcha4）：用户在这里拖一次，
               拿到四元组直接发码 —— 不开浏览器、不唤起客户端。 -->
          <AliyunCaptcha4Button
            v-if="phoneCaptcha && captchaConfig"
            :config="captchaConfig"
            :label="t('page.accounts.phoneGetCode')"
            :disabled="phoneCountdown > 0 || phoneSending"
            @verified="(payload) => onSendCode(payload)"
            @error="onSmsError"
          />
          <Btn
            v-else
            variant="default"
            :loading="phoneSending"
            :disabled="phoneCountdown > 0 || phoneSending"
            @click="onSendCode()"
          >
            {{
              phoneCountdown > 0
                ? t('page.accounts.phoneResend', { seconds: phoneCountdown })
                : t('page.accounts.phoneGetCode')
            }}
          </Btn>
        </div>
      </FormField>
      <FormField
        v-if="phoneNeedsPassword"
        :label="t('page.accounts.phonePasswordLabel')"
        required
        :error="phoneErrors.password"
        :hint="t('page.accounts.phonePasswordHint')"
      >
        <n-input v-model:value="phonePassword" type="password" show-password-on="click" />
      </FormField>
      <p class="acc-hint">
        {{
          t('page.accounts.phoneNotice', {
            phone: maskPhone(phoneNumber) || t('page.accounts.phonePlaceholderNumber'),
          })
        }}
      </p>
      <!-- 一个手机号挂多个账号（个人号 + 企业号）时必须让用户选：
           上游默认回第一个，往往就是企业号 —— 直接采用等于替用户选了租户。 -->
      <n-modal
        v-model:show="phoneChoiceOpen"
        preset="card"
        class="acc-account-choice"
        :title="t('page.accounts.phoneChooseTitle')"
        :mask-closable="!phoneChoiceBusy"
        :closable="!phoneChoiceBusy"
      >
        <p class="acc-hint">{{ t('page.accounts.phoneChooseHint') }}</p>
        <div class="acc-account-choice__list">
          <button
            v-for="item in phoneChoices"
            :key="item.index"
            type="button"
            class="acc-account-choice__item"
            :disabled="phoneChoiceBusy"
            @click="onChooseAccount(item.index)"
          >
            <strong>{{ item.name }}</strong>
            <span v-if="item.hint">{{ item.hint }}</span>
          </button>
        </div>
      </n-modal>
    </template>

    <template v-else>
      <!-- 登录方式（QQ / 微信…）：平台声明了几种就显示几个，不写死平台判断 -->
      <div v-if="showLoginTypes" class="acc-login-type">
        <span class="acc-login-type__label">{{ t('page.accounts.authLoginType') }}</span>
        <div class="acc-login-type__options">
          <button
            v-for="item in loginTypeOptions"
            :key="item.value"
            type="button"
            class="acc-login-type__item"
            :class="{ 'is-active': item.value === authLoginType }"
            :disabled="authBusy"
            @click="onPickLoginType(item.value)"
          >
            {{ item.label }}
          </button>
        </div>
      </div>
      <ol class="acc-steps">
        <li
          v-for="(step, index) in authSteps"
          :key="step"
          :class="{ 'is-done': index < authStep, 'is-active': index === authStep }"
        >
          <span class="acc-steps__index">{{ index + 1 }}</span>
          <span>{{ step }}</span>
        </li>
      </ol>
      <!-- 服务端无头浏览器的实时画面：在抽屉里直接登录，
           不 new 标签页、不跳系统浏览器、手机端也一样。 -->
      <iframe
        v-if="authScreenUrl"
        class="acc-auth-screen"
        :src="authScreenUrl"
        :title="t('page.accounts.authScreenTitle')"
        referrerpolicy="no-referrer"
        allow="clipboard-read; clipboard-write"
      />
      <p class="acc-hint">
        {{ t('page.accounts.authStatus', { state: authStateText }) }}<template v-if="authView.message">
          · {{ authView.message }}</template>
      </p>
      <!-- 二维码：图还没生成好时先占位。留白会让用户以为卡死，而拿一个
           404 的地址去顶 <img> 是一条裂图 —— 两种都不能出现。 -->
      <img
        v-if="authView.qrImage"
        class="acc-auth-qr"
        :src="qrSrc"
        :alt="t('page.accounts.authQr')"
        width="200"
        height="200"
        @error="onQrError"
      />
      <div v-else-if="showQrPlaceholder" class="acc-auth-qr acc-auth-qr--pending">
        <span>{{ t('page.accounts.authQrGenerating') }}</span>
      </div>
      <p v-if="authView.userCode" class="acc-hint">{{ t('page.accounts.authUserCode') }} <code class="mono">{{ authView.userCode }}</code></p>
      <!-- screen 档的 url 就是上面那个 iframe 的地址，再给一个「打开授权页」
           只会把用户引到同一页的新标签（而且那边没有会话，打开就是 410） -->
      <div v-if="authView.url && !authScreenUrl" class="acc-auth-url">
        <!-- 动作在地址上面：手机上一整条 QQ 授权地址有 5～6 行，
             把按钮放在它后面会被顶到屏幕外，用户只看到一串链接。 -->
        <div class="acc-auth-actions">
          <a
            class="acc-auth-open"
            :href="authView.url"
            :target="authOpenTarget"
            rel="noopener noreferrer"
          >
            {{ t('page.accounts.authOpen') }}
          </a>
          <Btn variant="quiet" size="sm" @click="copyAuthUrl()">{{ t('page.accounts.authCopy') }}</Btn>
          <Btn variant="quiet" size="sm" @click="pollAuthOnce()">{{ t('page.accounts.authCheckNow') }}</Btn>
        </div>
        <code class="mono acc-auth-link">{{ authView.url }}</code>
      </div>
      <p v-if="canSwitchManual" class="acc-hint">
        <Btn variant="quiet" size="sm" :loading="authBusy" @click="onBeginManual()">
          {{ t('page.accounts.authManualSwitch') }}
        </Btn>
      </p>
      <p class="acc-hint">{{ t('page.accounts.authNotice') }}</p>
      <section v-if="authFallbackVisible" class="acc-auth-fallback">
        <p class="acc-hint">{{ t(authFallbackHint) }}</p>
        <template v-if="authFallbackKind === 'sms'">
          <FormField :label="t('page.accounts.authSmsPhone')" required>
            <n-input v-model:value="fallbackUsername" inputmode="numeric"
                     :maxlength="11" autocomplete="tel-national" />
          </FormField>
          <FormField :label="t('page.accounts.authSmsCode')" required>
            <n-input v-model:value="fallbackPassword" inputmode="numeric"
                     :maxlength="8" autocomplete="one-time-code" />
          </FormField>
          <!-- 极验滑块就嵌在这里：点一下由服务端领挑战、浏览器里拖完、服务端发码。
               整条链不需要任何本机浏览器窗口。 -->
          <SmsCaptchaButton :mobile="fallbackUsername" @sent="onSmsSent" @error="onSmsError" />
        </template>
        <template v-else-if="authFallbackKind === 'password'">
          <FormField :label="t('page.accounts.authUsername')" required><n-input v-model:value="fallbackUsername" autocomplete="username" /></FormField>
          <FormField :label="t('page.accounts.authPassword')" required><n-input v-model:value="fallbackPassword" type="password" show-password-on="click" autocomplete="current-password" /></FormField>
        </template>
        <FormField v-else :label="t(`page.accounts.authFallbackLabel.${authFallbackKind}`)" required>
          <n-input v-model:value="fallbackValue" :type="authFallbackKind === 'cookie' ? 'password' : 'textarea'" show-password-on="click" autocomplete="off" />
        </FormField>
        <Btn :loading="authBusy" :disabled="!fallbackReady" @click="onSubmitAuthFallback">{{ t('page.accounts.authFallbackSubmit') }}</Btn>
      </section>
    </template>
  </FormDrawer>
</template>

<style scoped>
.acc-auth-fallback {
  display: grid;
  gap: var(--sp-3);
  margin-top: var(--sp-4);
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-soft);
}
.acc-auth-qr {
  display: block;
  width: 200px;
  height: 200px;
  max-width: 100%;
  object-fit: contain;
  margin: var(--sp-3) auto;
}

/* 二维码还没生成出来时的占位：和二维码同尺寸，避免布局跳一下 */
.acc-auth-qr--pending {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--sp-3);
  border: 1px dashed var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface-2);
  color: var(--fg-muted);
  font-size: var(--fs-small);
  text-align: center;
}

/* 登录方式（QQ / 微信）：两个等宽小按钮，选中态用品牌色描边 */
.acc-login-type {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin-bottom: var(--sp-3);
  font-size: var(--fs-small);
}

.acc-login-type__label {
  color: var(--fg-muted);
  flex: none;
}

.acc-login-type__options {
  display: flex;
  gap: var(--sp-2);
}

.acc-login-type__item {
  min-height: 28px;
  padding: 0 var(--sp-3);
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--bg-raised);
  color: var(--fg);
  font-size: var(--fs-small);
  cursor: pointer;
  transition: border-color 120ms ease, color 120ms ease;
}

.acc-login-type__item:hover:not(:disabled) {
  border-color: var(--accent);
}

.acc-login-type__item.is-active {
  border-color: var(--brand);
  color: var(--brand);
  font-weight: 600;
}

.acc-login-type__item:disabled {
  cursor: progress;
  opacity: 0.6;
}
.acc-hint {
  margin: var(--sp-2) 0 0;
  font-size: var(--fs-small);
  line-height: var(--lh-small);
  color: var(--fg-muted);
}

.acc-hint--flat {
  margin: 0;
}

.acc-muted {
  color: var(--fg-muted);
  font-size: var(--fs-small);
}

.acc-json :deep(textarea) {
  font-family: var(--font-mono);
  font-size: var(--fs-small);
}

/* 「选 .info 文件」入口：导入的主路径，放在预览列表上方。 */
.acc-filebar {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  padding: var(--sp-2);
  border: 1px dashed var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface-2);
}

.acc-files {
  list-style: none;
  margin: var(--sp-2) 0 0;
  padding: 0;
  display: grid;
  gap: 2px;
}

.acc-files__row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: 4px 6px;
  border-radius: 6px;
  background: var(--surface-2);
  font-size: var(--fs-small);
}

.acc-files__name {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono);
}

.acc-paste-toggle {
  margin-top: var(--sp-2);
  padding: 0;
  border: 0;
  background: none;
  color: var(--brand);
  font-size: var(--fs-small);
  cursor: pointer;
}

.hidden-input {
  display: none;
}

.acc-verify {
  margin-top: var(--sp-3);
}

.acc-scan__bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  margin-bottom: var(--sp-2);
}

.acc-scan {
  list-style: none;
  margin: var(--sp-2) 0 0;
  padding: 0;
  display: grid;
  max-height: 300px;
  overflow: auto;
  border: 1px solid var(--border-soft);
  border-radius: var(--r-ctl);
}

.acc-scan__row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-height: var(--row-h-compact, 36px);
  padding: 0 var(--sp-3);
  font-size: var(--fs-small);
  border-bottom: 1px solid var(--border-soft);
}

.acc-scan__row:last-child {
  border-bottom: 0;
}

.acc-scan__row.is-invalid .acc-muted {
  color: var(--danger);
}

.acc-scan__name {
  color: var(--fg);
  min-width: 120px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.acc-import-source {
  display: block;
  font-size: var(--fs-tiny);
  white-space: normal;
  overflow-wrap: anywhere;
}

.acc-phone {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  width: 100%;
}

.acc-phone__country {
  width: 168px;
  flex: none;
}

/* 多账号选择弹框：一行一个账号，名字为主、身份来源为副。 */
.acc-account-choice {
  max-width: 460px;
}

.acc-account-choice__list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  margin-top: var(--sp-3);
}

.acc-account-choice__item {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--r-md, 8px);
  background: var(--surface-2, transparent);
  cursor: pointer;
  text-align: left;
  transition: border-color 120ms ease, background 120ms ease;
}

.acc-account-choice__item:hover:not(:disabled),
.acc-account-choice__item:focus-visible {
  border-color: var(--accent);
}

.acc-account-choice__item:disabled {
  cursor: progress;
  opacity: 0.6;
}

.acc-account-choice__item strong {
  font-weight: 600;
}

.acc-account-choice__item span {
  color: var(--text-3);
  font-size: 12px;
}

.acc-steps {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: var(--sp-2);
}

.acc-steps li {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: var(--fs-small);
  color: var(--fg-muted);
}

.acc-steps__index {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  border: 1px solid var(--border-strong);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: var(--fs-tiny);
  color: var(--fg-muted);
  flex: none;
}

.acc-steps li.is-active {
  color: var(--fg);
}

.acc-steps li.is-active .acc-steps__index {
  border-color: var(--brand);
  color: var(--brand);
}

.acc-steps li.is-done {
  color: var(--ok);
}

.acc-steps li.is-done .acc-steps__index {
  border-color: var(--ok);
  color: var(--ok);
}

.acc-auth-url {
  display: grid;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
  font-size: var(--fs-small);
}

/* 服务端浏览器的画面帧：固定高度，让抽屉里的步骤条和提示都还看得见。
   宽高比由画面页自己按 1100×760 居中（object-fit: contain）。 */
.acc-auth-screen {
  display: block;
  width: 100%;
  height: 520px;
  margin-top: var(--sp-2);
  border: 1px solid var(--line, #2a2f3a);
  border-radius: var(--r-2, 8px);
  background: #0f1115;
}

.acc-auth-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}

/* 地址本身只留 3 行：完整地址在「复制」里，不靠肉眼读。 */
.acc-auth-link {
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
  word-break: break-all;
  color: var(--fg-muted);
}

/* 「打开授权页」：手机端这一条是同窗口跳转，交给安卓壳
   `shouldOverrideUrlLoading → external()` 唤起系统浏览器。
   做成按钮样式而不是纯链接 —— 它是这条流程里唯一必须点的东西。 */
.acc-auth-open {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 32px;
  padding: 0 var(--sp-3);
  border-radius: var(--r-ctl);
  border: 1px solid var(--border-soft);
  background: var(--bg-raised);
  color: var(--fg);
  font-size: var(--fs-small);
  font-weight: 600;
  text-decoration: none;
  white-space: nowrap;
}

.acc-auth-open:hover,
.acc-auth-open:focus-visible {
  border-color: var(--accent);
  color: var(--accent);
}

.acc-auth-open:active {
  transform: translateY(1px);
}
</style>
