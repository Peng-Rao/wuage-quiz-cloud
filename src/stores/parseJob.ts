import { defineStore } from 'pinia'
import { computed, reactive, ref } from 'vue'
import {
  parseApi,
  type AskDuplicates,
  type CommitResult,
  type DraftQuestion,
  type DraftQuestionPatch,
  type DuplicateUpload,
  type GenerateAnswersOptions,
  type JobListItem,
  type JobStatus,
  type JobUsage,
  type PaperMeta,
  type ParseJob,
  type ParseOptions,
  type RecentUpload,
  type SimilarQuestion,
  type SourceImage,
} from '@/api/parse'

export type ParsePhase = 'idle' | 'uploading' | 'parsing' | 'done' | 'failed'
export type JobFilter = '全部' | '进行中' | '已完成' | '需处理'

const JOB_FILTER_STATUS: Record<JobFilter, JobStatus[] | undefined> = {
  全部: undefined,
  进行中: ['uploading', 'queued', 'running'],
  已完成: ['done'],
  需处理: ['failed', 'cancelled'],
}

/** 试卷解析：上传 → 进度订阅 → 草稿题核对 → 入库 */
export const useParseJobStore = defineStore('parseJob', () => {
  const phase = ref<ParsePhase>('idle')
  const options = reactive<ParseOptions>({ ocr: true, answer: true, dedupe: true, knowledge: true, agent: true })
  const uploadPct = ref(0)
  const job = ref<ParseJob | null>(null)
  const questions = ref<DraftQuestion[]>([])
  const selected = ref(new Set<string>())
  const recent = ref<RecentUpload[]>([])
  const error = ref('')
  /** 正在请求中的题目 id，用于按钮禁用 */
  const busy = ref(new Set<string>())
  const savedCount = ref(0)
  const usage = ref<JobUsage | null>(null)

  // 任务列表（批量后台解析）
  const jobList = ref<JobListItem[]>([])
  const jobsTotal = ref(0)
  const jobsActive = ref(0)
  const jobsLoading = ref(false)
  const jobsPage = ref(1)
  const jobsPageSize = 5
  const jobsFilter = ref<JobFilter>('全部')
  const jobsError = ref('')
  const openingJob = ref<string | null>(null)
  let openSeq = 0
  const batchUploading = ref(false)
  const batchPct = ref(0)
  /** 批量上传后的提示，如「已加入后台队列：3 份试卷」 */
  const notice = ref('')

  let unsubscribe: (() => void) | null = null
  let answerTimer: ReturnType<typeof setTimeout> | null = null
  let jobsTimer: ReturnType<typeof setTimeout> | null = null
  let watchingJobs = false
  let jobsRequest: Promise<void> | null = null
  let pollSeq = 0

  /** 自动入库后仍留作草稿的题：不完整、缺少答案或疑似重复 */
  const pendingCount = computed(() => {
    const n = questions.value.filter((q) => q.status !== 'saved').length
    return n < questions.value.length ? n : 0
  })
  const selectedCount = computed(() => questions.value.filter((q) => selected.value.has(q.id)).length)
  const allSelected = computed(() => !!questions.value.length && selectedCount.value === questions.value.length)
  const missingAnswerCount = computed(() => questions.value.filter((q) => !q.answer).length)
  const missingKnowledgeCount = computed(() => questions.value.filter((q) => !q.knowledgePoints.length).length)
  const knowledgeRunning = computed(() => job.value?.stages.find((s) => s.stage === 'knowledge')?.status === 'running')
  let knowledgeTimer: ReturnType<typeof setTimeout> | null = null
  const answerTask = computed(() => job.value?.answerTask ?? null)
  const answering = computed(() => !!answerTask.value && ['queued', 'running'].includes(answerTask.value.status))
  /** 本次任务中尚未拿到答案的题 */
  const isAnswering = (q: DraftQuestion) => answering.value && !q.answer && !!answerTask.value?.questionIds.includes(q.id)

  /** 上传进度占总进度的前 10%，解析进度占后 90% */
  const overallPct = computed(() => {
    if (phase.value === 'uploading') return Math.round(uploadPct.value * 0.1)
    if (!job.value) return 0
    return Math.round(10 + job.value.progress * 0.9)
  })

  async function loadRecent() {
    recent.value = await parseApi.listRecent().catch(() => [])
  }

  async function loadUsage() {
    if (!job.value) return
    usage.value = await parseApi.getUsage(job.value.id).catch(() => null)
  }

  // ---------- 任务列表 ----------

  function refreshJobs(): Promise<void> {
    if (jobsRequest) return jobsRequest
    if (jobsTimer) clearTimeout(jobsTimer)
    jobsTimer = null
    jobsLoading.value = true
    jobsError.value = ''
    jobsRequest = Promise.resolve().then(async () => {
      // 查询变化时丢弃旧响应，在同一轮请求中加载新页，避免轮询覆盖翻页结果。
      while (true) {
        const requestedPage = jobsPage.value
        const requestedFilter = jobsFilter.value
        try {
          const page = await parseApi.listJobs({
            limit: jobsPageSize,
            offset: (requestedPage - 1) * jobsPageSize,
            status: JOB_FILTER_STATUS[requestedFilter],
          })
          if (requestedPage !== jobsPage.value || requestedFilter !== jobsFilter.value) continue
          jobsTotal.value = page.total
          jobsActive.value = page.active
          const lastPage = Math.max(1, Math.ceil(page.total / jobsPageSize))
          if (requestedPage > lastPage) {
            jobsPage.value = lastPage
            continue
          }
          jobList.value = page.items
        } catch {
          if (requestedPage !== jobsPage.value || requestedFilter !== jobsFilter.value) continue
          jobsError.value = '任务列表加载失败，请重试'
        }
        break
      }
    }).finally(() => {
      jobsLoading.value = false
      jobsRequest = null
      scheduleJobs()
    })
    return jobsRequest
  }

  function setJobsPage(page: number) {
    const lastPage = Math.max(1, Math.ceil(jobsTotal.value / jobsPageSize))
    const next = Math.max(1, Math.min(lastPage, page))
    if (next === jobsPage.value) return
    jobsPage.value = next
    jobList.value = []
    return refreshJobs()
  }

  function setJobsFilter(filter: JobFilter) {
    if (filter === jobsFilter.value) return
    jobsFilter.value = filter
    jobsPage.value = 1
    jobList.value = []
    return refreshJobs()
  }

  /** 有排队或解析中的任务时，每 2 秒刷新列表 */
  function scheduleJobs() {
    if (jobsTimer) clearTimeout(jobsTimer)
    jobsTimer = null
    if (watchingJobs && jobsActive.value > 0) jobsTimer = setTimeout(refreshJobs, 2000)
  }

  /** 页面挂载时开启列表轮询，离开时关闭 */
  function watchJobs(on: boolean) {
    watchingJobs = on
    if (on) {
      refreshJobs()
    } else {
      openSeq++
      openingJob.value = null
      stop()
      scheduleJobs()
    }
  }

  /** 多份 PDF / Word：批量后台解析；其余（单份、或同一份试卷的多张图片）：单份解析 */
  const isBatch = (files: File[]) => files.length > 1 && files.every((f) => !/\.(png|jpe?g)$/i.test(f.name))

  // 上传的试卷与已有试卷重复：弹窗询问，用户选择后继续
  const duplicates = ref<{ items: DuplicateUpload[]; total: number } | null>(null)
  let answerAsk: ((choice: 'skip' | 'all' | null) => void) | undefined

  const askDuplicates: AskDuplicates = (items, total) => new Promise((resolve) => {
    answerAsk = resolve
    duplicates.value = { items, total }
  })

  function answerDuplicates(choice: 'skip' | 'all' | null) {
    duplicates.value = null
    answerAsk?.(choice)
    answerAsk = undefined
  }

  async function startBatch(files: File[]) {
    error.value = ''
    notice.value = ''
    batchUploading.value = true
    batchPct.value = 0
    try {
      const batch = await parseApi.createBatch(files.map((f) => [f]), { ...options }, (p) => (batchPct.value = p), askDuplicates)
      if (!batch) return
      const skipped = files.length - batch.total
      notice.value = `已加入后台队列：${batch.total} 份试卷${skipped ? `，跳过重复 ${skipped} 份` : ''}，可以继续上传或点击列表查看`
    } catch (e) {
      error.value = (e as Error).message
    } finally {
      batchUploading.value = false
      refreshJobs()
    }
  }

  /** 打开任意任务：已完成进入核对，未完成查看进度 */
  async function openJob(jobId: string) {
    reset()
    const seq = openSeq
    openingJob.value = jobId
    try {
      const next = await parseApi.getJob(jobId)
      if (seq !== openSeq) return
      if (next.status === 'done') {
        const list = await parseApi.listQuestions(jobId)
        if (seq !== openSeq) return
        job.value = next
        applyQuestions(list)
        selected.value = new Set(questions.value.filter((q) => q.status !== 'saved').map((q) => q.id))
        phase.value = 'done'
        loadUsage()
        if (next.answerTask && ['queued', 'running'].includes(next.answerTask.status)) {
          pollAnswers(next.answerTask.done + next.answerTask.failed)
        }
        if (knowledgeRunning.value) pollKnowledge()
      } else {
        job.value = next
        if (next.status === 'failed' || next.status === 'cancelled') {
          phase.value = 'failed'
          error.value = next.error ?? ''
        } else {
          phase.value = 'parsing'
          unsubscribe = parseApi.subscribe(jobId, onJobEvent)
        }
      }
    } catch (e) {
      if (seq === openSeq) error.value = (e as Error).message
    } finally {
      if (seq === openSeq) openingJob.value = null
    }
  }

  /** 回到上传页：只停止本页订阅，任务在后台继续 */
  function backToList() {
    reset()
    refreshJobs()
  }

  async function retryJob(jobId: string) {
    await withBusy('job:' + jobId, () => parseApi.retryJob(jobId))
    if (job.value?.id === jobId) await openJob(jobId)
    refreshJobs()
  }

  async function cancelJob(jobId: string) {
    await withBusy('job:' + jobId, () => parseApi.cancelJob(jobId))
    refreshJobs()
  }

  /** 设为评测样本（已是样本时用当前核对结果覆盖） */
  async function markEvalSample() {
    if (!job.value) return
    await withBusy('eval', async () => {
      const sample = await parseApi.markEvalSample(job.value!.id)
      job.value = { ...job.value!, evalSampleId: sample.id }
      notice.value = `已保存为评测样本（${sample.questionCount} 题），可在「解析评测」中运行`
    })
  }

  const getSimilar = (id: string): Promise<SimilarQuestion[] | undefined> =>
    withBusy('similar:' + id, () => parseApi.getSimilar(id, { limit: 8, scope: 'all' }))

  async function start(files: File[]) {
    if (batchUploading.value || openingJob.value || phase.value === 'uploading') return
    if (isBatch(files)) return startBatch(files)
    reset()
    phase.value = 'uploading'
    let created: ParseJob | null
    try {
      created = await parseApi.createJob(files, { ...options }, (p) => (uploadPct.value = p), askDuplicates)
    } catch (e) {
      phase.value = 'idle'
      error.value = (e as Error).message
      return
    }
    if (!created) { // 与已有试卷重复，用户取消了本次上传
      phase.value = 'idle'
      return
    }
    job.value = created
    phase.value = 'parsing'
    if (watchingJobs) unsubscribe = parseApi.subscribe(created.id, onJobEvent)
  }

  async function onJobEvent(next: ParseJob) {
    if (job.value?.id !== next.id) return
    const seq = openSeq
    job.value = next
    if (next.status === 'failed' || next.status === 'cancelled') {
      stop()
      loadUsage()
      phase.value = 'failed'
      error.value = next.error ?? '解析失败，请稍后重试'
    } else if (next.status === 'done' && phase.value === 'parsing') {
      stop()
      let list: DraftQuestion[]
      try {
        list = await parseApi.listQuestions(next.id)
      } catch (e) {
        if (seq === openSeq) {
          error.value = (e as Error).message
          phase.value = 'failed'
        }
        return
      }
      if (seq !== openSeq) return
      applyQuestions(list)
      selected.value = new Set(questions.value.map((q) => q.id))
      phase.value = 'done'
      loadUsage()
      loadRecent()
      refreshJobs()
    }
  }

  function stop() {
    pollSeq++
    unsubscribe?.()
    unsubscribe = null
    if (answerTimer) clearTimeout(answerTimer)
    answerTimer = null
    if (knowledgeTimer) clearTimeout(knowledgeTimer)
    knowledgeTimer = null
  }

  /** AI 补标知识点：后台执行，轮询 knowledge 阶段直到结束后刷新题目 */
  async function tagKnowledge() {
    if (!job.value) return
    const jobId = job.value.id, seq = pollSeq
    await withBusy('knowledge', async () => {
      const next = await parseApi.tagKnowledge(jobId)
      if (seq !== pollSeq || job.value?.id !== jobId) return
      job.value = next
      pollKnowledge()
    })
  }

  function pollKnowledge() {
    if (knowledgeTimer) clearTimeout(knowledgeTimer)
    const seq = pollSeq, jobId = job.value?.id
    if (!jobId) return
    knowledgeTimer = setTimeout(async () => {
      knowledgeTimer = null
      if (seq !== pollSeq || job.value?.id !== jobId) return
      const next = await parseApi.getJob(jobId).catch(() => null)
      if (seq !== pollSeq || job.value?.id !== jobId) return
      if (!next) return pollKnowledge()
      job.value = next
      if (knowledgeRunning.value) return pollKnowledge()
      let list: DraftQuestion[]
      try {
        list = await parseApi.listQuestions(jobId)
      } catch {
        if (seq === pollSeq && job.value?.id === jobId) pollKnowledge()
        return
      }
      if (seq !== pollSeq || job.value?.id !== jobId) return
      applyQuestions(list)
      const st = next.stages.find((s) => s.stage === 'knowledge')
      if (st?.status === 'failed') error.value = st.note ?? '知识点标注失败'
      loadUsage()
    }, 1500)
  }

  /** 发起 AI 生成答案；默认补全所有缺答案的题 */
  async function generateAnswers(opts: GenerateAnswersOptions = {}) {
    if (!job.value) return
    const jobId = job.value.id, seq = pollSeq
    error.value = ''
    const key = opts.questionIds?.length === 1 ? opts.questionIds[0] : 'answers'
    await withBusy(key, async () => {
      const task = await parseApi.generateAnswers(jobId, opts)
      if (seq !== pollSeq || job.value?.id !== jobId) return
      job.value = { ...job.value!, answerTask: task }
      pollAnswers(task.done + task.failed)
    })
  }

  /** 轮询生成进度：每有题目完成就刷新题目列表，答案逐题出现 */
  function pollAnswers(lastFinished: number) {
    if (answerTimer) clearTimeout(answerTimer)
    const seq = pollSeq, jobId = job.value?.id
    if (!jobId) return
    answerTimer = setTimeout(async () => {
      answerTimer = null
      if (seq !== pollSeq || job.value?.id !== jobId) return
      let next: ParseJob
      try {
        next = await parseApi.getJob(jobId)
      } catch {
        if (seq === pollSeq && job.value?.id === jobId) pollAnswers(lastFinished)
        return
      }
      if (seq !== pollSeq || job.value?.id !== jobId) return
      job.value = next
      const task = next.answerTask
      const finished = task ? task.done + task.failed : 0
      const running = !!task && ['queued', 'running'].includes(task.status)
      if (finished !== lastFinished || !running) {
        let list: DraftQuestion[]
        try {
          list = await parseApi.listQuestions(jobId)
        } catch {
          if (seq === pollSeq && job.value?.id === jobId) pollAnswers(lastFinished)
          return
        }
        if (seq !== pollSeq || job.value?.id !== jobId) return
        applyQuestions(list)
      }
      if (running) pollAnswers(finished)
      else {
        if (task?.status === 'failed' || task?.error) error.value = task.error ?? 'AI 生成答案失败'
        loadUsage()
      }
    }, 1500)
  }

  /** 合并 / 拆分后 id 会变化，保持原有选中状态，新产生的题默认选中 */
  function applyQuestions(list: DraftQuestion[]) {
    const prev = new Set(questions.value.map((q) => q.id))
    const sel = new Set<string>()
    for (const q of list) if (!prev.has(q.id) || selected.value.has(q.id)) sel.add(q.id)
    questions.value = list
    selected.value = sel
  }

  async function withBusy<T>(id: string, fn: () => Promise<T>): Promise<T | undefined> {
    busy.value = new Set(busy.value).add(id)
    error.value = ''
    try {
      return await fn()
    } catch (e) {
      error.value = (e as Error).message
    } finally {
      const next = new Set(busy.value)
      next.delete(id)
      busy.value = next
    }
  }

  function updateQuestion(id: string, patch: DraftQuestionPatch) {
    return withBusy(id, async () => {
      const q = await parseApi.updateQuestion(id, patch)
      questions.value = questions.value.map((x) => (x.id === id ? q : x))
      return q
    })
  }

  function restoreQuestion(id: string) {
    return withBusy(id, async () => {
      const q = await parseApi.restoreQuestion(id)
      questions.value = questions.value.map((x) => (x.id === id ? q : x))
      return q
    })
  }

  const mergeWithPrevious = (id: string) =>
    withBusy(id, async () => applyQuestions(await parseApi.mergeWithPrevious(id)))

  const splitSubQuestions = (id: string) =>
    withBusy(id, async () => applyQuestions(await parseApi.splitSubQuestions(id)))

  const getSource = (id: string): Promise<SourceImage[] | undefined> =>
    withBusy(id, () => parseApi.getSource(id))

  async function updateMeta(meta: PaperMeta) {
    if (!job.value) return
    job.value = { ...job.value, meta: await parseApi.updateMeta(job.value.id, meta) }
    // 出处由分类信息拼出，修改后刷新
    applyQuestions(await parseApi.listQuestions(job.value.id))
  }

  function toggleSelect(id: string) {
    const next = new Set(selected.value)
    if (next.has(id)) next.delete(id)
    else next.add(id)
    selected.value = next
  }

  function toggleAll() {
    selected.value = allSelected.value ? new Set() : new Set(questions.value.map((q) => q.id))
  }

  /** 最近一次保存的结果：跳过的重复题、已在试卷库中的同一份试卷 */
  const commitResult = ref<CommitResult | null>(null)

  /** 保存到校本题库。默认跳过与题库重复的题，整份试卷已入库时不保存；force 时全部保存（only 指定题目） */
  async function commit(force = false, only?: string[]) {
    if (!job.value) return
    const ids = only ?? questions.value.filter((q) => selected.value.has(q.id)).map((q) => q.id)
    if (!ids.length) return
    await withBusy('commit', async () => {
      const res = await parseApi.commit(job.value!.id, ids, force)
      const saved = new Set(res.savedIds)
      questions.value = questions.value.map((q) => (saved.has(q.id) ? { ...q, status: 'saved' } : q))
      // 强制保存跳过的题后，不再提示这些题
      const prevSkipped = force ? (commitResult.value?.skipped ?? []).filter((x) => !saved.has(x.questionId)) : []
      commitResult.value = { ...res, skipped: [...prevSkipped, ...res.skipped] }
      if (res.savedCount) savedCount.value = questions.value.filter((q) => q.status === 'saved').length
      if (res.savedCount) loadRecent()
    })
  }

  function reset() {
    openSeq++
    openingJob.value = null
    stop()
    phase.value = 'idle'
    uploadPct.value = 0
    job.value = null
    questions.value = []
    selected.value = new Set()
    error.value = ''
    savedCount.value = 0
    commitResult.value = null
    usage.value = null
  }

  return {
    phase, options, uploadPct, overallPct, job, questions, selected, recent, error, busy, savedCount, commitResult,
    usage, loadUsage,
    jobList, jobsTotal, jobsActive, jobsLoading, jobsPage, jobsPageSize, jobsFilter, jobsError,
    openingJob, batchUploading, batchPct, notice, duplicates, answerDuplicates,
    refreshJobs, setJobsPage, setJobsFilter, watchJobs, openJob, backToList, retryJob, cancelJob, getSimilar, markEvalSample,
    missingAnswerCount, answerTask, answering, isAnswering, generateAnswers,
    missingKnowledgeCount, knowledgeRunning, tagKnowledge,
    pendingCount, selectedCount, allSelected,
    loadRecent, start, stop, updateQuestion, restoreQuestion, mergeWithPrevious, splitSubQuestions, getSource, updateMeta,
    toggleSelect, toggleAll, commit, reset,
  }
})
