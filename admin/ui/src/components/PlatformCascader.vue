<script setup lang="ts">
import { computed } from 'vue'
import { NCascader, type CascaderOption } from 'naive-ui'

type Id = number | string
interface Choice { label: string; value: Id; platform?: string; keywords?: string }
const props = defineProps<{
  value: Id | Id[] | null
  options: Choice[]
  platform?: string
  multiple?: boolean
  labels?: Record<string, string>
}>()
const emit = defineEmits<{
  'update:value': [value: any, platform: string]
}>()

// IDs are only unique inside a platform for models. Keep the wire value unchanged.
const tree = computed(() => {
  const roots: CascaderOption[] = []
  const groups = new Map<string, CascaderOption>()
  const leaves = new Map<string, Choice>()
  const selected = new Map<Id, string>()
  for (const item of props.options) {
    const platform = item.platform || ''
    const key = JSON.stringify([platform, item.value])
    if (leaves.has(key)) continue
    leaves.set(key, item)
    if (!selected.has(item.value) || platform === props.platform) selected.set(item.value, key)
    const leaf = { label: item.label, value: key }
    if (!platform) {
      roots.push(leaf)
      continue
    }
    let group = groups.get(platform)
    if (!group) {
      group = { label: props.labels?.[platform] || platform, value: 'group:' + platform, children: [] }
      groups.set(platform, group)
    }
    group.children!.push(leaf)
  }
  return { roots: [...roots, ...groups.values()], leaves, selected }
})
const selection = computed(() => {
  const key = (v: Id) => tree.value.selected.get(v) ?? JSON.stringify(['', v])
  const v = props.value
  return Array.isArray(v) ? v.map(key) : v == null ? null : key(v)
})
function search(pattern: string, option: CascaderOption, path: CascaderOption[]) {
  const item = tree.value.leaves.get(String(option.value))
  if (!item) return false
  const text = [...path.map(node => node.label), item.label, item.value, item.platform, item.keywords]
    .join(' ').toLowerCase()
  return pattern.toLowerCase().trim().split(/\s+/).every(term => text.includes(term))
}
function update(value: Id | Id[] | null) {
  if (Array.isArray(value)) {
    // Preserve previously bound IDs even when an account has since been removed.
    const ids = value.flatMap(key => {
      const id = tree.value.leaves.get(String(key))?.value
      if (id !== undefined) return [id]
      return Array.isArray(props.value) ? props.value.filter(v => JSON.stringify(['', v]) === key) : []
    })
    emit('update:value', ids, '')
  } else {
    const item = tree.value.leaves.get(String(value))
    emit('update:value', item?.value ?? (props.multiple ? [] : ''), item?.platform || '')
  }
}
</script>

<template>
  <NCascader
    :value="selection"
    :options="tree.roots"
    :multiple="multiple"
    :filter="search"
    filterable
    clearable
    check-strategy="child"
    :show-path="false"
    :max-tag-count="multiple ? 'responsive' : undefined"
    @update:value="update"
  />
</template>
