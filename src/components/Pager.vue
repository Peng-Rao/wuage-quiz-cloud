<script setup lang="ts">
import { computed, ref } from 'vue'

/** 分页：首末页与当前页附近的页码，其余省略；页数较多时可以输入页码跳转。 */
const props = defineProps<{ page: number; pageCount: number }>()
const emit = defineEmits<{ change: [page: number] }>()

const pages = computed(() => {
  const n = props.pageCount, p = Math.min(props.page, n)
  // 靠近首尾时多显示几页，翻页时按钮数量不变
  const near = p <= 4 ? [2, 3, 4, 5] : p >= n - 3 ? [n - 4, n - 3, n - 2, n - 1] : [p - 1, p, p + 1]
  const keep = [...new Set([1, ...near, n])].filter((x) => x >= 1 && x <= n).sort((a, b) => a - b)
  return keep.flatMap((x, i) => (i && x - keep[i - 1] > 1 ? ['…' as const, x] : [x]))
})

const target = ref('')
function go(p: number) {
  const n = Math.min(Math.max(1, p), props.pageCount)
  if (n !== props.page) emit('change', n)
}
function jump() {
  const n = Math.trunc(Number(target.value))
  target.value = ''
  if (n) go(n)
}
</script>

<template>
  <nav v-if="pageCount > 1" class="pager" aria-label="分页">
    <button :disabled="page <= 1" aria-label="上一页" @click="go(page - 1)">‹</button>
    <template v-for="(p, i) in pages" :key="i">
      <span v-if="p === '…'" class="ellipsis" aria-hidden="true">…</span>
      <button
        v-else :class="{ on: page === p }" :aria-label="`第 ${p} 页`"
        :aria-current="page === p ? 'page' : undefined" @click="go(p)"
      >{{ p }}</button>
    </template>
    <button :disabled="page >= pageCount" aria-label="下一页" @click="go(page + 1)">›</button>
    <form v-if="pageCount > 7" class="jump" @submit.prevent="jump">
      <label>跳至 <input v-model="target" inputmode="numeric" aria-label="页码"> / {{ pageCount }} 页</label>
    </form>
  </nav>
</template>

<style scoped>
.pager { display: flex; justify-content: center; flex-wrap: wrap; align-items: center; gap: 6px; padding: 8px 0; font-variant-numeric: tabular-nums; }
.pager button {
  min-width: 32px; height: 32px; padding: 0 6px; border-radius: var(--r-sm); background: var(--c-surface);
  border: 1px solid var(--c-border); font-size: 13px; color: var(--c-ink);
}
.pager button:hover:not(:disabled):not(.on) { border-color: var(--c-primary); color: var(--c-primary); }
.pager button:disabled { color: var(--c-text-4); cursor: default; }
.pager button.on { background: var(--c-primary); border-color: var(--c-primary); color: #fff; }
.ellipsis { min-width: 20px; text-align: center; color: var(--c-text-4); }
.jump { margin-left: 10px; font-size: 13px; color: var(--c-text-3); }
.jump input {
  width: 48px; height: 32px; margin: 0 4px; text-align: center; border: 1px solid var(--c-border); border-radius: var(--r-sm);
  background: var(--c-surface); color: var(--c-ink); font-size: 13px;
}
.jump input:focus { outline: none; border-color: var(--c-primary); }
@media (max-width: 640px) { .jump { margin-left: 0; width: 100%; text-align: center; } }
</style>
