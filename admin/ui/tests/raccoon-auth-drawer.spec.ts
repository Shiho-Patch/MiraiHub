import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import AddAccountDrawer from '@/pages/accounts/AddAccountDrawer.vue'
import { beginBrowserAuth, pollBrowserAuth } from '@/api/account-add'

vi.mock('@/api/account-add', async (original) => ({
  ...await original<typeof import('@/api/account-add')>(),
  beginBrowserAuth: vi.fn(),
  pollBrowserAuth: vi.fn(),
}))
vi.mock('@/composables', () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }))

const begin = vi.mocked(beginBrowserAuth)
const poll = vi.mocked(pollBrowserAuth)
const mounted: ReturnType<typeof mount>[] = []
function drawer(id: string) {
  const wrapper = mount(AddAccountDrawer, {
    props: { show: true, kind: 'authorize', spec: { id }, platformName: id },
    global: { stubs: {
      FormDrawer: { props: ['show'], template: '<section v-if="show"><slot/><button class="start-auth" @click="$emit(\'submit\')">Start</button></section>' },
      FormField: { template: '<div><slot/></div>' },
      Btn: { template: '<button><slot/></button>' },
      NInput: true,
    } },
  })
  mounted.push(wrapper)
  return wrapper
}
beforeEach(() => {
  vi.useFakeTimers()
  begin.mockReset()
  poll.mockReset()
  vi.spyOn(window, 'open').mockReturnValue(null)
})
afterEach(() => {
  mounted.splice(0).forEach(wrapper => wrapper.unmount())
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('raccoon authorization drawer QR rendering', () => {
  it('renders the same-origin SVG when begin only returns qr_value', async () => {
    begin.mockResolvedValue({
      auth_id: 'raccoon-auth-1',
      qr_value: 'https://xiaohuanxiong.com/login/mp?code=qr-1&appname=x&source=platform',
      expires_in: 300,
      poll_interval: 2,
      status: 'pending',
    })
    poll.mockResolvedValue({ status: 'pending', done: false })
    const wrapper = drawer('raccoon')
    await wrapper.find('.start-auth').trigger('click')
    await flushPromises()
    expect(wrapper.find('img.acc-auth-qr').attributes('src'))
      .toBe('/api/raccoon/auth/qr.svg?auth_id=raccoon-auth-1')
    expect(wrapper.find('img.acc-auth-qr').exists()).toBe(true)
    expect(window.open).not.toHaveBeenCalled()
  })

  it('prefers the qr_image returned by the server and keeps it after a poll', async () => {
    begin.mockResolvedValue({
      auth_id: 'raccoon-auth-2',
      qr_image: '/api/raccoon/auth/qr.svg?auth_id=raccoon-auth-2',
      ready: true,
      expires_in: 300,
      status: 'pending',
    })
    poll.mockResolvedValue({
      status: 'pending',
      done: false,
      qr_image: '/api/raccoon/auth/qr.svg?auth_id=raccoon-auth-2',
      ready: true,
    })
    const wrapper = drawer('raccoon')
    await wrapper.find('.start-auth').trigger('click')
    await flushPromises()
    expect(wrapper.find('img.acc-auth-qr').attributes('src'))
      .toBe('/api/raccoon/auth/qr.svg?auth_id=raccoon-auth-2')
    await vi.advanceTimersByTimeAsync(2000)
    await flushPromises()
    expect(wrapper.find('img.acc-auth-qr').attributes('src'))
      .toBe('/api/raccoon/auth/qr.svg?auth_id=raccoon-auth-2')
  })
})
