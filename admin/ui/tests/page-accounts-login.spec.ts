/** UI-M01: synthetic PR152 replies only; no browser, credentials, or upstream requests. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { RouterView, createMemoryHistory, createRouter } from 'vue-router'
import { NConfigProvider, NDialogProvider, NDropdown, NMessageProvider, NModal } from 'naive-ui'
import AccountsPage from '@/pages/AccountsPage.vue'
import RowActions from '@/components/data/RowActions.vue'
import * as httpApi from '@/api/http'
import * as accountsApi from '@/api/accounts'
import { addMethodsFor } from '@/api/account-add'
import { ACTION_LABELS, platformActionsOf } from '@/api/platforms-admin'
import { usePlatformStore } from '@/stores/platform'
import { setLocale } from '@/i18n'
import type { PlatformSpec } from '@/api/platforms'

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }))
vi.mock('@/composables', async (original) => ({ ...await original<typeof import('@/composables')>(), useToast: () => toast }))
vi.mock('@/api/http', async (original) => ({ ...await original<typeof import('@/api/http')>(), http: vi.fn(), stream: vi.fn(() => new Promise<void>(() => {})) }))
vi.mock('@/api/accounts', async (original) => ({
  ...await original<typeof import('@/api/accounts')>(), listAccounts: vi.fn(), getTodayUsage: vi.fn(),
}))

const http = vi.mocked(httpApi.http)
const listAccounts = vi.mocked(accountsApi.listAccounts)
const Host = defineComponent({
  components: { RouterView, NConfigProvider, NMessageProvider, NDialogProvider },
  template: '<n-config-provider><n-message-provider><n-dialog-provider><router-view v-slot="{ Component }"><keep-alive><component :is="Component" /></keep-alive></router-view></n-dialog-provider></n-message-provider></n-config-provider>',
})
let mounted: VueWrapper | null = null
let startReply: unknown
let siteReply: unknown
let jobReply: Record<string, unknown>
const originalMedia = window.matchMedia

function spec(overrides: Partial<PlatformSpec> = {}): PlatformSpec {
  return { id: 'xingchi', label: '星驰公益站', storage_platform: 'xingchi', enabled: true,
    auth_mode: 'import-only', supports_local_scan: false, actions: ['browser-login', 'random-register', 'import'],
    realms: [], realm: '', extra: {}, ...overrides } as PlatformSpec
}

async function settle() { await flushPromises(); await nextTick(); await new Promise((r) => setTimeout(r, 0)); await flushPromises() }
async function mountPage(options: { specs?: PlatformSpec[]; mode?: string; loaded?: boolean; platform?: string; initialPath?: string; namedRoute?: boolean } = {}) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const store = usePlatformStore()
  store.items = options.specs || [spec()]
  store.platform = options.platform ?? store.items[0]?.id ?? 'workbuddy'
  store.realm = ''
  store.loaded = options.loaded ?? true
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/accounts', name: options.namedRoute ? 'accounts' : undefined, component: AccountsPage },
    { path: '/other', component: defineComponent({ template: '<div />' }) },
  ] })
  await router.push({ path: options.initialPath || '/accounts', query: options.mode ? { mode: options.mode } : {} })
  await router.isReady()
  mounted = mount(Host, { attachTo: document.body, global: { plugins: [pinia, router] } })
  await settle()
  return { wrapper: mounted, store, router }
}
function addMenu(wrapper: VueWrapper) {
  return wrapper.findAllComponents(NDropdown).find((item) =>
    (item.props('options') as Array<{ key?: string }>).some((entry) => entry.key === 'manual'))!
}
async function add(wrapper: VueWrapper, key: string) { addMenu(wrapper).vm.$emit('select', key); await settle() }
async function rowAction(wrapper: VueWrapper, key: string) {
  wrapper.findAllComponents(RowActions)[0]!.vm.$emit('select', key)
  await settle()
}
function posted(path: string) { return http.mock.calls.filter((call) => call[0] === 'POST' && call[1] === path) }
function batchVisible() {
  return mounted?.findAllComponents(NModal).find((item) => item.props('title') === '批量注册')?.props('show') === true
}
function clickButton(text: string) {
  const button = Array.from(document.querySelectorAll('button')).find((item) => item.textContent?.trim() === text)
  expect(button).toBeDefined(); button!.click()
}

beforeEach(() => {
  vi.clearAllMocks()
  void setLocale('zh-CN')
  startReply = { ok: true, job_id: 'synthetic-login', total: 1, mode: 'login' }
  siteReply = { ok: true, private: true, prefilled: true }
  jobReply = { job_id: 'synthetic-login', title: '浏览器登录抓取（星驰）', status: 'running', total: 1, done: 0, percent: 0,
    result: { created: true, key_created: true, error: '', reward: { ok: true, queued: true } } }
  listAccounts.mockResolvedValue({ items: [{ id: 1, name: '', uid: '', platform: 'xingchi',
    domain: '', status: 'active', balance_total: 100, balance_remain: 100, model_limits: [] }] } as never)
  vi.mocked(accountsApi.getTodayUsage).mockResolvedValue({ items: [] } as never)
  http.mockImplementation((async (method: string, path: string) => {
    if (method === 'POST' && path === '/api/xingchi/login-capture') { if (startReply instanceof Error) throw startReply; return startReply }
    if (method === 'POST' && path === '/api/xingchi/open-site') { if (siteReply instanceof Error) throw siteReply; return siteReply }
    if (method === 'POST' && path === '/api/xingchi/batch-register') return { job_id: 'synthetic-batch' }
    if (path.startsWith('/api/accounts/job/')) return jobReply
    return { jobs: [] }
  }) as never)
  window.matchMedia = (query) => ({ matches: query.includes('max-width: 640px'), media: query, onchange: null,
    addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => false })
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
})
afterEach(async () => {
  mounted?.unmount(); mounted = null; document.body.innerHTML = ''; window.matchMedia = originalMedia
  vi.unstubAllGlobals(); localStorage.clear(); await setLocale('zh-CN')
})

describe('UI-M01 metadata and platform action labels', () => {
  it('keeps manual/import and the declared login actions on import-only metadata', () => {
    expect(addMethodsFor(spec()).map((item) => item.key)).toEqual(['manual', 'import', 'browser-login', 'random-register'])
    expect(addMethodsFor(spec({ actions: [] })).map((item) => item.key)).toEqual(['manual', 'import'])
  })
  it('localizes both platform card actions in Chinese and English while retaining import', async () => {
    const card = platformActionsOf(spec())
    expect(card.map((item) => item.label)).toEqual(['浏览器登录抓取', '随机注册（单号）', '导入账号'])
    await setLocale('en-US')
    expect(ACTION_LABELS['browser-login']).toBe('Browser login capture')
    expect(ACTION_LABELS['random-register']).toBe('Random sign-up (single)')
    expect(platformActionsOf(spec()).map((item) => item.name)).toContain('import')
  })
})

describe('UI-M01 login capture and PR152 safe job results', () => {
  it.each(['browser-login', 'random-register'])('starts a declared %s deep link through the same minimal contract', async (mode) => {
    await mountPage({ mode })
    expect(posted('/api/xingchi/login-capture')).toEqual([['POST', '/api/xingchi/login-capture', {
      body: mode === 'random-register' ? { mode: 'register' } : {}, timeoutMs: 30000,
    }]])
  })
  it('starts login with an empty body and hands the returned id to the existing job poller', async () => {
    const { wrapper } = await mountPage(); await add(wrapper, 'browser-login')
    expect(posted('/api/xingchi/login-capture')).toEqual([['POST', '/api/xingchi/login-capture', { body: {}, timeoutMs: 30000 }]])
    expect(http).toHaveBeenCalledWith('GET', '/api/accounts/job/synthetic-login', { signal: expect.any(AbortSignal) })
    expect(wrapper.find('.acc-jobbar').text()).toContain('浏览器登录抓取')
  })
  it('submits random registration exactly once with only register mode', async () => {
    const { wrapper } = await mountPage(); await add(wrapper, 'random-register')
    expect(posted('/api/xingchi/login-capture')).toEqual([['POST', '/api/xingchi/login-capture', { body: { mode: 'register' }, timeoutMs: 30000 }]])
    expect(posted('/api/xingchi/batch-register')).toHaveLength(0)
    expect(toast.info).toHaveBeenCalledWith(expect.stringContaining('请点注册、手动过 CF'))
  })
  it('relogin sends only account_id and keeps open-site next to relogin before delete', async () => {
    const { wrapper } = await mountPage()
    const keys = wrapper.findAllComponents(RowActions)[0]!.props('actions').map((item: { key: string }) => item.key)
    expect(keys.slice(-3)).toEqual(['relogin', 'open-site', 'delete'])
    expect(keys).toContain('checkin')
    await rowAction(wrapper, 'relogin')
    expect(posted('/api/xingchi/login-capture')[0]?.[2]).toEqual({ body: { account_id: 1 }, timeoutMs: 30000 })
  })
  it.each([{ ok: true }, { ok: false, job_id: 'must-not-poll' }])('rejects an unsuccessful/missing-id reply %j', async (reply) => {
    startReply = reply
    const { wrapper } = await mountPage(); await add(wrapper, 'browser-login')
    expect(http.mock.calls.some((call) => String(call[1]).startsWith('/api/accounts/job/'))).toBe(false)
    expect(toast.error).toHaveBeenCalled(); expect(wrapper.find('.acc-jobbar').exists()).toBe(false)
  })
  it('reports a start error without fabricating a job', async () => {
    startReply = new Error('Fixture start rejected')
    const { wrapper } = await mountPage(); await add(wrapper, 'browser-login')
    expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('Fixture start rejected'))
    expect(wrapper.find('.acc-jobbar').exists()).toBe(false)
  })
  it('consumes the public_result contract through the existing finish chain', async () => {
    jobReply = { ...jobReply, status: 'finished', done: 1, percent: 100 }
    const { wrapper } = await mountPage(); await add(wrapper, 'browser-login')
    expect(toast.success).toHaveBeenCalledWith('任务完成：1/1')
    expect(listAccounts.mock.calls.length).toBeGreaterThan(1)
    expect(wrapper.text() + document.body.textContent).not.toMatch(/password|access_token|refresh_token/)
  })
  it('reports a failed/cancelled job as failure without a completion toast', async () => {
    jobReply = { ...jobReply, status: 'failed', error: 'Task cancelled' }
    const { wrapper } = await mountPage(); await add(wrapper, 'browser-login')
    expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('Task cancelled'))
    expect(toast.success).not.toHaveBeenCalled()
  })
})

describe('UI-M01 deferred metadata deep links', () => {
  it.each(['browser-login', 'random-register'])('waits for the resolved platform before consuming %s once', async (mode) => {
    const { wrapper, store } = await mountPage({ specs: [], loaded: false, mode })
    expect(posted('/api/xingchi/login-capture')).toHaveLength(0)
    expect(toast.warning).not.toHaveBeenCalled()
    store.items = [spec({ id: 'workbuddy', storage_platform: 'workbuddy', actions: ['import'] }), spec()]
    await settle()
    expect(posted('/api/xingchi/login-capture')).toHaveLength(0)
    // Match load(): metadata arrives before loaded and the final selection are published together.
    store.loaded = true
    store.platform = 'xingchi'
    await settle()
    expect(posted('/api/xingchi/login-capture')).toEqual([['POST', '/api/xingchi/login-capture', {
      body: mode === 'random-register' ? { mode: 'register' } : {}, timeoutMs: 30000,
    }]])
    expect(toast.warning).not.toHaveBeenCalled()
    store.items = [spec()]
    await settle()
    expect(posted('/api/xingchi/login-capture')).toHaveLength(1)
    await add(wrapper, mode)
    expect(posted('/api/xingchi/login-capture')).toHaveLength(2)
  })
  it('replaces a pending mode with the latest query before metadata is ready', async () => {
    const { store, router } = await mountPage({ specs: [], loaded: false, mode: 'browser-login' })
    await router.push('/accounts?mode=random-register'); await settle()
    expect(posted('/api/xingchi/login-capture')).toHaveLength(0)
    store.items = [spec()]; store.loaded = true; store.platform = 'xingchi'
    await settle()
    expect(posted('/api/xingchi/login-capture')).toEqual([['POST', '/api/xingchi/login-capture', {
      body: { mode: 'register' }, timeoutMs: 30000,
    }]])
  })
  it.each(['/accounts', '/other?mode=browser-login'])('cancels the pending action after navigation to %s', async (target) => {
    const { store, router } = await mountPage({ specs: [], loaded: false, mode: 'browser-login' })
    await router.push(target); await settle()
    store.items = [spec()]; store.loaded = true; store.platform = 'xingchi'
    await settle()
    expect(posted('/api/xingchi/login-capture')).toHaveLength(0)
    expect(toast.warning).not.toHaveBeenCalled()
  })
  it('cancels an unresolved action when a resolved platform switches away and back', async () => {
    const { store } = await mountPage({ specs: [], loaded: true, platform: 'xingchi', mode: 'browser-login' })
    store.platform = 'workbuddy'; store.platform = 'xingchi'
    store.items = [spec()]
    await settle()
    expect(posted('/api/xingchi/login-capture')).toHaveLength(0)
  })
  it('consumes an unsupported final capability without replaying after a metadata refresh', async () => {
    const { store } = await mountPage({ specs: [], loaded: false, mode: 'browser-login' })
    store.items = [spec()]; await settle()
    store.items = [spec({ actions: ['import'] })]; store.loaded = true; store.platform = 'xingchi'
    await settle()
    expect(posted('/api/xingchi/login-capture')).toHaveLength(0)
    expect(toast.warning).toHaveBeenCalledTimes(1)
    store.items = [spec()]; await settle()
    expect(posted('/api/xingchi/login-capture')).toHaveLength(0)
  })
  it('waits for declared batch metadata and keeps a dismissed form closed on refresh', async () => {
    const { wrapper, store } = await mountPage({ specs: [], loaded: false, mode: 'batch-register' })
    expect(batchVisible()).toBe(false)
    const legacy = spec({ id: 'legacy-batch', storage_platform: 'legacy-batch', auth_mode: 'api-key', actions: ['batch-register', 'import'] })
    store.items = [legacy]; store.loaded = true; store.platform = legacy.id
    await settle()
    expect(batchVisible()).toBe(true)
    clickButton('取消'); await settle()
    store.items = [{ ...legacy }]; await settle()
    expect(batchVisible()).toBe(false)
    expect(posted('/api/xingchi/batch-register')).toHaveLength(0)
    await add(wrapper, 'batch-register')
    expect(batchVisible()).toBe(true)
  })
})

describe('UI-M01 stable route record deep links', () => {
  it.each([
    { initialPath: '/accounts/', target: '/accounts', namedRoute: true },
    { initialPath: '/Accounts', target: '/accounts', namedRoute: true },
    { initialPath: '/accounts', target: '/accounts/', namedRoute: true },
    { initialPath: '/accounts', target: '/Accounts', namedRoute: true },
    { initialPath: '/Accounts', target: '/accounts', namedRoute: false },
  ])('consumes the same record from $initialPath to $target with named=$namedRoute', async ({ initialPath, target, namedRoute }) => {
    const { wrapper, store, router } = await mountPage({ specs: [], loaded: false, initialPath, namedRoute })
    const page = wrapper.findComponent(AccountsPage).vm.$
    await router.push({ path: target, query: { mode: 'browser-login' } }); await settle()
    expect(router.currentRoute.value.path).toBe(target)
    expect(wrapper.findComponent(AccountsPage).vm.$.uid).toBe(page.uid)
    expect(page.isUnmounted).toBe(false)
    expect(page.isDeactivated).toBe(false)
    store.items = [spec()]; store.loaded = true; store.platform = 'xingchi'
    await settle()
    expect(posted('/api/xingchi/login-capture')).toEqual([['POST', '/api/xingchi/login-capture', { body: {}, timeoutMs: 30000 }]])
  })
  it('cancels a named record action after leaving for another route with the same mode', async () => {
    const { store, router } = await mountPage({ specs: [], loaded: false, mode: 'browser-login', namedRoute: true })
    await router.push('/other?mode=browser-login'); await settle()
    store.items = [spec()]; store.loaded = true; store.platform = 'xingchi'
    await settle()
    expect(posted('/api/xingchi/login-capture')).toHaveLength(0)
  })
})

describe('UI-M01 current metadata gates', () => {
  it('blocks undeclared batch actions and batch deep links without a modal or request', async () => {
    const { wrapper } = await mountPage({ mode: 'batch-register' }); await add(wrapper, 'batch-register')
    expect(batchVisible()).toBe(false); expect(posted('/api/xingchi/batch-register')).toHaveLength(0)
  })
  it('blocks forged login/register/relogin actions and updated deep links when undeclared', async () => {
    const { wrapper, router } = await mountPage({ specs: [spec({ actions: ['import'] })], mode: 'browser-login' })
    await add(wrapper, 'browser-login'); await add(wrapper, 'random-register'); await rowAction(wrapper, 'relogin')
    await router.push('/accounts?mode=random-register'); await settle()
    expect(posted('/api/xingchi/login-capture')).toHaveLength(0)
  })
  it('preserves the batch form, original payload and job flow for a declared batch platform', async () => {
    const { wrapper } = await mountPage({ specs: [spec({ id: 'legacy-batch', storage_platform: 'legacy-batch', auth_mode: 'api-key', actions: ['batch-register', 'import'] })], mode: 'batch-register' })
    expect(batchVisible()).toBe(true)
    for (const label of ['数量', '邮箱位数', '邮箱后缀', '密码', '建号后自动签到 + 建 key']) expect(document.body.textContent).toContain(label)
    clickButton('开始注册'); await settle()
    expect(posted('/api/xingchi/batch-register')[0]?.[2]).toEqual({ body: { count: 1, email_digits: 0, email_suffix: '', password: null, provision: true }, timeoutMs: 30000 })
    expect(http).toHaveBeenCalledWith('GET', '/api/accounts/job/synthetic-batch', { signal: expect.any(AbortSignal) })
    expect(wrapper.find('.acc-jobbar').exists()).toBe(true)
  })
  it('rechecks metadata after switching platforms and closes a now unsupported batch form', async () => {
    const legacy = spec({ id: 'legacy-batch', storage_platform: 'legacy-batch', auth_mode: 'api-key', actions: ['batch-register'] })
    const { wrapper, store, router } = await mountPage({ specs: [legacy, spec()], mode: 'batch-register' })
    expect(batchVisible()).toBe(true)
    store.platform = 'xingchi'; await settle()
    expect(batchVisible()).toBe(false)
    await add(wrapper, 'batch-register'); await router.push('/accounts?mode=manual'); await router.push('/accounts?mode=batch-register'); await settle()
    expect(batchVisible()).toBe(false); expect(posted('/api/xingchi/batch-register')).toHaveLength(0)
  })
  it('keeps batch submit closed when the same platform withdraws the capability', async () => {
    const { store } = await mountPage({ specs: [spec({ auth_mode: 'api-key', actions: ['batch-register'] })], mode: 'batch-register' })
    expect(batchVisible()).toBe(true)
    store.items = [spec({ actions: ['import'] })]
    clickButton('开始注册'); await settle()
    expect(batchVisible()).toBe(false); expect(posted('/api/xingchi/batch-register')).toHaveLength(0)
  })
})

describe('UI-M01 open-site account_id, prefilled and ok contracts', () => {
  it.each([true, false])('reports verified prefilled=%s and sends only account_id', async (prefilled) => {
    siteReply = { ok: true, private: true, prefilled }
    const { wrapper } = await mountPage(); await rowAction(wrapper, 'open-site')
    expect(posted('/api/xingchi/open-site')).toEqual([['POST', '/api/xingchi/open-site', { body: { account_id: 1 } }]])
    expect(toast.success).toHaveBeenCalledWith(prefilled ? '已用无痕窗口打开并填好账号密码，请手动登录' : '已用无痕窗口打开星驰登录页，可手动登录查看后台')
    expect(wrapper.find('.acc-jobbar').exists()).toBe(false); expect(listAccounts).toHaveBeenCalledTimes(1)
  })
  it.each([{ ok: false, error: 'Fixture private browser failed' }, new Error('Fixture open-site error')])('reports failure without success for %j', async (reply) => {
    siteReply = reply
    const { wrapper } = await mountPage(); await rowAction(wrapper, 'open-site')
    expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('Fixture'))
    expect(toast.success).not.toHaveBeenCalled()
  })
})

describe('Issue #200: login entries follow server browser capabilities', () => {
  it('disables browser-login and random-register with the server reason on a headless host', async () => {
    const { wrapper, store } = await mountPage()
    store.capabilities = {
      xingchi_login: { available: false, browser: true, desktop: false, reason: '服务器没有可见桌面，请改用导入账号' },
    }
    await settle()
    const options = addMenu(wrapper).props('options') as Array<{ key: string; disabled?: boolean }>
    expect(options.find((item) => item.key === 'browser-login')?.disabled).toBe(true)
    expect(options.find((item) => item.key === 'random-register')?.disabled).toBe(true)
    expect(options.find((item) => item.key === 'import')?.disabled).toBe(false)
    expect(options.find((item) => item.key === 'manual')?.disabled).toBe(false)
    // 行内「重新登录」同属浏览器窗口链路，不可用时不再出现。
    const keys = wrapper.findAllComponents(RowActions)[0]!.props('actions').map((item: { key: string }) => item.key)
    expect(keys).not.toContain('relogin')
    expect(keys).toContain('open-site')
    expect(wrapper.text()).toContain('服务器没有可见桌面，请改用导入账号')
    // 即使绕过下拉直接 triggers，也不会向服务端发 login-capture 请求。
    await add(wrapper, 'browser-login')
    await add(wrapper, 'random-register')
    expect(posted('/api/xingchi/login-capture')).toHaveLength(0)
    expect(toast.warning).toHaveBeenCalledWith(expect.stringContaining('没有可见桌面'))
  })

  it('keeps browser-login, random-register and relogin when the capability is available', async () => {
    const { wrapper, store } = await mountPage()
    store.capabilities = {
      xingchi_login: { available: true, browser: true, desktop: true, reason: '' },
    }
    await settle()
    const options = addMenu(wrapper).props('options') as Array<{ key: string; disabled?: boolean }>
    expect(options.find((item) => item.key === 'browser-login')?.disabled).toBe(false)
    expect(options.find((item) => item.key === 'random-register')?.disabled).toBe(false)
    const keys = wrapper.findAllComponents(RowActions)[0]!.props('actions').map((item: { key: string }) => item.key)
    expect(keys).toContain('relogin')
    expect(wrapper.find('[data-test="xingchi-login-unavailable"]').exists()).toBe(false)
  })
})
