<script setup lang="ts">
import { computed } from 'vue'
import type { DuplicateUpload } from '@/api/parse'
import { STATUS_LABELS } from '@/utils/stages'
import ModalDialog from '@/components/common/ModalDialog.vue'

/** 上传的试卷以前传过（或本次选了两次）：提醒并让用户决定。关闭弹窗等同取消上传 */
const props = defineProps<{ found: { items: DuplicateUpload[]; total: number } | null }>()
const emit = defineEmits<{ answer: [choice: 'skip' | 'all' | null] }>()

const open = computed({ get: () => !!props.found, set: (v) => { if (!v && props.found) emit('answer', null) } })
const items = computed(() => props.found?.items ?? [])
const total = computed(() => props.found?.total ?? 0)
const rest = computed(() => total.value - items.value.length)

const DATE = new Intl.DateTimeFormat('zh-CN', { year: 'numeric', month: 'numeric', day: 'numeric' })
function detail(d: DuplicateUpload): string {
  if (d.reason === 'same_upload') return `与本次选择的「${d.existingName}」内容相同`
  const state = d.unfinished ? '未完成，可在任务列表中直接重试' : d.status ? STATUS_LABELS[d.status] : ''
  const name = d.existingName === d.fileName ? '' : `，文件名「${d.existingName}」`
  return `${d.createdAt ? DATE.format(new Date(d.createdAt)) : '以前'} 上传过${name} · ${state}`
}
</script>

<template>
  <ModalDialog v-model="open" :title="total > 1 ? `${items.length} 份试卷重复` : '这份试卷已经上传过'" :width="520">
    <div class="dup">
      <p>以下试卷的文件内容完全相同，重复解析会消耗 AI 额度，并产生重复的题目。</p>
      <ul>
        <li v-for="d in items" :key="d.index">
          <b>{{ d.fileName }}</b>
          <span>{{ detail(d) }}<template v-if="d.jobId"> · <RouterLink :to="{ path: '/upload', query: { job: d.jobId } }" target="_blank">查看</RouterLink></template></span>
        </li>
      </ul>
    </div>
    <template #footer>
      <button class="btn" @click="emit('answer', null)">取消上传</button>
      <button class="btn" :class="{ 'btn-outline': rest > 0 }" @click="emit('answer', 'all')">{{ total > 1 ? '全部解析' : '仍然解析' }}</button>
      <button v-if="rest > 0" class="btn btn-primary" @click="emit('answer', 'skip')">跳过重复，解析其余 {{ rest }} 份</button>
    </template>
  </ModalDialog>
</template>

<style scoped>
.dup { display: flex; flex-direction: column; gap: 12px; font-size: 14px; line-height: 1.7; color: var(--c-text-2); }
.dup p { margin: 0; }
.dup ul { list-style: none; margin: 0; padding: 0; max-height: 320px; overflow: auto; border: 1px solid var(--c-divider); border-radius: var(--r-md); }
.dup li { display: flex; flex-direction: column; gap: 2px; padding: 10px 14px; }
.dup li + li { border-top: 1px solid var(--c-divider); }
.dup b { font-weight: 600; color: var(--c-ink); overflow-wrap: anywhere; }
.dup span { font-size: 12px; color: var(--c-text-3); }
</style>
