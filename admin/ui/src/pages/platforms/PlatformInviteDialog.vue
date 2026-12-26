<script setup lang="ts">
/**
 * 平台 · 邀请码设置（弹窗）。
 *
 * 平台菜单里点「邀请码」直接开这里，不切账号池 —— 邀请码是平台级配置，与具体账号无关。
 * 读写走 `/api/{platform}/invite`；字段认不出就显示「该平台还没有提供邀请码设置」。
 */
import { onBeforeUnmount, ref, watch } from 'vue'
import { NInput, NModal } from 'naive-ui'
import { Btn, ErrorBlock } from '@/components'
import { useKeepAliveSuspended, useToast } from '@/composables'
import { isAbortError } from '@/api/http'
import { failureText } from '@/utils/error'
import { useI18n } from '@/i18n'
import {
  getPlatformInvite,
  inviteFields,
  savePlatformInvite,
} from '@/api/platform-invite'

const props = defineProps<{ show: boolean; platform: string; label: string }>()
const emit = defineEmits<{
  (event: 'update:show', value: boolean): void
  (event: 'saved'): void
}>()

const { t } = useI18n()
const toast = useToast()
const suspended = useKeepAliveSuspended()

const code = ref('')
const link = ref('')
const supported = ref(true)
const loading = ref(false)
const saving = ref(false)
const error = ref('')
let controller: AbortController | null = null

async function load(): Promise<void> {
  controller?.abort()
  const current = new AbortController()
  controller = current
  loading.value = true
  error.value = ''
  try {
    const payload = await getPlatformInvite(props.platform, current.signal)
    if (controller !== current) return
    const fields = inviteFields(payload)
    supported.value = fields.supported
    code.value = fields.invite_code
    link.value = fields.invite_url
  } catch (err) {
    if (isAbortError(err) || controller !== current) return
    error.value = failureText(t('page.platforms.invite.loadFailed'), err)
  } finally {
    if (controller === current) {
      controller = null
      loading.value = false
    }
  }
}

async function save(): Promise<void> {
  if (saving.value || !supported.value) return
  saving.value = true
  try {
    await savePlatformInvite(props.platform, {
      invite_code: code.value.trim(),
      invite_url: link.value.trim(),
    })
    toast.success(t('page.platforms.invite.saved'))
    emit('saved')
    emit('update:show', false)
  } catch (err) {
    toast.error(failureText(t('page.platforms.invite.saveFailed'), err))
  } finally {
    saving.value = false
  }
}

watch(
  () => props.show,
  (show) => {
    if (show) {
      code.value = ''
      link.value = ''
      supported.value = true
      void load()
    } else {
      controller?.abort()
      controller = null
      loading.value = false
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  controller?.abort()
  controller = null
})
</script>

<template>
  <n-modal
    :show="show && !suspended"
    preset="card"
    class="pf-invite"
    :title="t('page.platforms.invite.title', { name: label })"
    :bordered="false"
    :mask-closable="!saving"
    :closable="!saving"
    :style="{ width: 'min(560px, calc(100vw - 32px))' }"
    @update:show="(value: boolean) => emit('update:show', value)"
  >
    <p class="pf-invite__hint">{{ t('page.platforms.invite.hint') }}</p>

    <div v-if="loading" class="pf-invite__skeleton mh-skeleton" />
    <ErrorBlock v-else-if="error" :title="error" compact @retry="load" />
    <template v-else>
      <p v-if="!supported" class="pf-invite__unsupported">
        {{ t('page.platforms.invite.unsupported') }}
      </p>
      <template v-else>
        <label class="pf-invite__field">
          <span class="pf-invite__label">{{ t('page.platforms.invite.codeLabel') }}</span>
          <n-input
            v-model:value="code"
            :placeholder="t('page.platforms.invite.codePlaceholder')"
            :disabled="saving"
          />
        </label>
        <label class="pf-invite__field">
          <span class="pf-invite__label">{{ t('page.platforms.invite.linkLabel') }}</span>
          <n-input
            v-model:value="link"
            :placeholder="t('page.platforms.invite.linkPlaceholder')"
            :disabled="saving"
          />
        </label>
      </template>
    </template>

    <template #footer>
      <div class="pf-invite__footer">
        <Btn variant="quiet" :disabled="saving" @click="emit('update:show', false)">
          {{ t('common.cancel') }}
        </Btn>
        <Btn
          variant="primary"
          :loading="saving"
          :disabled="loading || !supported"
          @click="save"
        >
          {{ t('page.platforms.invite.save') }}
        </Btn>
      </div>
    </template>
  </n-modal>
</template>

<style scoped>
.pf-invite__hint,
.pf-invite__unsupported {
  margin: 0 0 var(--sp-3);
  font-size: var(--fs-small);
  line-height: var(--lh-small);
  color: var(--fg-muted);
  text-wrap: pretty;
}

.pf-invite__unsupported {
  margin: 0;
  color: var(--fg-2);
}

.pf-invite__field {
  display: grid;
  gap: var(--sp-1);
  margin-bottom: var(--sp-3);
}

.pf-invite__label {
  font-size: var(--fs-small);
  color: var(--fg-2);
}

.pf-invite__skeleton {
  height: 96px;
  border-radius: var(--r-md);
}

.pf-invite__footer {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
}
</style>
