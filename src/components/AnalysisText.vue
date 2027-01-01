<script setup lang="ts">
import { computed } from 'vue'
import MathText from './MathText.vue'

/** 题目讲解：带【分析】【详解】【易错】等小标题时分段显示，否则原样显示 */
const props = defineProps<{ text: string }>()

const HEAD = /【(分析|详解|解答|易错|点睛|点评)】/

const parts = computed(() => {
  const s = props.text.split(HEAD)
  // split 带捕获组：[标题前的文字, 标题, 内容, 标题, 内容, …]
  const out: { head: string; body: string }[] = s[0].trim() ? [{ head: '', body: s[0].trim() }] : []
  for (let i = 1; i < s.length; i += 2) if (s[i + 1].trim()) out.push({ head: s[i], body: s[i + 1].trim() })
  return out
})
</script>

<template>
  <MathText v-if="!parts.some((p) => p.head)" :text="text" />
  <span v-else class="analysis">
    <span v-for="(p, i) in parts" :key="i" class="part" :class="{ tip: p.head === '易错' }">
      <span v-if="p.head" class="head">{{ p.head }}</span><MathText :text="p.body" />
    </span>
  </span>
</template>

<style scoped>
.analysis, .part { display: block; }
.part + .part { margin-top: 6px; }
.head { margin-right: 8px; font-weight: 600; color: var(--c-text-2); }
.head::after { content: '：'; margin-right: -8px; }
.tip .head { color: var(--c-warn); }
</style>
