<script setup lang="ts">
/** 平台图标：显式映射优先，没有映射就回落到平台包自带的 `/api/platforms/<id>/icon`。 */
import { computed, ref } from 'vue'
import { PLATFORM_FALLBACK } from './platformIcons'
import { logoUrl } from './assetUrl'
import { platformIconKind, platformRaster, platformSvgBody, resolvePlatformIconKey } from './platformLogo'

const props = withDefaults(
  defineProps<{
    /** 平台 id（trae / workbuddy / trae-cn …） */
    id: string
    size?: number
    /** 无障碍名称，默认用平台 id */
    label?: string
  }>(),
  { size: 20, label: undefined },
)

const key = computed(() => resolvePlatformIconKey(props.id))
const kind = computed(() => platformIconKind(props.id))
const body = computed(() => platformSvgBody(props.id) ?? PLATFORM_FALLBACK)
const raster = computed(() => platformRaster(props.id))
const src = computed(() => (raster.value ? logoUrl(raster.value.file) : ''))
/** 没有显式映射时的兜底：平台包里的 icon.png（加平台不用改前端映射表）。 */
const endpointSrc = computed(
  () => '/api/platforms/' + encodeURIComponent(key.value) + '/icon',
)
const endpointFailed = ref(false)
</script>

<template>
  <span
    class="mh-plogo"
    :class="'mh-plogo--' + (kind === 'fallback' && !endpointFailed ? 'raster' : kind)"
    :style="{ width: size + 'px', height: size + 'px' }"
    role="img"
    :aria-label="label || key"
    :data-tone="raster?.tone || 'color'"
  >
    <svg
      v-if="kind === 'svg'"
      class="mh-plogo__svg"
      viewBox="0 0 24 24"
      fill="currentColor"
      aria-hidden="true"
      v-html="body"
    />
    <img
      v-else-if="kind === 'raster'"
      class="mh-plogo__img"
      :src="src"
      alt=""
      loading="lazy"
      decoding="async"
    />
    <!-- 没有显式映射：先试平台自带图标，404/坏图再落四宫格占位 -->
    <img
      v-else-if="!endpointFailed"
      class="mh-plogo__img"
      :src="endpointSrc"
      alt=""
      loading="lazy"
      decoding="async"
      @error="endpointFailed = true"
    />
    <svg
      v-else
      class="mh-plogo__svg"
      viewBox="0 0 24 24"
      fill="currentColor"
      aria-hidden="true"
      v-html="body"
    />
  </span>
</template>

<style scoped>
.mh-plogo {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  color: var(--fg);
  overflow: hidden;
}

.mh-plogo--raster {
  border-radius: var(--r-chip);
}

.mh-plogo__svg {
  width: 100%;
  height: 100%;
  display: block;
}

.mh-plogo__img {
  width: 100%;
  height: 100%;
  object-fit: contain;
  display: block;
}

/* 单色位图按主题明暗调整（旧版的 data-tone 约定） */
:root[data-theme='dark'] .mh-plogo__img[data-tone='mono-light'],
:root[data-theme='dark'] .mh-plogo[data-tone='mono-light'] .mh-plogo__img {
  filter: brightness(1.5);
}

:root[data-theme='light'] .mh-plogo[data-tone='mono-dark'] .mh-plogo__img {
  filter: brightness(0.6);
}
</style>
