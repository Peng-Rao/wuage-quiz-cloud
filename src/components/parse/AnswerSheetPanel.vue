<script setup lang="ts">
import { computed } from 'vue'
import type { AnswerSheet } from '@/api/parse'
import MathText from '@/components/common/MathText.vue'

/** 只有参考答案的文件：识别到的各题答案，以及填入了哪份试卷 */
const props = defineProps<{ sheet: AnswerSheet }>()
defineEmits<{ back: [] }>()

const filledPapers = computed(() => props.sheet.papers.filter((p) => p.filled.length))
const imageNos = computed(() => props.sheet.answers.filter((a) => a.image || !a.answer).map((a) => a.no))
</script>

<template>
  <section class="card sheet">
    <header>
      <h2 class="card-title">这份文件只有参考答案</h2>
      <p>识别到 {{ sheet.answers.length }} 题答案，没有生成题目。</p>
    </header>
    <ul v-if="filledPapers.length" class="papers">
      <li v-for="p in filledPapers" :key="p.jobId">
        <span>已填入 <RouterLink :to="{ path: '/upload', query: { job: p.jobId } }">{{ p.fileName }}</RouterLink>：{{ p.filled.length }} 题，请打开试卷核对后入库</span>
        <span v-if="p.mismatched.length" class="warn">第 {{ p.mismatched.join('、') }} 题的答案与题目对不上，未填入</span>
      </li>
    </ul>
    <p v-else class="tip">没有找到缺少答案的对应试卷。上传原卷后会自动填入，两份文件的名称请尽量保持一致。</p>
    <p v-if="imageNos.length" class="warn">第 {{ imageNos.join('、') }} 题的答案含图片，图片不会填入，需要人工补充。</p>
    <ol class="answers">
      <li v-for="a in sheet.answers" :key="a.no">
        <b>{{ a.no }}</b>
        <div>
          <MathText v-if="a.answer" :text="a.answer" /><em v-else>答案为图片</em>
          <details v-if="a.analysis"><summary>解析</summary><MathText :text="a.analysis" /></details>
        </div>
      </li>
    </ol>
    <footer><button class="btn" @click="$emit('back')">返回任务列表</button></footer>
  </section>
</template>

<style scoped>
.sheet { display: flex; flex-direction: column; gap: 16px; padding: 24px; font-size: 14px; line-height: 1.7; }
.sheet p, .sheet h2 { margin: 0; }
header p { color: var(--c-text-3); font-size: 13px; }
.papers { list-style: none; margin: 0; padding: 12px 16px; display: flex; flex-direction: column; gap: 8px; border-radius: var(--r-md); background: var(--c-success-soft); overflow-wrap: anywhere; }
.papers li { display: flex; flex-direction: column; }
.tip { padding: 12px 16px; border-radius: var(--r-md); background: var(--c-surface-2); color: var(--c-text-2); }
.warn { color: var(--c-warn); font-size: 13px; }
.answers { list-style: none; margin: 0; padding: 0; border-top: 1px solid var(--c-divider); }
.answers li { display: grid; grid-template-columns: 32px minmax(0, 1fr); gap: 12px; padding: 10px 0; border-bottom: 1px solid var(--c-divider); }
.answers li > b { color: var(--c-text-3); font-variant-numeric: tabular-nums; }
.answers div { overflow-wrap: anywhere; overflow: auto hidden; }
.answers em { color: var(--c-text-3); font-style: normal; }
summary { cursor: pointer; font-size: 12px; color: var(--c-primary); }
</style>
