<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { Github, Star, X } from 'lucide-vue-next'
import { useI18n } from '@/i18n'

const { t } = useI18n()
const key = 'miraihub.github-star.hidden'
const hidden = ref(false)
const celebrated = ref(false)
const starCount = ref<number | null>(null)
const REPOSITORY = 'xiaofan6ya/MiraiHub'
const CACHE_KEY = 'miraihub.github-star.count'
const CACHE_TTL = 6 * 60 * 60 * 1000
let countController: AbortController | null = null

try {
  hidden.value = localStorage.getItem(key) === '1'
} catch {
  // Storage can be unavailable in private browsing. The dismiss state still lasts for this page.
}

function dismiss(): void {
  hidden.value = true
  try {
    localStorage.setItem(key, '1')
  } catch {
    // Keep the prompt dismissed for the current page when storage is unavailable.
  }
}

function celebrate(): void {
  celebrated.value = false
  requestAnimationFrame(() => {
    celebrated.value = true
  })
}

onMounted(() => {
  try {
    const cached = JSON.parse(localStorage.getItem(CACHE_KEY) || 'null')
    if (Number.isInteger(cached?.count) && cached.count >= 0) {
      starCount.value = cached.count
      if (Date.now() - cached.savedAt < CACHE_TTL) return
    }
  } catch {
    // Fetch the public count when there is no usable local cache.
  }

  const controller = new AbortController()
  countController = controller
  const timeout = window.setTimeout(() => controller.abort(), 3500)
  fetch(`https://api.github.com/repos/${REPOSITORY}`, {
    headers: { Accept: 'application/vnd.github+json' },
    signal: controller.signal,
  })
    .then((response) => {
      if (!response.ok) throw new Error(`GitHub API returned ${response.status}`)
      return response.json()
    })
    .then((repo: { stargazers_count?: unknown }) => {
      const count = Number(repo.stargazers_count)
      if (!Number.isInteger(count) || count < 0) return
      starCount.value = count
      try {
        localStorage.setItem(CACHE_KEY, JSON.stringify({ count, savedAt: Date.now() }))
      } catch {
        // The live count remains visible when storage is unavailable.
      }
    })
    .catch(() => {})
    .finally(() => {
      window.clearTimeout(timeout)
      if (countController === controller) countController = null
    })
})

onBeforeUnmount(() => countController?.abort())

const formattedStarCount = () =>
  starCount.value === null ? '' : new Intl.NumberFormat().format(starCount.value)
</script>

<template>
  <Transition name="star-prompt">
    <aside v-if="!hidden" class="star-prompt" aria-label="GitHub Star">
      <div class="star-prompt__message">
        <span class="star-prompt__spark" aria-hidden="true"><Star :size="17" fill="currentColor" /></span>
        <span class="star-prompt__copy">{{ t('common.githubStar') }}</span>
      </div>

      <a
        class="star-prompt__action"
        href="https://github.com/xiaofan6ya/MiraiHub"
        target="_blank"
        rel="noopener noreferrer"
        :aria-label="t('common.githubStar')"
        :title="starCount === null ? t('common.githubStarAction') : t('common.githubStarCountTitle', { count: formattedStarCount() })"
        @click="celebrate"
      >
        <Github :size="15" aria-hidden="true" />
        <span>{{ starCount === null ? t('common.githubStarAction') : formattedStarCount() }}</span>
        <Star class="star-prompt__action-star" :size="13" fill="currentColor" aria-hidden="true" />
      </a>

      <button
        class="star-prompt__close"
        type="button"
        :aria-label="t('common.close')"
        :title="t('common.close')"
        @click="dismiss"
      >
        <X :size="15" aria-hidden="true" />
      </button>

      <span v-if="celebrated" class="star-prompt__celebration" aria-hidden="true">✦</span>
    </aside>
  </Transition>
</template>

<style scoped>
.star-prompt {
  --star-accent: #f5b942;
  position: fixed;
  z-index: 18;
  right: max(20px, env(safe-area-inset-right));
  bottom: calc(20px + env(safe-area-inset-bottom));
  display: flex;
  align-items: center;
  gap: 13px;
  max-width: min(620px, calc(100vw - 32px));
  padding: 8px 9px 8px 14px;
  border: 1px solid color-mix(in srgb, var(--border-strong) 70%, transparent);
  border-radius: 14px;
  color: var(--fg);
  background: color-mix(in srgb, var(--surface-raised) 94%, transparent);
  box-shadow: var(--shadow-pop);
  -webkit-backdrop-filter: blur(16px) saturate(1.25);
  backdrop-filter: blur(16px) saturate(1.25);
  transform-origin: bottom right;
}

.star-prompt__message {
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 10px;
}

.star-prompt__spark {
  display: grid;
  flex: 0 0 auto;
  width: 30px;
  height: 30px;
  place-items: center;
  border-radius: 10px;
  color: #8b5a00;
  background: color-mix(in srgb, var(--star-accent) 22%, var(--surface));
  animation: star-glow 3.8s ease-in-out 1.2s infinite;
}

:global(:root[data-theme="dark"]) .star-prompt__spark { color: #ffd36d; }

.star-prompt__copy {
  overflow: hidden;
  font: 500 13px/1.45 var(--font-sans);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.star-prompt__action,
.star-prompt__close {
  display: inline-flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: center;
  border: 1px solid var(--border);
  color: var(--fg);
  background: var(--surface);
  transition: color .18s ease, background .18s ease, border-color .18s ease, transform .18s ease, box-shadow .18s ease;
}

.star-prompt__action {
  gap: 7px;
  min-height: 34px;
  padding: 0 11px;
  border-radius: 9px;
  font: 600 12px/1 var(--font-sans);
  text-decoration: none;
  white-space: nowrap;
}

.star-prompt__action:hover {
  transform: translateY(-1px);
  border-color: color-mix(in srgb, var(--star-accent) 68%, var(--border));
  background: color-mix(in srgb, var(--star-accent) 12%, var(--surface));
  box-shadow: 0 3px 10px color-mix(in srgb, var(--star-accent) 18%, transparent);
}

.star-prompt__action:active { transform: translateY(0) scale(.97); }
.star-prompt__action-star {
  color: #f5b400;
  filter: drop-shadow(0 0 2px #f5b40080);
  stroke-width: 2.5;
}
.star-prompt__count { font-variant-numeric: tabular-nums; }
:global(:root[data-theme="dark"]) .star-prompt__action-star { color: #ffd34f; }

.star-prompt__close {
  width: 30px;
  height: 30px;
  padding: 0;
  border-color: transparent;
  border-radius: 8px;
  color: var(--fg-muted);
  background: transparent;
  cursor: pointer;
}

.star-prompt__close:hover {
  color: var(--fg);
  background: var(--surface-hover);
}

.star-prompt__action:focus-visible,
.star-prompt__close:focus-visible {
  outline: 2px solid var(--brand);
  outline-offset: 2px;
}

.star-prompt__celebration {
  position: absolute;
  top: -7px;
  right: 57px;
  color: var(--star-accent);
  pointer-events: none;
  animation: celebrate .7s ease-out both;
}

.star-prompt-enter-active { animation: prompt-in .42s cubic-bezier(.2,.8,.2,1) both; }
.star-prompt-leave-active { animation: prompt-out .2s ease-in both; pointer-events: none; }

@keyframes prompt-in {
  from { opacity: 0; transform: translate(8px, 12px) scale(.96); }
  to { opacity: 1; transform: translate(0) scale(1); }
}
@keyframes prompt-out {
  to { opacity: 0; transform: translate(8px, 8px) scale(.97); }
}
@keyframes star-glow {
  0%, 78%, 100% { transform: rotate(0) scale(1); filter: drop-shadow(0 0 0 transparent); }
  84% { transform: rotate(-12deg) scale(1.12); filter: drop-shadow(0 0 5px #f5b94280); }
  90% { transform: rotate(8deg) scale(1.06); }
}
@keyframes celebrate {
  from { opacity: 0; transform: translateY(4px) scale(.5) rotate(-25deg); }
  35% { opacity: 1; }
  to { opacity: 0; transform: translateY(-16px) scale(1.15) rotate(18deg); }
}

@media (max-width: 760px) {
  .star-prompt {
    right: max(12px, env(safe-area-inset-right));
    bottom: calc(78px + env(safe-area-inset-bottom));
    gap: 8px;
    max-width: calc(100vw - 24px);
    padding: 7px 7px 7px 9px;
    border-radius: 13px;
  }
  .star-prompt__message { gap: 7px; }
  .star-prompt__spark { width: 28px; height: 28px; }
  .star-prompt__copy { max-width: 32vw; font-size: 12px; }
  .star-prompt__action { min-height: 32px; gap: 5px; padding: 0 8px; }
  .star-prompt__close { width: 28px; height: 28px; }
}

@media (max-width: 390px) {
  .star-prompt__copy { max-width: 26vw; }
}

@media (prefers-reduced-motion: reduce) {
  .star-prompt,
  .star-prompt-enter-active,
  .star-prompt-leave-active,
  .star-prompt__spark,
  .star-prompt__celebration { animation: none; }
  .star-prompt__action,
  .star-prompt__close { transition: none; }
}
</style>
