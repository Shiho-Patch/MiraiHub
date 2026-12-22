import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'
import DynamicIsland from '@/components/feedback/DynamicIsland.vue'
import { createIslandQueue } from '@/components/feedback/islandQueue'
import { copyText } from '@/platform/clipboard'

vi.mock('@/platform/clipboard', () => ({ copyText: vi.fn() }))

const ERROR_TEXT = '上游 429 code=6004：daily token quota reached；detail={"request_id":"req-7f3a"}'

let wrapper: VueWrapper | undefined
let queue: ReturnType<typeof createIslandQueue>

beforeEach(() => {
  vi.useFakeTimers()
  vi.mocked(copyText).mockReset().mockResolvedValue(true)
  queue = createIslandQueue()
  wrapper = mount(DynamicIsland, { props: { queue }, attachTo: document.body })
})
afterEach(() => {
  wrapper?.unmount()
  queue?.dispose()
  wrapper = undefined
  vi.useRealTimers()
  document.body.innerHTML = ''
})

describe('Dynamic Island error copy', () => {
  it('copies the full error text from the compact error notice', async () => {
    queue.api.error(ERROR_TEXT)
    await nextTick()
    const quick = document.querySelector<HTMLButtonElement>('.island-copy-quick')
    expect(quick).toBeTruthy()
    expect(quick?.getAttribute('aria-label')).toBe('复制错误提示')
    quick!.click()
    await flushPromises()
    expect(copyText).toHaveBeenCalledWith(ERROR_TEXT)
  })

  it('shows a labelled copy button in the expanded notice and confirms send-to-admin feedback', async () => {
    queue.api.error(ERROR_TEXT)
    await nextTick()
    document.querySelector<HTMLButtonElement>('.island-expand')!
      .dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 1 }))
    await nextTick()
    const detail = document.querySelector<HTMLButtonElement>('.island-copy-detail')
    expect(detail).toBeTruthy()
    expect(detail?.textContent).toContain('复制错误提示')
    detail!.click()
    await flushPromises()
    expect(copyText).toHaveBeenCalledWith(ERROR_TEXT)
    expect(detail?.textContent).toContain('已复制，请发送给管理员排查')
  })

  it('keeps the error inspectable when clipboard access is denied', async () => {
    vi.mocked(copyText).mockResolvedValue(false)
    queue.api.error(ERROR_TEXT)
    await nextTick()
    const quick = document.querySelector<HTMLButtonElement>('.island-copy-quick')!
    quick.click()
    await flushPromises()
    const detail = document.querySelector<HTMLButtonElement>('.island-copy-detail')
    expect(detail?.textContent).toContain('复制失败')
    expect(document.querySelector('.island-notice-detail p')?.textContent).toBe(ERROR_TEXT)
    quick.click()
    await flushPromises()
    expect(copyText).toHaveBeenCalledTimes(2)
  })

  it('does not show the quick copy control for non-error notifications', async () => {
    queue.api.success('已保存')
    await nextTick()
    expect(document.querySelector('.island-copy-quick')).toBeNull()
    expect(document.querySelector('.island-copy-detail')).toBeTruthy()
  })
})
