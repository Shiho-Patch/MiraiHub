<script setup lang="ts">
/**
 * 「获取验证码」按钮 + 极验滑块（geetest v3 `initGeetest`）。
 *
 * ## 为什么要在控制台里嵌滑块
 *
 * AStudio 的发码接口（`login/mobile/send-verify-code`）前面挂着极验挑战：
 * 服务端先 `GET chat/gee-captcha` 拿 `gt/challenge`，前端渲染滑块，用户拖完
 * 得到 `geetest_challenge / geetest_validate / geetest_seccode`，发码请求
 * 必须带齐这三样。**这是整条授权链里唯一必须由人操作的一步**；把它搬进
 * 控制台之后，就再没有任何「本机开一个浏览器」的需求了。
 *
 * ## 会话在服务端
 *
 * 挑战要与「领挑战时那个 JSESSIONID」绑定，所以浏览器只拿到 `sid` 和三个
 * 校验字段；真正的发码请求由 `/api/astudio/auth/sms/send` 在服务端发出。
 *
 * ## 每次点都要重新 init
 *
 * 极验 v3 的实例是**绑死 gt/challenge** 的：服务端每领一次挑战就是新的
 * gt/challenge，复用旧实例拿到的 validate 会被判「验证失败」。所以这里不做
 * 实例缓存，点一次领一次、渲染一次。
 *
 * ## SDK 从哪儿来
 *
 * 用极验 v3 的引导脚本 `static.geetest.com/static/js/gt.0.4.9.js`（9KB，
 * 定义 `window.initGeetest`）；它再按挑战类型从 `static.geetest.com` /
 * `dn-staticdown.qbox.me` 拉 slide/fullpage 子脚本 —— 与官网 bundle 里的
 * 加载器行为一致。控制台 CSP 已为这几个域开口子，
 * 见 `admin/server.py` 的 `_ADMIN_CSP` 注释。
 */
import { ref } from 'vue'
import { http } from '@/api/http'

const props = defineProps<{ mobile: string }>()
const emit = defineEmits<{
  (event: 'sent', payload: Record<string, unknown>): void
  (event: 'error', message: string): void
}>()

const GT_SDK = 'https://static.geetest.com/static/js/gt.0.4.9.js'
const busy = ref(false)
/** 极验 `appendTo` 的落点：挂一个不可见的 div，滑块面板由 SDK 自己定位。 */
const anchor = ref<HTMLElement | null>(null)
let sdkLoading: Promise<void> | null = null

/** 只加载一次 SDK；失败时清掉 promise 以便重试。 */
function loadSdk(): Promise<void> {
  if ((window as any).initGeetest) return Promise.resolve()
  if (sdkLoading) return sdkLoading
  sdkLoading = new Promise<void>((resolve, reject) => {
    const script = document.createElement('script')
    script.src = GT_SDK
    script.async = true
    script.onload = () => resolve()
    script.onerror = () => {
      sdkLoading = null
      script.remove()
      reject(new Error('极验 SDK 加载失败（检查网络或 CSP）'))
    }
    document.head.appendChild(script)
  })
  return sdkLoading
}

function validateFields(obj: any): Record<string, string> {
  return {
    geetest_challenge: String(obj?.geetest_challenge || ''),
    geetest_validate: String(obj?.geetest_validate || ''),
    geetest_seccode: String(obj?.geetest_seccode || ''),
  }
}

/** 点按钮：领挑战 → 拉起滑块 → 成功后由服务端发码。 */
async function start(): Promise<void> {
  if (busy.value) return
  const mobile = props.mobile.trim()
  if (!mobile) {
    emit('error', '先填手机号')
    return
  }
  busy.value = true
  try {
    const challenge = await http<Record<string, unknown>>(
      'POST', '/api/astudio/auth/sms/captcha', { body: {} })
    await loadSdk()
    const factory = (window as any).initGeetest
    if (typeof factory !== 'function') throw new Error('极验 SDK 不可用')

    await new Promise<void>((resolve) => {
      factory({
        gt: String(challenge.gt || ''),
        challenge: String(challenge.challenge || ''),
        offline: !challenge.success,
        new_captcha: Boolean(challenge.new_captcha),
        product: 'bind',
        width: '100%',
      }, (obj: any) => {
        // `product: 'bind'` 也要给一个落点，否则部分版本的面板高度是 0
        // （实测：不 appendTo 时 `.geetest_panel` 高度 0，滑块看不见）。
        try {
          if (anchor.value) obj.appendTo(anchor.value)
        } catch {
          /* 落点不在也不影响 verify() */
        }
        obj.onReady(() => obj.verify())
        obj.onSuccess(() => {
          const fields = validateFields(obj.getValidate())
          void http<Record<string, unknown>>('POST', '/api/astudio/auth/sms/send', {
            body: {
              mobile,
              sid: String(challenge.sid || ''),
              ...fields,
            },
          }).then((payload) => {
            if (payload?.sent === false) {
              emit('error', String(payload.desc || '发码失败'))
              return
            }
            emit('sent', payload)
          }).catch((error: unknown) => {
            emit('error', (error as Error)?.message || '发码失败')
          })
        })
        obj.onError(() => emit('error', '人机验证出错，请重试'))
        obj.onClose(() => resolve())
        obj.onRefresh?.(() => resolve())
      })
    })
  } catch (error) {
    emit('error', (error as Error)?.message || '人机验证初始化失败')
  } finally {
    busy.value = false
  }
}

defineExpose({ start })
</script>

<template>
  <div class="sms-code-wrap">
    <button type="button" class="sms-code-btn" :disabled="busy" @click="start">
      {{ busy ? '正在校验…' : '获取验证码' }}
    </button>
    <div ref="anchor" class="sms-code-anchor" />
  </div>
</template>

<style scoped>
.sms-code-btn {
  align-self: flex-start;
  padding: 6px 14px;
  border-radius: var(--r-sm, 8px);
  border: 1px solid var(--line, #2a2f3a);
  background: transparent;
  color: inherit;
  font-size: 13px;
  cursor: pointer;
}
.sms-code-btn:disabled { opacity: .6; cursor: default; }
.sms-code-btn:hover:not(:disabled) { border-color: var(--accent, #3b7de0); }
.sms-code-anchor { position: relative; height: 0; overflow: visible; }
</style>
