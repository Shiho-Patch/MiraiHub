import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { NCascader } from 'naive-ui'
import PlatformCascader from '@/components/PlatformCascader.vue'

describe('PlatformCascader', () => {
  it('selects a distinct platform even for identical model IDs', () => {
    const view = mount(PlatformCascader, { props: { value: 'flash', platform: 'marvis', options: [
      { label: 'Flash', value: 'flash', platform: 'alpha' },
      { label: 'Flash', value: 'flash', platform: 'marvis' },
    ] } })
    const picker = view.getComponent(NCascader)
    const groups = picker.props('options')!
    const leaf = groups[1].children![0]
    expect(picker.props('value')).toEqual(leaf.value)
    expect(picker.props('filter')!('marv fla', leaf, [groups[1], leaf])).toBe(true)
    picker.vm.$emit('update:value', groups[0].children![0].value)
    expect(view.emitted('update:value')![0]).toEqual(['flash', 'alpha'])
    view.unmount()
  })
  it('preserves numeric bindings across platforms and supports clearing', () => {
    const view = mount(PlatformCascader, { props: { multiple: true, value: [17, 3], options: [
      { label: 'A', value: 17, platform: 'a' }, { label: 'B', value: 3, platform: 'b' },
    ] } })
    const picker = view.getComponent(NCascader)
    picker.vm.$emit('update:value', picker.props('value'))
    picker.vm.$emit('update:value', null)
    expect(view.emitted('update:value')).toEqual([[[17, 3], ''], [[], '']])
    view.unmount()
  })
})
