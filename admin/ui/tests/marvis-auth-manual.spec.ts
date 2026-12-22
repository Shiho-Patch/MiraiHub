import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import AddAccountDrawer from '@/pages/accounts/AddAccountDrawer.vue'
import { beginBrowserAuth, beginManualAuth, pollBrowserAuth } from '@/api/account-add'
import { AUTH_FIXTURES } from './fixtures/auth-flows'

/**
 * Marvis 手机端（APK）授权：服务端没有浏览器时会回落成 `mode=manual`。
 *
 * 这条用例钉的是**回落之后界面上必须真的能操作**（2026-12-01 用户反馈
 * 「唤起不了浏览器 / 授权不进来」）：
 *
 *   1. `url` 要渲染成可点的 `<a>` —— 手机会把它交给系统浏览器；
 *   2. `qr` 要当图片显示（旧的 `authStateOf` 只认 `qr_image`，Marvis 的
 *      `qr` 字段直接被丢掉，屏幕上什么都没有）；
 *   3. `need_callback` 要能把「粘贴回调地址」的输入框顶出来 —— 授权闭环的
 *      最后一步就在这个框里，它不出现整条流程就是死的；
 *   4. 安卓壳里那条 `<a>` 必须同窗口跳转（`_self`），`window.open` 在
 *      `await` 之后会被 WebView 直接拦掉。
 */
vi.mock('@/api/account-add', async (original) => ({
  ...await original<typeof import('@/api/account-add')>(),
  beginBrowserAuth: vi.fn(),
  pollBrowserAuth: vi.fn(),
  beginManualAuth: vi.fn(),
}))
vi.mock('@/composables', () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }))

const begin = vi.mocked(beginBrowserAuth)
const poll = vi.mocked(pollBrowserAuth)
const manual = vi.mocked(beginManualAuth)
const mounted: ReturnType<typeof mount>[] = []

const MANUAL_BEGIN = {
  auth_id: 'marvis-manual-1',
  login_type: 'QC',
  mode: 'manual',
  need_callback: true,
  status: 'pending',
  url: 'https://graph.qq.com/oauth2.0/authorize?which=Login&client_id=1',
  authorize_url: 'https://graph.qq.com/oauth2.0/authorize?which=Login&client_id=1',
  qr: '/api/marvis/auth/qr.svg?text=https%3A%2F%2Fgraph.qq.com',
  expires_in: 900,
  poll_interval: 3,
  reason: '本机没有 Edge/Chrome',
  hint: '在系统浏览器里打开授权页登录，把回调地址贴回来',
}

function drawer() {
  const wrapper = mount(AddAccountDrawer, {
    props: {
      show: true,
      kind: 'authorize',
      // 授权流程声明来自后端（/api/platforms 的 auth 字段），抽屉不再自带一份
      spec: { id: 'marvis', storage_platform: 'marvis', auth: AUTH_FIXTURES.marvis, auth_methods: ['authorize', 'manual', 'import'] },
      platformName: '腾讯 Marvis',
    },
    global: {
      stubs: {
        FormDrawer: {
          props: ['show'],
          template: '<section v-if="show"><slot/><button class="start-auth" @click="$emit(\'submit\')">Start</button></section>',
        },
        FormField: { template: '<div><slot/></div>' },
        Btn: { template: '<button><slot/></button>' },
      },
    },
  })
  mounted.push(wrapper)
  return wrapper
}

beforeEach(() => {
  vi.useFakeTimers()
  begin.mockReset()
  poll.mockReset()
  manual.mockReset()
  poll.mockResolvedValue({ status: 'pending' })
  vi.spyOn(window, 'open').mockReturnValue(null)
})

afterEach(() => {
  mounted.splice(0).forEach(wrapper => wrapper.unmount())
  delete (window as unknown as { WBAndroid?: unknown }).WBAndroid
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('marvis 手机端授权回落（mode=manual）', () => {
  it('渲染可点的授权链接、二维码和「粘贴回调」输入框', async () => {
    begin.mockResolvedValue(MANUAL_BEGIN)
    const wrapper = drawer()
    await wrapper.find('.start-auth').trigger('click')
    await flushPromises()

    const link = wrapper.find('a.acc-auth-open')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toBe(MANUAL_BEGIN.url)
    // 桌面/浏览器里新开标签；安卓壳单独测（见下一条）
    expect(link.attributes('target')).toBe('_blank')
    expect(link.text()).toBeTruthy()

    // `qr` 字段必须被当成图片，否则屏幕上什么都没有
    expect(wrapper.find('img.acc-auth-qr').attributes('src')).toBe(MANUAL_BEGIN.qr)

    // 有 need_callback 才显示粘贴框，授权闭环靠它收尾
    const fallback = wrapper.find('.acc-auth-fallback')
    expect(fallback.exists()).toBe(true)
    expect(fallback.find('textarea').exists()).toBe(true)

    // 状态条要有服务端给的原因（用户得知道为什么没弹浏览器）
    expect(wrapper.text()).toContain('Edge/Chrome')
  })

  it('安卓壳里用同窗口跳转（_self），并且不调用 window.open', async () => {
    ;(window as unknown as { WBAndroid?: Record<string, unknown> }).WBAndroid = {}
    begin.mockResolvedValue(MANUAL_BEGIN)
    const wrapper = drawer()
    await wrapper.find('.start-auth').trigger('click')
    await flushPromises()

    expect(wrapper.find('a.acc-auth-open').attributes('target')).toBe('_self')
    expect(window.open).not.toHaveBeenCalled()
  })

  it('浏览器链路失败时能一键切到「授权页 + 回调提交」', async () => {
    begin.mockResolvedValue({ auth_id: 'marvis-qr-1', mode: 'browser', qr: '/api/marvis/auth/qr.png?auth_id=x&v=0', poll_interval: 2 })
    manual.mockResolvedValue(MANUAL_BEGIN)
    const wrapper = drawer()
    await wrapper.find('.start-auth').trigger('click')
    await flushPromises()

    // browser 模式没有 need_callback → 不显示粘贴框，但给一个切换入口
    expect(wrapper.find('.acc-auth-fallback').exists()).toBe(false)
    const switchBtn = wrapper.findAll('button').find(node => node.text().includes('回调提交'))
    expect(switchBtn).toBeTruthy()
    await switchBtn!.trigger('click')
    await flushPromises()

    expect(manual).toHaveBeenCalled()
    expect(wrapper.find('.acc-auth-fallback').exists()).toBe(true)
    expect(wrapper.find('a.acc-auth-open').attributes('href')).toBe(MANUAL_BEGIN.url)
  })
})
