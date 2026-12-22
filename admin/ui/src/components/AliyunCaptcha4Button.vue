<script setup lang="ts">
/**
 * 阿里云 Captcha4 人机验证按钮（科搭同款）。
 *
 * ## 为什么单开一个组件
 *
 * 现有的 `SmsCaptchaButton` 是**极验 v3**（`initGeetest`，回
 * `geetest_challenge/validate/seccode`）。科搭用的是**阿里云 Captcha4**
 * （`initAlicom4`，回 `lot_number/captcha_output/pass_token/gen_time`）——
 * 两家 SDK 的回调和字段完全不同，混在一个组件里只会更难维护。
 *
 * 小浣熊那套也是阿里云验证码（`captcha_token`），同一个供应商、不同代次。
 *
 * ## 协议（科搭 `/ct4.js`，`"v1.0.0 Captcha4 Inc."`）
 *
 * ```js
 * initAlicom4({captchaId, language:'zh-cn', product:'bind',
 *              protocol:'https:', https:true, onError}, t => {
 *   t.appendTo('body').onNextReady(()=>t.showCaptcha())
 *    .onClose(...).onError(...)
 *    .onSuccess(() => t.getValidate());   // 四元组
 * });
 * ```
 *
 * ## 用法
 *
 * ```vue
 * <AliyunCaptcha4Button
 *   :config="{ captcha_id, sdk_url }"
 *   label="获取验证码"
 *   @verified="(captcha) => sendSms({ ...form, ...captcha })"
 *   @error="toast.error" />
 * ```
 *
 * 父组件拿到四元组后 POST `/api/codar/auth/sms/start` 即可 —— 服务端只做转发，
 * `pass_token` 必须在浏览器里生成，这是上游强制的。
 */
import { onBeforeUnmount, ref } from 'vue'

interface Captcha4Config {
  captcha_id: string
  sdk_url: string
}

const props = withDefaults(defineProps<{
  /** 服务端 `/auth/captcha-config` 的原样回执。 */
  config: Captcha4Config
  label?: string
  /** 验证码面板挂在哪个元素上，默认 body。 */
  mount?: string
  disabled?: boolean
}>(), {
  label: '人机验证',
  mount: 'body',
  disabled: false,
})

const emit = defineEmits<{
  (event: 'verified', payload: Record<string, string>): void
  (event: 'error', message: string): void
}>()

const busy = ref(false)
const passed = ref(false)

let sdkPromise: Promise<void> | null = null
let instance: any = null

/** 加载 SDK（同一页只加载一次）。 */
function loadSdk(): Promise<void> {
  if (sdkPromise) return sdkPromise
  sdkPromise = new Promise<void>((resolve, reject) => {
    if ((window as any).initAlicom4) {
      resolve()
      return
    }
    const script = document.createElement('script')
    script.src = props.config.sdk_url
    script.async = true
    script.onload = () => resolve()
    script.onerror = () => {
      sdkPromise = null
      reject(new Error('人机验证脚本加载失败'))
    }
    document.head.appendChild(script)
  })
  return sdkPromise
}

function start(): void {
  if (props.disabled || busy.value) return
  busy.value = true
  loadSdk()
    .then(() => new Promise<void>((resolve, reject) => {
      const factory = (window as any).initAlicom4
      if (typeof factory !== 'function') {
        reject(new Error('人机验证 SDK 没有暴露 initAlicom4'))
        return
      }
      factory({
        captchaId: props.config.captcha_id,
        language: 'zh-cn',
        product: 'bind',
        protocol: 'https:',
        https: true,
        onError: () => reject(new Error('人机验证加载失败，请重试')),
      }, (captcha: any) => {
        instance = captcha
        captcha
          .appendTo(props.mount)
          .onNextReady(() => captcha.showCaptcha())
          .onClose(() => reject(new Error('请先完成人机验证')))
          .onError(() => reject(new Error('人机验证失败，请重试')))
          .onSuccess(() => {
            const raw = captcha.getValidate?.() || {}
            // 上游只认这四个字段，顺序无关；空值让服务端去报（那边有具体文案）。
            const payload = {
              lot_number: String(raw.lot_number || ''),
              captcha_output: String(raw.captcha_output || ''),
              pass_token: String(raw.pass_token || ''),
              gen_time: String(raw.gen_time || ''),
            }
            try { captcha.destroy?.() } catch { /* 销毁失败不影响结果 */ }
            instance = null
            passed.value = true
            resolve()
            emit('verified', payload)
          })
      })
    }))
    .catch((error: Error) => {
      emit('error', error.message || '人机验证失败')
    })
    .finally(() => {
      busy.value = false
    })
}

onBeforeUnmount(() => {
  try { instance?.destroy?.() } catch { /* 组件卸载时销毁失败可忽略 */ }
  instance = null
})

defineExpose({ restart: () => { passed.value = false } })
</script>

<template>
  <button
    type="button"
    class="aliyun-captcha-btn"
    :class="{ 'is-passed': passed }"
    :disabled="disabled || busy"
    @click="start">
    <span v-if="busy" class="aliyun-captcha-btn__spin" aria-hidden="true" />
    <span>{{ busy ? '验证中…' : (passed ? '已验证' : label) }}</span>
  </button>
</template>

<style scoped>
.aliyun-captcha-btn {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 0 13px;
  height: 32px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl, 9px);
  background: var(--surface-2);
  color: var(--fg-2);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  white-space: nowrap;
}
.aliyun-captcha-btn:hover:not(:disabled) {
  border-color: color-mix(in srgb, var(--brand) 40%, var(--border));
  color: var(--fg);
}
.aliyun-captcha-btn:disabled { opacity: .6; cursor: not-allowed; }
.aliyun-captcha-btn.is-passed { color: var(--ok); border-color: color-mix(in srgb, var(--ok) 40%, var(--border)); }
.aliyun-captcha-btn__spin {
  width: 12px;
  height: 12px;
  border: 1.5px solid currentColor;
  border-top-color: transparent;
  border-radius: 50%;
  animation: aliyun-captcha-spin .8s linear infinite;
}
@keyframes aliyun-captcha-spin { to { transform: rotate(360deg); } }
</style>
