import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'
import { createPinia } from 'pinia'
import { RouterView, createMemoryHistory, createRouter, type Router } from 'vue-router'
import { NConfigProvider, NDialogProvider, NMessageProvider, NSelect } from 'naive-ui'
import KeysPage from '@/pages/KeysPage.vue'
import { FormDrawer } from '@/components'
import * as keysApi from '@/api/keys'
import type { ApiKeyItem, GroupOption } from '@/api/keys'

vi.mock('@/api/keys', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/keys')>()
  return {
    ...actual,
    listKeys: vi.fn(),
    listGroupOptions: vi.fn(),
    listPlatformOptions: vi.fn(),
    listAccountOptions: vi.fn(),
    getSelectionPolicy: vi.fn(),
    getNetwork: vi.fn(),
    listAggregateModels: vi.fn(),
    patchKey: vi.fn(),
  }
})

const listGroups = vi.mocked(keysApi.listGroupOptions)
const originalGroup: GroupOption = { id: 21, name: 'group-a', effective_count: 2 }
const addedGroup: GroupOption = { id: 22, name: 'group-b', effective_count: 3 }
const key: ApiKeyItem = {
  id: 31, name: 'key-a', note: '', status: 'active',
  key_prefix: null, masked: '', max_concurrent: null, rate_per_minute: null,
  credit_limit: 0, credit_used: 0, unlimited: true,
  group_id: originalGroup.id, group_name: originalGroup.name,
  account_id: null, account_ids: [], account_name: '',
  aggregate: true, platform: '', created_at: null,
  ip_summary: { days: 1, unique_ips: 0, requests: 0, active_ips: 0, active_requests: 0 },
}

const Host = defineComponent({
  components: { RouterView, NConfigProvider, NDialogProvider, NMessageProvider },
  template: `<n-config-provider><n-message-provider><n-dialog-provider>
    <router-view v-slot="{ Component }"><keep-alive><component :is="Component" /></keep-alive></router-view>
  </n-dialog-provider></n-message-provider></n-config-provider>`,
})

let wrapper: VueWrapper
let router: Router

async function settle(): Promise<void> {
  await nextTick()
  await flushPromises()
  await nextTick()
}

async function mountPage(): Promise<void> {
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/keys', component: KeysPage },
      { path: '/groups', component: { template: '<div>groups</div>' } },
    ],
  })
  await router.push('/keys')
  await router.isReady()
  wrapper = mount(Host, {
    attachTo: document.body,
    global: {
      plugins: [createPinia(), router],
      stubs: {
        KeysShareCard: true,
        KeysTable: {
          props: ['rows'],
          emits: ['action'],
          template: `<button data-test="edit" @click="$emit('action', rows[0], 'edit')">edit</button>`,
        },
        KeyRevealModal: true, KeyUsageDrawer: true, KeyIpsDrawer: true,
        KeyModelsDrawer: true, KeyGuideDrawer: true,
      },
    },
  })
  await settle()
}

async function openDrawer(mode: 'create' | 'edit'): Promise<void> {
  if (mode === 'edit') await wrapper.get('[data-test=edit]').trigger('click')
  else await wrapper.get('.ph-actions button:last-child').trigger('click')
  await settle()
}

async function closeDrawer(): Promise<void> {
  wrapper.findComponent(FormDrawer).vm.$emit('update:show', false)
  await settle()
}

function groupSelect() {
  const select = wrapper.findComponent(FormDrawer).findAllComponents(NSelect)
    .find((item) => (item.props('options') as Array<{ value: unknown }>).some((option) => option.value === 0))
  if (!select) throw new Error('group select missing')
  return select
}

function groupOption(id: number) {
  return (groupSelect().props('options') as Array<{ value: number; label: string; disabled?: boolean }>)
    .find((option) => option.value === id)
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: Error) => void
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(keysApi.listKeys).mockResolvedValue({ items: [key] })
  listGroups.mockResolvedValue({ items: [originalGroup] })
  vi.mocked(keysApi.listPlatformOptions).mockResolvedValue({ items: [] })
  vi.mocked(keysApi.listAccountOptions).mockResolvedValue({ items: [] })
  vi.mocked(keysApi.getSelectionPolicy).mockResolvedValue({ mode: '', modes: [], upstream_start_interval_ms: 0 })
  vi.mocked(keysApi.getNetwork).mockResolvedValue({ lan_ips: [], port: 0 })
  vi.mocked(keysApi.listAggregateModels).mockResolvedValue({ items: [] })
  vi.mocked(keysApi.patchKey).mockResolvedValue({ id: key.id, ok: true })
  Object.defineProperty(HTMLElement.prototype, 'scrollTo', { value: () => undefined, configurable: true })
  HTMLElement.prototype.scrollIntoView = () => undefined
})

afterEach(() => {
  wrapper?.unmount()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('KeysPage 分组候选刷新', () => {
  it.each(['create', 'edit'] as const)('再次打开 %s 抽屉时显示新增分组并可选择', async (mode) => {
    await mountPage()
    await openDrawer(mode)
    expect(groupOption(addedGroup.id)).toBeUndefined()
    await closeDrawer()
    listGroups.mockResolvedValue({ items: [originalGroup, addedGroup] })

    await openDrawer(mode)
    expect(listGroups).toHaveBeenCalledTimes(2)
    expect(groupOption(addedGroup.id)).toMatchObject({ label: 'group-b（3 个模型）', disabled: false })
    groupSelect().vm.$emit('update:value', addedGroup.id)
    await settle()
    expect(groupSelect().props('value')).toBe(addedGroup.id)
    expect(keysApi.listPlatformOptions).toHaveBeenCalledTimes(1)
    expect(keysApi.listAccountOptions).toHaveBeenCalledTimes(1)

    if (mode === 'edit') {
      wrapper.findComponent(FormDrawer).vm.$emit('submit')
      await settle()
      expect(keysApi.patchKey).toHaveBeenCalledWith(key.id, expect.objectContaining({ group_id: addedGroup.id }))
    }
  })

  it('关闭抽屉后快速切页再回来，保留页面实例并在编辑时获取新分组', async () => {
    await mountPage()
    await openDrawer('edit')
    const pageUid = wrapper.findComponent(KeysPage).vm.$.uid
    await closeDrawer()
    await router.push('/groups')
    await settle()
    listGroups.mockResolvedValue({ items: [originalGroup, addedGroup] })
    await router.push('/keys')
    await settle()
    expect(wrapper.findComponent(KeysPage).vm.$.uid).toBe(pageUid)
    await openDrawer('edit')
    expect(groupOption(addedGroup.id)?.disabled).toBe(false)
  })

  it('保活回访恢复已打开的抽屉时立即刷新，并保留当前选择', async () => {
    await mountPage()
    await openDrawer('edit')
    const now = Date.now()
    vi.spyOn(Date, 'now').mockReturnValue(now)
    await router.push('/groups')
    await settle()
    listGroups.mockResolvedValue({ items: [originalGroup, addedGroup] })
    await router.push('/keys')
    await settle()
    expect(listGroups).toHaveBeenCalledTimes(2)
    expect(groupOption(addedGroup.id)?.disabled).toBe(false)
    expect(groupSelect().props('value')).toBe(originalGroup.id)
    expect(keysApi.listKeys).toHaveBeenCalledTimes(1)
  })

  it('刷新失败保留候选与已选空分组，手动重试后更新候选', async () => {
    listGroups.mockResolvedValue({ items: [{ ...originalGroup, effective_count: 0 }] })
    await mountPage()
    await openDrawer('edit')
    expect(groupOption(originalGroup.id)?.disabled).toBe(false)
    await closeDrawer()
    listGroups.mockRejectedValueOnce(new Error('group request failed'))
    await openDrawer('edit')
    expect(groupSelect().props('value')).toBe(originalGroup.id)
    expect(groupOption(originalGroup.id)?.disabled).toBe(false)
    expect(document.body.textContent).toContain('分组 / 平台 / 账号候选加载失败')

    listGroups.mockResolvedValue({ items: [originalGroup, addedGroup] })
    const retry = Array.from(document.querySelectorAll('button'))
      .find((button) => button.textContent?.trim() === '重新加载')
    expect(retry).toBeTruthy()
    retry!.click()
    await settle()
    expect(groupOption(addedGroup.id)?.disabled).toBe(false)
    expect(document.body.textContent).not.toContain('分组 / 平台 / 账号候选加载失败')
  })

  it.each(['success', 'failure'] as const)('重开后忽略前一次迟到的 %s 响应', async (outcome) => {
    const previous = deferred<{ items: GroupOption[] }>()
    listGroups.mockReturnValueOnce(previous.promise)
    await mountPage()
    await openDrawer('edit')
    await closeDrawer()
    listGroups.mockResolvedValue({ items: [originalGroup, addedGroup] })
    await openDrawer('edit')
    expect(groupOption(addedGroup.id)?.disabled).toBe(false)
    if (outcome === 'success') previous.resolve({ items: [originalGroup] })
    else previous.reject(new Error('group request failed'))
    await settle()
    expect(groupOption(addedGroup.id)?.disabled).toBe(false)
    expect(document.body.textContent).not.toContain('分组 / 平台 / 账号候选加载失败')
  })

  it('挂起期间忽略旧请求失败，恢复后由新请求更新候选', async () => {
    const previous = deferred<{ items: GroupOption[] }>()
    listGroups.mockReturnValueOnce(previous.promise)
    await mountPage()
    await openDrawer('edit')
    await router.push('/groups')
    await settle()
    previous.reject(new Error('group request failed'))
    await settle()
    listGroups.mockResolvedValue({ items: [originalGroup, addedGroup] })
    await router.push('/keys')
    await settle()
    expect(listGroups).toHaveBeenCalledTimes(2)
    expect(groupOption(addedGroup.id)?.disabled).toBe(false)
    expect(document.body.textContent).not.toContain('分组 / 平台 / 账号候选加载失败')
  })

  /* issue #193：「模型分组」下拉只剩「不限制」，界面上没有任何出口 ——
     用户只能猜「分组要先建」。这里锁两件事：空列表要有解释 + 入口，
     有分组但全部失效时要说清原因，而不是静默给一个空下拉。 */
  it('没有任何分组时给出原因与「去分组管理」入口', async () => {
    listGroups.mockResolvedValue({ items: [] })
    await mountPage()
    await openDrawer('create')
    expect(document.body.textContent).toContain('还没有模型分组')

    const go = Array.from(document.querySelectorAll('button'))
      .find((button) => button.textContent?.trim() === '去分组管理')
    expect(go).toBeTruthy()
    go!.click()
    await settle()
    expect(router.currentRoute.value.path).toBe('/groups')
  })

  it('分组全部失效时说明原因，并允许重新加载候选', async () => {
    listGroups.mockResolvedValue({ items: [{ ...originalGroup, effective_count: 0 }] })
    await mountPage()
    await openDrawer('create')
    expect(document.body.textContent).toContain('现有分组里都没有「已启用的模型」')

    const reload = Array.from(document.querySelectorAll('button'))
      .find((button) => button.textContent?.trim() === '重新加载')
    expect(reload).toBeTruthy()
    reload!.click()
    await settle()
    expect(listGroups).toHaveBeenCalledTimes(2)
  })
})
