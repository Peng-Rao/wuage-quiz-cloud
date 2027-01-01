<script setup lang="ts">
import AiNotice from '@/components/common/AiNotice.vue'
import LazyImg from '@/components/common/LazyImg.vue'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { useRouter } from 'vue-router'
import { bankApi, type ComposeMessage, type ComposeModels, type ComposeResult, type ComposeSessionItem } from '@/api/bank'
import MathText from '@/components/common/MathText.vue'
import MaterialText from '@/components/common/MaterialText.vue'
import LoadingState from '@/components/common/LoadingState.vue'
import { CN_NUM, coefToDiff } from '@/data/constants'
import { useAppStore } from '@/stores/app'
import { noSep, optionCols, optionLabel, provideSubject } from '@/utils/subject'
import { fromBank, useBasketStore } from '@/stores/basket'
import ModalDialog from '@/components/common/ModalDialog.vue'
import { examplesFor } from './examples'

/** AI 组卷：老师用文字描述学生情况与要求，多个 Agent 并行从题库挑题，分值由程序核对；可多轮修改，只改动要求涉及的部分 */
const { stage, subject } = storeToRefs(useAppStore())
const basket = useBasketStore()
const router = useRouter()

const examples = computed(() => examplesFor(stage.value, subject.value))
const layout = provideSubject(subject)
const DIFF_CLASS = { 容易: 'easy', 适中: 'mid', 较难: 'hard' } as const

const messages = ref<ComposeMessage[]>([])
const input = ref('')
const models = ref<ComposeModels | null>(null)
const model = ref('')
const total = ref(100)
const difficulty = ref(0.45)
const busy = ref(false)
const error = ref('')
const result = ref<ComposeResult | null>(null)
const chatBox = ref<HTMLElement>()
const inputBox = ref<HTMLTextAreaElement>()
/** 还没有对话时只显示居中的对话框；发送后左侧为对话，右侧为试卷预览 */
const started = computed(() => messages.value.length > 0 || !!result.value)
/** 本次组卷的进度，依次为 AI 做的每一步 */
const steps = ref<string[]>([])
let requestSeq = 0
let controller: AbortController | null = null

// 组卷记录：每次组卷自动保存为本人的记录，可继续对话、重新打开或删除
const sessionId = ref<string | null>(null)
const sessions = ref<ComposeSessionItem[]>([])
const showHistory = ref(false)
const opening = ref('')
const current = computed(() => sessions.value.find((s) => s.id === sessionId.value))

async function loadSessions() {
  const [st, sub] = [stage.value, subject.value]
  try {
    const list = await bankApi.listComposeSessions(st, sub)
    if (st === stage.value && sub === subject.value) sessions.value = list
  } catch { /* 记录列表加载失败不影响组卷 */ }
}

onMounted(async () => {
  void loadSessions()
  focusInput()
  models.value = await bankApi.listComposeModels().catch(() => null)
})

const when = (s: string) => new Date(s).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })

async function openSession(id: string) {
  if (busy.value || opening.value) return
  opening.value = id
  error.value = ''
  try {
    const d = await bankApi.getComposeSession(id)
    requestSeq++
    sessionId.value = d.id
    messages.value = d.messages
    result.value = d.result
    total.value = d.total
    difficulty.value = d.difficulty
    // 记录所用模型仍可选时沿用，否则用默认模型
    model.value = d.model && d.model !== models.value?.defaultModel && models.value?.models.includes(d.model) ? d.model : ''
    showHistory.value = false
    scrollToEnd()
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    opening.value = ''
  }
}

async function renameSession(s: ComposeSessionItem) {
  const title = window.prompt('重命名组卷记录', s.title)?.trim()
  if (!title || title === s.title) return
  try {
    const updated = await bankApi.renameComposeSession(s.id, title)
    sessions.value = sessions.value.map((x) => (x.id === s.id ? updated : x))
  } catch (e) { error.value = (e as Error).message }
}

async function removeSession(s: ComposeSessionItem) {
  if (!confirm(`删除组卷记录「${s.title}」？删除后无法恢复。`)) return
  try {
    await bankApi.deleteComposeSession(s.id)
    sessions.value = sessions.value.filter((x) => x.id !== s.id)
    if (sessionId.value === s.id) restart()
  } catch (e) { error.value = (e as Error).message }
}

function newSession() {
  restart()
  showHistory.value = false
  focusInput()
}

const alternateModels = computed(() => models.value?.models.filter((id) => id !== models.value?.defaultModel) ?? [])
const count = computed(() => result.value?.sections.reduce((a, s) => a + s.items.length, 0) ?? 0)
/** 各大题及题号（全卷连续编号） */
const sections = computed(() => {
  let no = 0
  return (result.value?.sections ?? []).map((s, i) => ({
    ...s, heading: `${CN_NUM[i] ?? i + 1}、${s.type}（共 ${s.items.length} 题，${s.score} 分）`,
    items: s.items.map((it) => ({ ...it, no: ++no })),
  }))
})

/** 触屏上聚焦会弹出键盘，只在有鼠标的设备上自动聚焦 */
function focusInput() {
  if (window.matchMedia('(hover: hover)').matches) void nextTick(() => inputBox.value?.focus({ preventScroll: true }))
}

async function scrollToEnd() {
  await nextTick()
  chatBox.value?.scrollTo({ top: chatBox.value.scrollHeight, behavior: 'smooth' })
}

async function send(text = input.value) {
  const content = text.trim()
  if (!content || busy.value) return
  const seq = ++requestSeq
  const history = [...messages.value, { role: 'user' as const, content }]
  messages.value = history
  // 点「换一道」等按钮发送时，保留输入框中尚未发送的内容
  if (text === input.value) input.value = ''
  busy.value = true
  steps.value = []
  const abort = controller = new AbortController()
  error.value = ''
  scrollToEnd()
  try {
    const r = await bankApi.compose({
      stage: stage.value, subject: subject.value, total: total.value, difficulty: difficulty.value, messages: history.slice(-20),
      model: model.value || undefined, sessionId: sessionId.value ?? undefined,
    }, (step) => {
      if (seq !== requestSeq) return
      steps.value.push(step)
      scrollToEnd()
    }, abort.signal)
    if (seq !== requestSeq) return
    result.value = r
    sessionId.value = r.sessionId ?? sessionId.value
    void loadSessions()
    messages.value = [...history, { role: 'assistant', content: r.reply }]
    // 对话中调整了总分、难度时同步到设置
    if (r.total) total.value = r.total
    difficulty.value = r.difficulty
  } catch (e) {
    if (seq !== requestSeq) return
    // 失败或停止时撤回这条消息，放回输入框便于重试
    messages.value = history.slice(0, -1)
    if (!input.value.trim()) input.value = content
    if (!abort.signal.aborted) error.value = (e as Error).message
  } finally {
    if (seq === requestSeq) {
      busy.value = false
      scrollToEnd()
      focusInput()
    }
  }
}

function onKeydown(e: KeyboardEvent) {
  // 输入法选词时的回车不发送
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault()
    send()
  }
}

/** 停止本次组卷，已有的试卷不变 */
function stop() {
  controller?.abort()
}

function swap(no: number) {
  send(`第 ${no} 题换一道，知识点和难度相近`)
}

onBeforeUnmount(stop)

function restart() {
  requestSeq++
  stop()
  steps.value = []
  busy.value = false
  messages.value = []
  result.value = null
  error.value = ''
  sessionId.value = null
}

// 切换学段学科后，此前的对话与试卷不再适用；记录列表换成该学科的
watch([stage, subject], () => {
  restart()
  showHistory.value = false
  sessions.value = []
  void loadSessions()
})

function toBasket() {
  const r = result.value
  if (!r) return
  if (basket.count && !confirm(`试题篮中已有 ${basket.count} 道题，将替换为本次组卷的 ${count.value} 道题，是否继续？`)) return
  const items = r.sections.flatMap((s) => s.items)
  basket.replace(items.map((it) => fromBank(it.question)))
  for (const it of items) basket.setScore(it.question.id, it.score)
  router.push('/paper')
}
</script>

<template>
  <main class="compose container" :class="{ started }">
    <section class="chat" :class="{ 'card sticky-side': started }">
      <template v-if="started">
        <div class="chat-head">
          <span class="card-title">AI 组卷 · {{ stage }}{{ subject }}</span>
          <span class="head-actions">
            <button v-if="sessions.length" class="btn-link" :disabled="busy" @click="showHistory = true">历史记录</button>
            <button class="btn-link" :disabled="busy" @click="newSession">新建组卷</button>
          </span>
        </div>
        <p v-if="current" class="session-title" :title="current.title">当前记录：{{ current.title }}</p>
        <div ref="chatBox" class="chat-body">
          <div v-for="(m, i) in messages" :key="i" class="msg anim-rise" :class="m.role">{{ m.content }}</div>
          <div v-if="busy" class="msg assistant pending">
            <LoadingState compact label="AI 正在组卷…" />
            <ol v-if="steps.length" class="steps" aria-live="polite">
              <li v-for="(step, i) in steps" :key="i" :class="{ latest: i === steps.length - 1 }">{{ step }}</li>
            </ol>
          </div>
        </div>
      </template>
      <header v-else class="hello">
        <p>AI 组卷 · {{ stage }}{{ subject }}</p>
        <h1 class="serif">想组一份什么样的试卷？</h1>
      </header>

      <AiNotice :model="model">期间只能按关键词匹配选题。</AiNotice>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <form class="composer" @submit.prevent="send()">
        <textarea
          ref="inputBox" v-model="input" :rows="started ? 2 : 3" maxlength="2000" :disabled="busy" aria-label="组卷要求"
          :placeholder="started ? '继续提出修改要求，如「第 3 题换一道」' : '描述学生情况和组卷要求，AI 会从校本题库中挑题'"
          @keydown="onKeydown"
        />
        <div class="toolbar">
          <div class="settings">
            <label v-if="models?.defaultModel" class="model" title="模型">
              <span class="sr">模型</span>
              <select v-model="model" :disabled="busy">
                <option value="">{{ models.defaultModel }}</option>
                <option v-for="id in alternateModels" :key="id" :value="id">{{ id }}</option>
              </select>
            </label>
            <label>总分 <input v-model.number="total" type="number" min="10" max="300" step="1" :disabled="busy"></label>
            <label class="diff">难度
              <input v-model.number="difficulty" type="range" min="0.1" max="0.9" step="0.05" :disabled="busy">
              <span :class="DIFF_CLASS[coefToDiff(difficulty)]">{{ coefToDiff(difficulty) }} {{ difficulty.toFixed(2) }}</span>
            </label>
          </div>
          <button v-if="busy" key="stop" type="button" class="go stop" aria-label="停止" title="停止" @click="stop">
            <svg viewBox="0 0 20 20" fill="currentColor" aria-hidden="true"><rect x="5.5" y="5.5" width="9" height="9" rx="1.5" /></svg>
          </button>
          <button v-else key="send" type="submit" class="go" aria-label="发送" title="发送（Enter）" :disabled="!input.trim()">
            <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 16V4.5M5 9.5l5-5 5 5" /></svg>
          </button>
        </div>
      </form>
      <p class="hint">请勿输入学生姓名等身份信息。Shift + Enter 换行，记录自动保存，仅本人可见。</p>

      <template v-if="!started">
        <div class="examples">
          <button v-for="(ex, i) in examples" :key="ex" class="example anim-rise" :style="{ '--i': i }" @click="send(ex)">{{ ex }}</button>
        </div>
        <div v-if="sessions.length" class="recent">
          <div class="recent-head">
            <span>最近的组卷</span>
            <button class="btn-link" @click="showHistory = true">全部 {{ sessions.length }} 条</button>
          </div>
          <button v-for="s in sessions.slice(0, 3)" :key="s.id" class="recent-item" :disabled="!!opening" @click="openSession(s.id)">
            <span>{{ s.title }}</span><small>{{ when(s.updatedAt) }}</small>
          </button>
        </div>
      </template>
    </section>

    <section v-if="started" class="card result anim-rise" aria-label="试卷预览" :aria-busy="busy">
      <LoadingState v-if="busy && !result" label="AI 正在为你组卷…" :detail="steps.at(-1) ?? '正在理解要求、分头挑题，请稍候'" :rows="3" />
      <div v-else-if="!result" class="empty">
        <p>组好的试卷会显示在这里</p>
      </div>
      <template v-else>
        <LoadingState v-if="busy" compact label="正在按新要求调整试卷…" />
        <div class="result-head">
          <div>
            <h1 class="serif">{{ result.title }}</h1>
            <div class="stats">
              <span>{{ count }} 题</span>
              <span>总分 {{ result.total }} 分</span>
              <span>
                平均难度 <b :class="DIFF_CLASS[coefToDiff(result.actualDifficulty)]">{{ result.actualDifficulty.toFixed(2) }}</b>
                （目标 {{ result.difficulty.toFixed(2) }}）
              </span>
              <span v-if="!result.ai" class="tag">关键词匹配</span>
              <span v-else-if="result.model" class="tag">{{ result.model }}</span>
            </div>
          </div>
          <button class="btn btn-primary" :disabled="busy || !count" @click="toBasket">加入试题篮并编辑</button>
        </div>

        <details v-if="result.steps?.length" class="done-steps">
          <summary>AI 做了什么</summary>
          <ol class="steps"><li v-for="(step, i) in result.steps" :key="i">{{ step }}</li></ol>
        </details>

        <div v-if="result.focus.length" class="focus">
          <span class="label">重点知识点</span>
          <span v-for="f in result.focus" :key="f.name" class="chip is-soft" :title="f.path ?? f.name">{{ f.name }} × {{ f.count }}</span>
        </div>
        <ul v-if="result.gaps.length" class="gaps">
          <li v-for="g in result.gaps" :key="g">{{ g }}</li>
        </ul>

        <section v-for="s in sections" :key="s.type" class="sec">
          <h2>{{ s.heading }}</h2>
          <article v-for="(it, i) in s.items" :key="it.question.id" class="q anim-rise" :style="{ '--i': i }">
            <MaterialText v-if="it.question.material" :text="it.question.material" initial="collapsed" />
            <div class="q-stem serif" :class="`lay-${layout}`">
              <span class="no">{{ it.no }}{{ noSep(layout) }}</span><span class="score">（{{ it.score }} 分）</span><MathText :text="it.question.stem" />
            </div>
            <div v-if="it.question.images.length" class="images">
              <LazyImg v-for="src in it.question.images" :key="src" :src="src" alt="题目配图" />
            </div>
            <div
              v-if="it.question.options.length" class="options opt-fixed serif"
              :class="[`lay-${layout}`, `cols-${optionCols(it.question.options)}`]"
            >
              <span v-for="(o, i) in it.question.options" :key="i"><b>{{ optionLabel(layout, i) }}</b><MathText :text="o" /></span>
            </div>
            <div class="q-meta">
              <span :class="DIFF_CLASS[coefToDiff(it.question.coef)]">{{ coefToDiff(it.question.coef) }} {{ it.question.coef.toFixed(2) }}</span>
              <span v-for="k in it.question.knowledgePoints" :key="k.id" :title="k.path ?? k.name">{{ k.name }}</span>
              <span v-if="it.question.source" class="src" :title="it.question.source.label">{{ it.question.source.label }}</span>
              <button class="btn-link swap" :disabled="busy" :aria-label="`第 ${it.no} 题换一道`" @click="swap(it.no)">换一道</button>
            </div>
          </article>
        </section>
      </template>
    </section>

    <ModalDialog v-model="showHistory" :title="`${stage}${subject} · 组卷记录`" :width="560">
      <div class="history">
        <p v-if="error" class="error" role="alert">{{ error }}</p>
        <p v-if="!sessions.length" class="history-empty">还没有{{ stage }}{{ subject }}的组卷记录。组卷后会自动保存在这里，只有你自己能看到。</p>
        <div v-for="s in sessions" :key="s.id" class="session" :class="{ current: s.id === sessionId }">
          <button class="session-main" :disabled="!!opening" @click="openSession(s.id)">
            <b>{{ s.title }}</b>
            <span v-if="s.preview">{{ s.preview }}</span>
            <small>{{ s.turns }} 轮对话 · {{ s.questionCount }} 题 · {{ s.total }} 分 · {{ when(s.updatedAt) }}</small>
            <LoadingState v-if="opening === s.id" compact label="正在打开…" />
          </button>
          <span class="session-ops">
            <button class="btn-link" @click="renameSession(s)">重命名</button>
            <button class="btn-link danger" @click="removeSession(s)">删除</button>
          </span>
        </div>
      </div>
    </ModalDialog>
  </main>
</template>

<style scoped>
.compose { width: 100%; padding-top: 20px; padding-bottom: 48px; }
.compose.started { display: flex; flex-wrap: wrap; gap: 18px; align-items: flex-start; }

/* 开始：居中的对话框 */
.chat { width: 100%; max-width: 720px; margin: 0 auto; padding: clamp(24px, 11vh, 120px) 0 24px; display: flex; flex-direction: column; gap: 12px; }
.hello { text-align: center; margin-bottom: 14px; }
.hello p { margin: 0 0 8px; font-size: 13px; color: var(--c-primary); }
.hello h1 { margin: 0; font-size: clamp(24px, 4vw, 32px); font-weight: 600; line-height: 1.35; text-wrap: balance; }

/* 发送后：左侧对话 */
.chat.card { flex: 1 1 360px; min-width: 0; max-width: 420px; margin: 0; padding: 16px; height: calc(100vh - var(--sticky-top) - 20px); min-height: 480px; }
.chat-head { display: flex; align-items: baseline; justify-content: space-between; }
.chat-body { flex: 1; overflow: auto; display: flex; flex-direction: column; gap: 10px; margin: 0 -6px; padding: 0 6px; }
.head-actions { display: flex; gap: 14px; }
.session-title { margin: -6px 0 0; font-size: 12px; color: var(--c-text-4); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

/* 输入框：文字在上，设置与发送在下 */
.composer { border: 1px solid var(--c-border); border-radius: 18px; background: var(--c-surface); box-shadow: var(--shadow-md); transition: border-color var(--dur) ease; }
.composer:focus-within { border-color: var(--c-primary-line); }
.card .composer { border-radius: var(--r-lg); box-shadow: none; }
.composer textarea {
  display: block; width: 100%; resize: none; field-sizing: content; min-height: 84px; max-height: 200px; border: none; outline: none; box-shadow: none; background: transparent;
  padding: 16px 18px 6px; font: inherit; font-size: 15px; line-height: 1.7; color: var(--c-ink);
}
.card .composer textarea { min-height: 62px; padding: 10px 12px 4px; font-size: 14px; }
.composer textarea::placeholder { color: var(--c-text-4); }
.toolbar { display: flex; align-items: flex-end; gap: 10px; padding: 6px 10px 10px 16px; }
.card .toolbar { padding: 4px 8px 8px 12px; }
.settings { flex: 1; min-width: 0; display: flex; flex-wrap: wrap; align-items: center; gap: 4px 16px; font-size: 13px; color: var(--c-text-3); }
.settings label { display: flex; align-items: center; gap: 6px; min-height: 32px; white-space: nowrap; }
.settings .model { min-width: 0; max-width: 100%; }
.settings select, .settings input[type=number] { height: 28px; border: 1px solid transparent; border-radius: var(--r-sm); background: var(--c-paper); color: var(--c-text-2); font: inherit; }
.settings select { min-width: 0; max-width: 220px; padding: 0 6px; text-overflow: ellipsis; }
.settings input[type=number] { width: 58px; padding: 0 4px; text-align: center; }
.settings select:hover:not(:disabled), .settings input[type=number]:hover:not(:disabled) { border-color: var(--c-border-strong); }
.settings .diff input { width: 110px; accent-color: var(--c-primary); }
.settings .diff span { font-size: 12px; }
.go { flex-shrink: 0; width: 36px; height: 36px; display: grid; place-items: center; padding: 0; border: none; border-radius: var(--r-full); background: var(--c-primary); color: #fff; transition: background-color var(--dur-fast) ease, opacity var(--dur-fast) ease; }
.go:hover:not(:disabled) { background: var(--c-primary-dark); }
.go:disabled { opacity: .4; cursor: default; }
.go.stop { background: var(--c-inverse); }
.go svg { width: 20px; height: 20px; }
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
.hint { margin: -2px 0 0; font-size: 12px; line-height: 1.6; color: var(--c-text-4); }
.hello ~ .hint { text-align: center; }
.error { margin: 0; font-size: 13px; color: var(--c-hard); }

.examples { display: flex; flex-wrap: wrap; justify-content: center; gap: 8px; margin-top: 10px; }
.example { border: 1px solid var(--c-border); background: var(--c-surface); color: var(--c-text-2); border-radius: 18px; padding: 7px 14px; font-size: 13px; line-height: 1.55; text-align: left; }
.example:hover { border-color: var(--c-primary-line); color: var(--c-primary); background: var(--c-primary-tint); }
.recent { margin-top: 22px; display: flex; flex-direction: column; }
.recent-head { display: flex; align-items: baseline; justify-content: space-between; padding: 0 10px 6px; font-size: 12px; color: var(--c-text-4); }
.recent-head .btn-link { font-size: 12px; }
.recent-item { display: flex; justify-content: space-between; gap: 12px; align-items: baseline; text-align: left; border: none; border-top: 1px solid var(--c-divider); background: transparent; padding: 10px; font-size: 14px; color: var(--c-text-2); }
.recent-item span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.recent-item small { flex-shrink: 0; color: var(--c-text-4); font-size: 12px; }
.recent-item:hover { color: var(--c-primary); }

/* 组卷记录弹窗 */
.history { display: flex; flex-direction: column; gap: 8px; }
.history-empty { margin: 8px 0; font-size: 13px; line-height: 1.7; color: var(--c-text-3); }
.session { border: 1px solid var(--c-border); border-radius: var(--r-md); background: var(--c-surface); }
.session.current { border-color: var(--c-primary-line); background: var(--c-primary-tint); }
.session-main { width: 100%; display: flex; flex-direction: column; gap: 3px; text-align: left; border: none; background: transparent; padding: 10px 12px 4px; color: var(--c-ink); }
.session-main b { font-size: 14px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.session-main span { font-size: 12px; color: var(--c-text-3); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.session-main small { font-size: 12px; color: var(--c-text-4); }
.session-main:hover b { color: var(--c-primary); }
.session-ops { display: flex; justify-content: flex-end; gap: 14px; padding: 0 12px 8px; }
.session-ops .danger { color: var(--c-danger); }
.msg { max-width: 88%; padding: 8px 12px; border-radius: var(--r-md); font-size: 13px; line-height: 1.65; white-space: pre-wrap; overflow-wrap: anywhere; }
.msg.user { align-self: flex-end; background: var(--c-primary); color: #fff; }
.msg.assistant { align-self: flex-start; background: var(--c-paper); color: var(--c-text-2); }
.msg.pending { color: var(--c-text-4); white-space: normal; }
.steps { margin: 6px 0 0; padding-left: 18px; list-style: decimal; font-size: 12px; line-height: 1.7; color: var(--c-text-4); overflow-wrap: anywhere; }
.steps .latest { color: var(--c-primary); }

/* 右侧试卷 */
.result { flex: 999 1 520px; min-width: 0; padding: 24px 28px; display: flex; flex-direction: column; gap: 16px; }
.empty { min-height: 360px; display: flex; flex-direction: column; align-items: center; justify-content: center; text-align: center; gap: 8px; color: var(--c-text-3); }
.empty p { margin: 0; font-size: 15px; }
.result-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; flex-wrap: wrap; }
.result-head h1 { margin: 0 0 8px; font-size: 22px; }
.result-head .btn { padding: 0 20px; }
.result-head .btn:disabled { opacity: .5; cursor: default; }
.stats { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 16px; font-size: 13px; color: var(--c-text-3); }
.done-steps { font-size: 13px; color: var(--c-text-3); }
.done-steps summary { cursor: pointer; width: fit-content; }
.done-steps summary:hover { color: var(--c-primary); }
.focus { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 13px; }
.focus .label { color: var(--c-text-3); margin-right: 4px; }
.gaps { margin: 0; padding: 10px 14px 10px 30px; background: var(--c-warn-soft); border: 1px solid var(--c-warn-line); border-radius: var(--r-md); font-size: 13px; line-height: 1.7; color: var(--c-warn); }
.sec h2 { margin: 8px 0 10px; font-size: 16px; }
.q { padding: 12px 0; border-top: 1px solid var(--c-divider); display: flex; flex-direction: column; gap: 8px; }
.q-stem { font-size: 15px; line-height: 1.8; }
.no { font-weight: 600; }
.score { color: var(--c-text-3); font-size: 13px; margin-right: 4px; }
.options { gap: 4px 28px; font-size: 15px; line-height: 1.8; padding-left: 1.6em; }
.options b { font-weight: 400; }
.images img { max-width: 280px; max-height: 200px; }
.q-meta { display: flex; flex-wrap: wrap; gap: 4px 12px; font-size: 12px; color: var(--c-text-4); }
.q-meta .swap { margin-left: auto; font-size: 12px; }
.q-meta .swap:disabled { opacity: .5; cursor: default; }
.q-meta .src { max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.easy { color: var(--c-easy); }
.mid { color: var(--c-mid); }
.hard { color: var(--c-hard); }

@media (max-width: 900px) {
  .chat.card { max-width: none; height: auto; min-height: 0; position: static; }
  .chat-body { max-height: 360px; }
}
</style>
