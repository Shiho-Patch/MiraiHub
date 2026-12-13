import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { reactive } from 'vue'
import MaintenancePage from '@/pages/MaintenancePage.vue'
import * as api from '@/api/maintenance'

vi.mock('@/composables', () => ({
  useConfirm: () => vi.fn().mockResolvedValue(true),
  useToast: () => ({ success: vi.fn(), error: vi.fn() }),
  useRevisit: vi.fn(),
  useTableQuery: () => ({ state: reactive({ page: 1, pageSize: 5 }), setPage: vi.fn(), setPageSize: vi.fn() }),
}))
vi.mock('@/api/maintenance', async original => ({
  ...await original<typeof import('@/api/maintenance')>(),
  getUpdateInfo: vi.fn(), getReleasesInfo: vi.fn(), getUiUpdate: vi.fn(), uploadUiUpdate: vi.fn(), resetUiUpdate: vi.fn(),
}))

let wrapper: VueWrapper | undefined
const release = { id: 1, tag: 'v1.0.0', name: '历史版本 1.0', date: '2026-12-01', body: '## 修复内容', url: 'https://example.com/release', asset: null, checksum: null, installable: false }
function render() {
  wrapper = mount(MaintenancePage, { global: { stubs: {
    SettingsLayout: { template: '<main><slot name="actions"/><slot/></main>' },
    SettingsCard: { props: ['title'], template: '<section><h2>{{ title }}</h2><slot/></section>' },
    Btn: { props: ['loading'], template: '<button :disabled="loading"><slot/></button>' },
    Section: { template: '<div><slot/></div>' }, KV: true, DataTable: true, NInput: true, FormField: true, Segmented: true,
  } } })
  return wrapper
}
beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(api.getUpdateInfo).mockResolvedValue({ version: '1.0.0', latest: null, available: false, error: '', backup_dir: '/backups', backup_supported: true, fs_ops: false, database: 'sqlite' } as api.MaintenanceUpdatePayload)
  vi.mocked(api.getReleasesInfo).mockResolvedValue({ releases: [release], latest: null, available: false } as api.ReleasesPayload)
  vi.mocked(api.getUiUpdate).mockResolvedValue({ active: '' })
})
afterEach(() => { wrapper?.unmount() })
describe('maintenance update controls', () => {
  it('shows history even with no newer version and keeps an update action visible', async () => {
    const page = render()
    await flushPromises()
    expect(page.text()).toContain('历史版本 1.0')
    expect(page.text()).toContain('安装前端热更新')
    expect(page.find('.release-notes h2').text()).toBe('修复内容')
    await page.findAll('button').find(b => b.text() === '检查更新')!.trigger('click')
    await flushPromises()
    expect(api.getReleasesInfo).toHaveBeenLastCalledWith(true)
  })
  it('retains loaded history after a transient check error', async () => {
    const page = render()
    await flushPromises()
    vi.mocked(api.getReleasesInfo).mockRejectedValueOnce(new Error('offline'))
    await page.findAll('button').find(b => b.text() === '检查更新')!.trigger('click')
    await flushPromises()
    expect(page.text()).toContain('历史版本 1.0')
    expect(page.text()).toContain('offline')
  })
  it('activates without replacing the mounted page, and offers rollback', async () => {
    const page = render()
    await flushPromises()
    vi.mocked(api.uploadUiUpdate).mockResolvedValueOnce({ ok: true, active: 'bundle' })
    const input = page.find<HTMLInputElement>('input[accept=".zip"]')
    const file = new File(['bundle'], 'ui.zip')
    Object.defineProperty(input.element, 'files', { value: [file] })
    const root = page.element
    await input.trigger('change')
    await flushPromises()
    expect(api.uploadUiUpdate).toHaveBeenCalledWith(file)
    expect(page.element).toBe(root)
    expect(page.text()).toContain('恢复内置界面')
    expect(page.text()).toContain('热更新已生效')
    vi.mocked(api.resetUiUpdate).mockResolvedValueOnce({ ok: true, active: '' })
    await page.findAll('button').find(b => b.text() === '恢复内置界面')!.trigger('click')
    await flushPromises()
    expect(api.resetUiUpdate).toHaveBeenCalledOnce()
  })
})
