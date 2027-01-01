<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { aiApi } from '@/api/ai'

/** AI 不可用（额度用完、Key 无效、未配置）时的提示条；恢复后自动消失。默认插槽说明对当前页面的影响 */
const props = defineProps<{ model?: string }>()

const REFRESH = 60_000
const message = ref<string | null>(null)
let timer: ReturnType<typeof setInterval> | undefined
let seq = 0

async function load() {
  if (document.hidden) return
  const id = ++seq
  try {
    const s = await aiApi.status(props.model || undefined)
    if (id === seq) message.value = s.available ? null : s.message
  } catch { /* 状态查询失败不影响页面使用 */ }
}

watch(() => props.model, load)
onMounted(() => {
  load()
  timer = setInterval(load, REFRESH)
  document.addEventListener('visibilitychange', load)
})
onBeforeUnmount(() => {
  clearInterval(timer)
  document.removeEventListener('visibilitychange', load)
})
</script>

<template>
  <div v-if="message" class="ai-notice" role="status">
    <svg aria-hidden="true" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M10 3 2.5 16.5h15Z"/><path d="M10 8v4m0 2.2v.1"/></svg>
    <span><b>{{ message }}</b> <slot /></span>
  </div>
</template>

<style scoped>
.ai-notice { display: flex; align-items: flex-start; gap: 10px; padding: 12px 16px; border-radius: var(--r-md); font-size: 13px; line-height: 1.6; color: var(--c-warn); background: var(--c-warn-soft); }
.ai-notice svg { width: 18px; height: 18px; flex-shrink: 0; margin-top: 1px; }
.ai-notice b { font-weight: 600; }
</style>
