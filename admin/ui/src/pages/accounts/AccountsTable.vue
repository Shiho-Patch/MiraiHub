<script setup lang="ts">
import TitleTip from '@/components/base/TitleTip.vue'
import AccountInflightBadge from './AccountInflightBadge.vue'

/**
 * 账号池 · 表格（AccountsPage 拆分，10-visual-refresh §1.5 / §5）。
 *
 * 只负责「怎么画」：列定义、单元格、批量条、空状态；数据、筛选、排序状态都由页面传进来，
 * 行操作 / 批量操作以事件抛回页面处理（页面统一做确认、请求、刷新）。
 *
 * 视觉要点（第 1 轮审查 P1-5 / P1-2）：
 *   · 账号列 ≥ 280px，主行是名称（500 字重），副行 12px：**只有 UID 用等宽**，域名用 sans 灰字，
 *     不再把「令牌 N 天」塞进副行（有令牌的平台单独一列），保证一行不折三行；
 *   · 状态列「圆点 + 文字」，已禁用是灰色，冷却 / 熔断是琥珀，可用是绿；
 *   · 余额 Meter 只有余额紧张（<20% / <5%）才着色，其余中性灰。
 */
import { computed, h, ref, type VNodeChild } from 'vue'
import {
  Btn,
  DataTable,
  Empty,
  Meter,
  RowActions,
  StatusDot,
  type RowAction,
  type SorterPayload,
  type TableColumn,
  type TableRow,
} from '@/components'
import { Inbox, Pencil, Ban, CircleCheck, Info, Trash2, Gift, Copy, Ticket, History, LogIn, ExternalLink } from 'lucide-vue-next'
import { FMT_EMPTY, beijingParts, fmtCompact, fmtCredit, fmtFullTime, fmtInt, toDate } from '@/utils/format'
import { useI18n } from '@/i18n'
import type { AccountRow } from '@/api/accounts'
import { toRewardCell, type RewardCellView } from '@/api/xingchi'
import type { BulkAction } from './types'

const props = withDefaults(
  defineProps<{
    rows: AccountRow[]
    total: number
    page: number
    pageSize: number
    loading?: boolean
    /** 第 5 轮：二次进入的静默刷新（DataTable `refreshing`：保留旧数据，只在工具栏转小圈）。 */
    refreshing?: boolean
    /** useTableQuery 的排序状态：id / name / credits / last_used。 */
    sortBy: string
    sortOrder: 'asc' | 'desc' | ''
    /** 任一账号 token_supported 时追加「令牌」列。 */
    showToken?: boolean
    browserLoginAllowed?: boolean
    showReward?: boolean
    rewardCells?: Map<number, RewardCellView>
    hasFilters?: boolean
    bulkBusy?: boolean
  }>(),
  { loading: false, refreshing: false, showToken: false, showReward: false, hasFilters: false, bulkBusy: false },
)

const emit = defineEmits<{
  (event: 'update:page', page: number): void
  (event: 'update:pageSize', size: number): void
  (event: 'sorter', sorter: SorterPayload | null): void
  (event: 'action', row: AccountRow, key: string): void
  (event: 'bulk', action: BulkAction, ids: number[]): void
  (event: 'exportSelected', ids: number[]): void
  (event: 'resetFilters'): void
  (event: 'add'): void
  (event: 'reload'): void
}>()

const { t } = useI18n()

/* ------------------------------ 排序 ------------------------------ */

const SORT_STATE_KEY: Record<string, string> = {
  name: 'name',
  balance: 'credits',
  lastUsed: 'last_used',
}

function sortOrderOf(stateKey: string): 'ascend' | 'descend' | false {
  if (props.sortBy !== stateKey) return false
  if (props.sortOrder === 'asc') return 'ascend'
  if (props.sortOrder === 'desc') return 'descend'
  return false
}

/* ------------------------------ 单元格 ------------------------------ */

function renderAccount(row: TableRow): VNodeChild {
  const item = row as AccountRow
  const sub: VNodeChild[] = []
  sub.push(h(TitleTip, { content: String((item.uid || '') ?? '') }, { default: () => h('span', { class: 'acc-cell__uid mono' }, item.uidMasked || FMT_EMPTY) }))
  if (item.domain) {
    sub.push(h('span', { class: 'acc-cell__sep', 'aria-hidden': 'true' }, '·'))
    sub.push(h(TitleTip, { content: String((item.domain) ?? '') }, { default: () => h('span', { class: 'acc-cell__domain' }, item.domain) }))
  }
  // 注册时间：批量屯号时最要紧的就是「哪一批是几点建的」。
  // 单独成列（`renderCreatedAt`），**不要**塞进副行 —— 副行已经有 UID + 域名，
  // 再加一段会被省略号吃掉，实测用户根本看不到。
  const main: VNodeChild[] = [
    // 名称可点：打开详情抽屉（契约「点击行进入详情」；只做名称可点，避免误触勾选框与行操作）
    h(TitleTip, { content: String((item.name) ?? '') }, { default: () => h(
      'button',
      {
        type: 'button',
        class: 'acc-cell__name',
        onClick: () => emit('action', item, 'detail'),
      },
      item.name,
    ) }),
  ]
  if (item.platform === 'xingchi') {
    main.push(h(AccountInflightBadge, {
      accountId: item.id, inflight: item.inflight, inflightLimit: item.inflightLimit,
    }))
  }
  // 标签（企业版 / 个人版…）：与名称同处主行，chip 用中性色 —— 标签是分类信息，
  // 不是状态，不该抢状态列的语义色。
  for (const tag of item.tags || []) {
    main.push(h('span', { class: 'acc-cell__tag', title: tag }, tag))
  }
  // 已禁用：名称与副行整体降为 muted 灰（10-visual-refresh §5 账号表）
  return h('div', { class: ['acc-cell', item.statusKey === 'disabled' ? 'is-disabled' : ''] }, [
    h('div', { class: 'acc-cell__main' }, main),
    h('span', { class: 'acc-cell__sub' }, sub),
  ])
}

function renderStatus(row: TableRow): VNodeChild {
  const item = row as AccountRow
  return h(TitleTip, { content: String((item.statusTitle) ?? '') }, { default: () => h('span', { class: 'acc-status' }, [
    h(StatusDot, { tone: item.statusTone, label: item.statusLabel }),
  ]) })
}

function renderBalance(row: TableRow): VNodeChild {
  const item = row as AccountRow
  // 百分比额度（FreeCode）：直接显示 3 位小数，别 fmtInt 成整数 —— 0.056% 的
  // 用量fmt 完恒等于 100%，用户会以为没扣额度。
  const isPercent = item.quotaPercent !== null
  const text = [
    h('span', { class: item.statusKey === 'disabled' ? 'acc-muted-num' : 'acc-strong' },
      isPercent ? item.quotaPercent!.toFixed(3) + '%' : fmtInt(item.balanceRemain)),
  ]
  // 总量不可信（上游只给当前余额）时**不画分母**：显示成「1,988 / 1,988」会让人
  // 以为一点没消耗，实际是分母根本不存在。同理不画进度条（恒满没有信息量）。
  if (!isPercent && item.balanceTotalKnown) {
    text.push(h('span', { class: 'acc-balance__total' }, ' / ' + fmtInt(item.balanceTotal)))
  }
  return h(TitleTip, { content: String((item.balanceTitle) ?? '') }, { default: () => h('div', { class: 'acc-balance' }, [
    h('span', { class: 'acc-balance__text tnum' }, text),
    item.balanceTotalKnown
      ? h(Meter, {
          value: item.balancePct,
          tone: item.balanceTone,
          height: 4,
          ariaLabel: t('page.accounts.balanceAria', { name: item.name }),
        })
      : null,
  ]) })
}

/** 设备号列：等宽、可复制、超长省略（MAC 只有 17 字符，不会真的省）。 */
function renderDevice(row: TableRow): VNodeChild {
  const item = row as AccountRow
  // 每请求现签：请求根本不用台账里那枚，所以别拿旧串冒充当前状态。
  // 有登记值的，tooltip 里带出来「登记的是哪枚」，列表只显示模式。
  if (item.deviceSource === 'per_request' || item.deviceSource === 'per_request_assigned') {
    const assigned = item.deviceSource === 'per_request_assigned' ? item.deviceId : ''
    return h(
      TitleTip,
      { content: assigned ? t('page.accounts.devicePerRequestTip', { device: assigned }) : t('page.accounts.devicePerRequest') },
      { default: () => h('span', { class: 'acc-faint' }, t('page.accounts.devicePerRequest')) },
    )
  }
  if (!item.deviceId) return h('span', { class: 'acc-faint' }, FMT_EMPTY)
  return h(
    TitleTip,
    { content: item.deviceSource ? item.deviceId + ' · ' + item.deviceSource : item.deviceId },
    { default: () => h('span', { class: 'mono' }, item.deviceId) },
  )
}

function renderToday(row: TableRow): VNodeChild {
  const item = row as AccountRow
  const zero = item.todayCredits <= 0 && item.todayRequests <= 0
  if (zero) return h('span', { class: 'acc-faint tnum' }, FMT_EMPTY)
  // credits 为 0 但有 token：这是「按 token 计量、不计积分」的平台
  // （Marvis 的 credit_multiplier = -1.0）。显示 0 等于告诉用户「没用过」，
  // 而实际日志里一堆请求 —— 改成显示真实 token 量。
  if (item.todayCredits <= 0 && item.todayTokens > 0) {
    return h(
      TitleTip,
      { content: String(t('page.accounts.todayTokensTitle', {
        tokens: fmtInt(item.todayTokens), count: fmtInt(item.todayRequests),
      }) ?? '') },
      { default: () => h('span', { class: 'tnum' }, fmtCompact(item.todayTokens) + ' tok') },
    )
  }
  return h(TitleTip, { content: String((t('page.accounts.todayTitle', { count: fmtInt(item.todayRequests) })) ?? '') }, { default: () => h(
    'span',
    { class: 'tnum' },
    fmtCredit(item.todayCredits),
  ) })
}

function renderReward(row: TableRow): VNodeChild {
  const item = row as AccountRow
  if (item.platform !== 'xingchi') return h('span', { class: 'acc-faint' }, FMT_EMPTY)
  const cell = props.rewardCells?.get(item.id) ?? toRewardCell(null, t)
  return h('div', { class: 'acc-reward', title: cell.title }, [
    h('div', { class: 'acc-reward__chips' }, [
      h('span', { class: 'acc-reward__chip is-' + cell.state }, cell.checkinText),
      h('span', { class: 'acc-reward__chip acc-reward__chip--plain' }, cell.ticketsText),
      h('span', { class: 'acc-reward__chip acc-reward__chip--plain' }, cell.boxesText),
      ...(cell.stale ? [h('span', { class: 'acc-reward__chip is-stale' }, t('page.accounts.rewardStale'))] : []),
    ]),
    h('button', { type: 'button', class: 'acc-reward__log', onClick: () => emit('action', item, 'reward-log') }, t('page.accounts.rewardLogOpen')),
  ])
}

function renderExpire(row: TableRow): VNodeChild {
  const item = row as AccountRow
  if (!item.expireAt) return h('span', { class: 'acc-faint' }, FMT_EMPTY)
  return h(TitleTip, { content: String((fmtFullTime(item.expireAt)) ?? '') }, { default: () => h(
    'span',
    { class: 'acc-expire is-' + item.expireTone },
    item.expireText,
  ) })
}

function renderLastUsed(row: TableRow): VNodeChild {
  const item = row as AccountRow
  if (!item.raw.last_used_at) return h('span', { class: 'acc-faint' }, FMT_EMPTY)
  return h(TitleTip, { content: String((fmtFullTime(item.raw.last_used_at)) ?? '') }, { default: () => h('span', { class: 'acc-muted' }, item.lastUsedText) })
}

/** 注册时间：批量屯号最要紧的就是「哪一批是几点建的」。
 *
 * 库里存的是 **UTC**（`datetime.utcnow()`，标准做法），`created_at` 序列化出来
 * 不带时区后缀，直接 `slice` 出来就是个 UTC 时间 —— 东八区会整体差 8 小时
 * （实测显示 02:11，实际 10:11）。所以必须走 `toDate`（无时区按 UTC 解析）
 * 再用 `beijingParts` 折成 UTC+8，跟浏览器所在时区无关。
 */
function renderCreatedAt(row: TableRow): VNodeChild {
  const item = row as AccountRow
  const date = toDate(item.raw.created_at)
  if (!date) return h('span', { class: 'acc-faint' }, FMT_EMPTY)
  const p = beijingParts(date)
  const two = (n: number): string => String(n).padStart(2, '0')
  const short = `${two(p.mo)}-${two(p.d)} ${two(p.h)}:${two(p.mi)}`
  const full = `${p.y}-${two(p.mo)}-${two(p.d)} ${two(p.h)}:${two(p.mi)}:${two(p.s)}`
  return h(TitleTip, { content: `${full}（UTC+8）` }, {
    default: () => h('span', { class: 'acc-muted tnum' }, short),
  })
}

function renderNote(row: TableRow): VNodeChild {
  const item = row as AccountRow
  if (!item.boundKeyName) return h('span', { class: 'acc-faint' }, FMT_EMPTY)
  return h(TitleTip, { content: String((item.note) ?? '') }, { default: () => h('span', { class: 'acc-note' }, item.boundKeyName) })
}

function renderToken(row: TableRow): VNodeChild {
  const item = row as AccountRow
  if (!item.raw.token_supported) return h('span', { class: 'acc-faint' }, FMT_EMPTY)
  const expired = item.raw.token_state === 'expired' || item.raw.renewal_state === 'expired'
  const expiring = item.raw.token_state === 'expiring' || item.raw.renewal_state === 'expiring'
  const days = item.raw.token_days_left
  const text =
    days === null || days === undefined
      ? item.raw.token_state || t('page.accounts.tokenUnknown')
      : t('page.accounts.tokenDays', { days })
  const title = t('page.accounts.tokenTitle', {
    text,
    renewal:
      item.raw.renewal_days_left === null || item.raw.renewal_days_left === undefined
        ? t('page.accounts.tokenUnknown')
        : t('page.accounts.tokenDays', { days: item.raw.renewal_days_left }),
  })
  return h(
    'span',
    { class: expired ? 'acc-expire is-danger' : expiring ? 'acc-expire is-warn' : 'acc-muted', title },
    text,
  )
}

function actionList(item: AccountRow): RowAction[] {
  const actions: RowAction[] = [
    { key: 'refresh', label: t('page.accounts.actRefresh') },
    { key: 'check', label: t('page.accounts.actCheck') },
    { key: 'edit', icon: Pencil, label: t('page.accounts.actEdit') },
    {
      key: item.status === 'active' ? 'disable' : 'enable',
      icon: item.status === 'active' ? Ban : CircleCheck,
      label: item.status === 'active' ? t('page.accounts.actDisable') : t('page.accounts.actEnable'),
    },
    { key: 'detail', icon: Info, label: t('page.accounts.actDetail') },
  ]
  if (item.features.checkin) actions.push({ key: 'checkin', icon: Gift, label: t('page.accounts.actCheckin') })
  if (item.platform === 'xingchi') {
    // 注册密码：批量建的号密码是随机生成的，站方要求重登 / 改密时只能靠它。
    // 放进行操作里，不用进详情抽屉也能复制。
    if (item.raw.password) actions.push({ key: 'copy-password', icon: Copy, label: t('page.accounts.actCopyPassword') })
    actions.push({ key: 'redeem', icon: Ticket, label: t('page.accounts.actRedeem') })
    actions.push({ key: 'reward-log', icon: History, label: t('page.accounts.actRewardLog') })
    if (props.browserLoginAllowed) actions.push({ key: 'relogin', icon: LogIn, label: t('page.accounts.actRelogin') })
    actions.push({ key: 'open-site', icon: ExternalLink, label: t('page.accounts.actOpenSite') })
  }
  actions.push({ key: 'delete', icon: Trash2, label: t('common.delete'), danger: true })
  return actions
}

function renderInvite(row: TableRow): VNodeChild {
  const item = row as AccountRow
  if (!item.inviteCode && !item.inviteUrl) return FMT_EMPTY
  // 只展示码（链接进 title 提示），不放复制按钮：这一列要的是「一眼看到」，
  // 复制动作在平台设置弹窗里做。
  return h(
    TitleTip,
    { content: item.inviteUrl || item.inviteCode },
    { default: () => h('span', { class: 'mono' }, item.inviteCode || item.inviteUrl) },
  )
}
function renderActions(row: TableRow): VNodeChild {
  const item = row as AccountRow
  return h(RowActions, {
    actions: actionList(item),
    max: 2,
    onSelect: (key: string) => emit('action', item, key),
  })
}

const columns = computed<TableColumn[]>(() => {
  const list: TableColumn[] = [
    {
      key: 'name',
      title: t('page.accounts.colAccount'),
      mobile: 'title',
      minWidth: 280,
      sortable: true,
      sortOrder: sortOrderOf(SORT_STATE_KEY.name),
      hideable: false,
      render: renderAccount,
    },
    {
      key: 'status',
      title: t('page.accounts.colStatus'),
      mobile: 'subtitle',
      width: 104,
      render: renderStatus,
    },
    {
      key: 'balance',
      title: t('page.accounts.colBalance'),
      mobile: 'meta',
      width: 180,
      sortable: true,
      sortOrder: sortOrderOf(SORT_STATE_KEY.balance),
      render: renderBalance,
    },
    {
      key: 'today',
      title: t('page.accounts.colToday'),
      mobile: 'meta',
      width: 104,
      numeric: true,
      render: renderToday,
    },
    {
      key: 'expire',
      title: t('page.accounts.colExpire'),
      mobile: 'meta',
      width: 128,
      render: renderExpire,
    },
  ]
  if (props.rows.some((row) => row.inviteCode || row.inviteUrl)) {
    list.push({
      key: 'invite',
      title: t('page.accounts.colInvite'),
      mobile: 'meta',
      width: 168,
      render: renderInvite,
    })
  }
  if (props.showReward) {
    list.push({ key: 'reward', title: t('page.accounts.colReward'), mobile: 'meta', width: 260, render: renderReward })
  }
  if (props.showToken) {
    list.push({
      key: 'token',
      title: t('page.accounts.colToken'),
      mobile: 'meta',
      width: 96,
      render: renderToken,
    })
  }
  // 设备号：wps-lingxi（MAC 台账）、marvis / workbuddy（qimei36）都有。
  // 一号一台、绑死不换，出问题才自动换 —— 这里显示的就是「它现在顶的那台」。
  // 其余按账号鉴权的平台没有设备概念，整屏都没有时会自动隐藏这一列。
  if (props.rows?.some((row) => Boolean(row.deviceId))) {
    list.push({
      key: 'device',
      title: t('page.accounts.colDevice'),
      mobile: 'meta',
      width: 150,
      render: renderDevice,
    })
  }
  list.push(
    {
      key: 'createdAt',
      title: t('page.accounts.colCreatedAt'),
      mobile: 'meta',
      width: 116,
      render: renderCreatedAt,
    },
    {
      key: 'lastUsed',
      title: t('page.accounts.colLastUsed'),
      mobile: 'meta',
      width: 112,
      sortable: true,
      sortOrder: sortOrderOf(SORT_STATE_KEY.lastUsed),
      render: renderLastUsed,
    },
    {
      key: 'note',
      title: t('page.accounts.colNote'),
      mobile: 'hidden',
      width: 140,
      render: renderNote,
    },
    {
      key: 'actions',
      title: t('page.accounts.colActions'),
      mobile: 'actions',
      width: 180,
      align: 'left',
      hideable: false,
      fixed: 'right',
      render: renderActions,
    },
  )
  return list
})

/* ------------------------------ 选择 / 批量 ------------------------------ */

const tableRef = ref<InstanceType<typeof DataTable> | null>(null)
const checkedKeys = ref<string[]>([])

function onCheckedKeys(keys: Array<string | number>): void {
  checkedKeys.value = keys.map(String)
}

const selectedIds = computed(() => {
  const keys = new Set(checkedKeys.value)
  return props.rows.filter((row) => keys.has(row.key)).map((row) => row.id)
})

/** 选中项可能跨页：用 key 直接还原 id（key 即 String(id)）。 */
function selectedAllIds(): number[] {
  const ids = checkedKeys.value.map((key) => Number(key)).filter((id) => Number.isFinite(id) && id > 0)
  return ids.length ? ids : selectedIds.value
}

function clearSelection(): void {
  checkedKeys.value = []
  tableRef.value?.clearSelection()
}

function bulk(action: BulkAction): void {
  const ids = selectedAllIds()
  if (!ids.length) return
  emit('bulk', action, ids.sort((a, b) => a - b))
}

function exportSelected(): void {
  const ids = selectedAllIds()
  if (!ids.length) return
  emit('exportSelected', ids.sort((a, b) => b - a))
}

defineExpose({ clearSelection })
</script>

<template>
  <DataTable
    ref="tableRef"
    class="acc-table"
    table-id="accounts"
    :columns="columns"
    :data="rows"
    row-key="key"
    remote
    selectable
    :loading="loading"
    :refreshing="refreshing"
    :page="page"
    :page-size="pageSize"
    :item-count="total"
    :page-sizes="[50, 100, 200]"
    :empty-description="t('page.accounts.tableEmpty')"
    @update:page="(value: number) => emit('update:page', value)"
    @update:page-size="(value: number) => emit('update:pageSize', value)"
    @update:sorter="(sorter: SorterPayload | null) => emit('sorter', sorter)"
    @update:checked-keys="onCheckedKeys"
  >
    <template #toolbar>
      <slot name="toolbar" />
    </template>

    <template #bulk>
      <Btn variant="quiet" size="sm" :disabled="bulkBusy" @click="bulk('enable')">
        {{ t('page.accounts.bulkEnable') }}
      </Btn>
      <Btn variant="quiet" size="sm" :disabled="bulkBusy" @click="bulk('disable')">
        {{ t('page.accounts.bulkDisable') }}
      </Btn>
      <Btn variant="quiet" size="sm" :disabled="bulkBusy" @click="bulk('refresh')">
        {{ t('page.accounts.bulkRefresh') }}
      </Btn>
      <Btn variant="quiet" size="sm" :disabled="bulkBusy" @click="bulk('check')">
        {{ t('page.accounts.bulkCheck') }}
      </Btn>
      <Btn variant="quiet" size="sm" :disabled="bulkBusy" @click="exportSelected">
        {{ t('page.accounts.exportSelection') }}
      </Btn>
      <Btn variant="danger" size="sm" :disabled="bulkBusy" @click="bulk('delete')">
        {{ t('common.delete') }}
      </Btn>
    </template>

    <template #empty>
      <Empty
        :illustration="hasFilters ? 'search' : 'empty'"
        :icon="Inbox"
        :description="hasFilters ? t('page.accounts.emptyFiltered') : t('page.accounts.emptyPlatform')"
      >
        <Btn v-if="hasFilters" variant="default" size="sm" @click="emit('resetFilters')">
          {{ t('page.accounts.clearFilters') }}
        </Btn>
        <template v-else>
          <Btn variant="default" size="sm" @click="emit('add')">
            {{ t('page.accounts.importAccounts') }}
          </Btn>
          <Btn variant="quiet" size="sm" @click="emit('reload')">{{ t('common.refresh') }}</Btn>
        </template>
      </Empty>
    </template>
  </DataTable>
</template>

<style scoped>
.acc-table :deep(.acc-cell) {
  display: grid;
  gap: 1px;
  min-width: 0;
}

.acc-table :deep(.acc-cell__name) {
  display: block;
  max-width: 100%;
  padding: 0;
  border: 0;
  background: transparent;
  font: inherit;
  text-align: left;
  cursor: pointer;
  font-weight: 500;
  color: var(--fg);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.acc-table :deep(.acc-cell.is-disabled .acc-cell__name),
.acc-table :deep(.acc-cell.is-disabled .acc-cell__uid) {
  color: var(--fg-muted);
}

/*
 * 已禁用 = 整行灰（11 / 第 3 轮任务）：F1 的 DataTable 还没有 rowClass prop，
 * 先用 :has() 从账号格的 is-disabled 反推整行（Chrome 105+ / Safari 15.4+ / Firefox 121+；
 * 不支持的浏览器退化为只有账号格和余额灰，与上一轮一致）。F1 加 rowClass 后改成行类即可。
 * 操作列保持原色，禁用账号仍要能一眼找到「启用」。
 */
.acc-table :deep(tr:has(.acc-cell.is-disabled) > td:not(:last-child)),
.acc-table :deep(.mh-cards__item:has(.acc-cell.is-disabled)) {
  color: var(--fg-muted);
}

.acc-table :deep(tr:has(.acc-cell.is-disabled) .acc-strong),
.acc-table :deep(tr:has(.acc-cell.is-disabled) .acc-expire),
.acc-table :deep(tr:has(.acc-cell.is-disabled) .acc-note),
.acc-table :deep(tr:has(.acc-cell.is-disabled) .acc-cell__uid) {
  color: var(--fg-muted);
}

.acc-table :deep(tr:has(.acc-cell.is-disabled) .mh-meter),
.acc-table :deep(tr:has(.acc-cell.is-disabled) .acc-status) {
  filter: grayscale(1);
  opacity: 0.6;
}

.acc-table :deep(.acc-cell__name:hover) {
  color: var(--brand);
}

.acc-table :deep(.acc-cell__name:focus-visible) {
  outline: none;
  border-radius: var(--r-chip);
  box-shadow: 0 0 0 3px var(--ring);
}

/* 副行一行到底：UID 等宽、域名 sans 灰字，超长省略（不折行） */
.acc-table :deep(.acc-cell__sub) {
  display: flex;
  align-items: baseline;
  gap: var(--sp-1);
  min-width: 0;
  font-size: var(--fs-small);
  line-height: var(--lh-small);
  color: var(--fg-muted);
  white-space: nowrap;
  overflow: hidden;
}

.acc-table :deep(.acc-cell__uid) {
  flex: none;
  color: var(--fg-2);
}

.acc-table :deep(.acc-cell__sep) {
  flex: none;
  color: var(--fg-faint);
}

.acc-table :deep(.acc-cell__domain) {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

.acc-table :deep(.acc-status) {
  display: inline-flex;
  white-space: nowrap;
}

.acc-table :deep(.acc-balance) {
  display: grid;
  gap: 4px;
  min-width: 0;
}

.acc-table :deep(.acc-balance__text) {
  font-size: var(--fs-small);
  line-height: var(--lh-small);
}

.acc-table :deep(.acc-balance__total) {
  color: var(--fg-muted);
}

.acc-table :deep(.acc-strong) {
  font-weight: 500;
  color: var(--fg);
}

.acc-table :deep(.acc-muted-num) {
  color: var(--fg-muted);
}

.acc-table :deep(.acc-faint) {
  color: var(--fg-faint);
}

.acc-table :deep(.acc-muted) {
  color: var(--fg-muted);
  font-size: var(--fs-small);
}

.acc-table :deep(.acc-note) {
  display: inline-block;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  vertical-align: middle;
  font-size: var(--fs-small);
  color: var(--fg-2);
}

.acc-table :deep(.acc-expire) {
  font-size: var(--fs-small);
  color: var(--fg-2);
  white-space: nowrap;
}

.acc-table :deep(.acc-expire.is-warn) {
  color: var(--warn);
}

.acc-table :deep(.acc-expire.is-danger) {
  color: var(--danger);
}

.acc-table :deep(.acc-expire.is-neutral) {
  color: var(--fg-2);
}
/* 今日奖励：一行胶囊 + 一行「奖励日志」入口，纵向两行，不撑高行高。 */
.acc-table :deep(.acc-reward) {
  display: grid;
  gap: 2px;
  min-width: 0;
}

.acc-table :deep(.acc-reward__chips) {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
  min-width: 0;
}

.acc-table :deep(.acc-reward__chip) {
  display: inline-flex;
  align-items: center;
  height: 18px;
  padding: 0 6px;
  border-radius: var(--r-chip);
  background: var(--surface-2);
  font-size: var(--fs-small);
  line-height: 1;
  color: var(--fg-2);
  white-space: nowrap;
}

.acc-table :deep(.acc-reward__chip.is-ok) {
  background: var(--ok-soft);
  color: var(--ok);
}

.acc-table :deep(.acc-reward__chip.is-none) {
  color: var(--fg-muted);
}

.acc-table :deep(.acc-reward__chip.is-failed) {
  background: var(--danger-soft);
  color: var(--danger);
}

.acc-table :deep(.acc-reward__chip.is-unknown),
.acc-table :deep(.acc-reward__chip--plain) {
  background: transparent;
  padding: 0;
  color: var(--fg-muted);
}

.acc-table :deep(.acc-reward__log) {
  justify-self: start;
  padding: 0;
  border: 0;
  background: transparent;
  font: inherit;
  font-size: var(--fs-small);
  color: var(--fg-muted);
  cursor: pointer;
}

.acc-table :deep(.acc-reward__log:hover) {
  color: var(--brand);
}

.acc-table :deep(.acc-reward__log:focus-visible) {
  outline: none;
  border-radius: var(--r-chip);
  box-shadow: 0 0 0 3px var(--ring);
}

.acc-table :deep(.acc-reward__chip.is-stale) { color: var(--warn); }
.acc-table :deep(.acc-cell__main) {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
}

.acc-table :deep(.acc-inflight) {
  flex: none;
  padding: 0 7px;
  border: 1px solid var(--border);
  border-radius: var(--r-chip);
  background: var(--surface-2);
  color: var(--fg-muted);
  font-size: var(--fs-small);
  line-height: 18px;
  font-variant-numeric: tabular-nums;
}

.acc-table :deep(.acc-inflight.is-live) {
  color: var(--brand);
  border-color: color-mix(in srgb, var(--brand) 35%, var(--border));
  background: color-mix(in srgb, var(--brand) 8%, var(--surface-2));
}

/* 账号标签：中性 chip，分类信息不抢状态列的语义色；超长省略，鼠标悬停看全。 */
.acc-table :deep(.acc-cell__tag) {
  flex: none;
  max-width: 96px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  padding: 0 7px;
  border: 1px solid var(--border);
  border-radius: var(--r-chip);
  background: var(--surface-2);
  color: var(--fg-muted);
  font-size: var(--fs-small);
  line-height: 18px;
}

.acc-invite {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.acc-invite__link {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--mh-text-muted, #8a8f98);
  font-size: 12px;
}

.acc-invite__copy {
  border: 0;
  background: transparent;
  color: var(--mh-brand, #5b8def);
  cursor: pointer;
  font-size: 12px;
  padding: 0;
  flex: none;
}

</style>
