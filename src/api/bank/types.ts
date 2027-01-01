/**
 * 校本题库选题与试卷库接口契约，与后端 server/app/schemas.py 对应。
 */
import type { AgentInfo, AnswerTask, DraftQuestionPatch, KnowledgePointRef, PaperMeta, QuestionSource, QuestionType } from '../parse/types'

/** 已入库的题目 */
export interface BankQuestion {
  ownerId?: string | null
  reviewedBy?: string | null
  reviewedAt?: string | null
  id: string
  type: QuestionType
  /** 原卷分值 */
  score: number
  stem: string
  /** 阅读材料（英语阅读 / 完形填空原文、语文选文等） */
  material?: string | null
  /** 选项，不含「A．」前缀 */
  options: string[]
  answer: string | null
  analysis: string | null
  answerSource: 'paper' | 'ai' | 'manual' | null
  /** AI 生成答案的提示，如「题目含图，AI 未看到图片，答案可能不准确」 */
  answerNote?: string | null
  analysisSource?: 'paper' | 'ai' | 'manual' | null
  /** 最近一次由 Agent 修改的记录（解析时精修或每日巡检） */
  agent?: AgentInfo | null
  /** 最近一次巡检的时间 */
  auditedAt?: string | null
  knowledgePoints: KnowledgePointRef[]
  /** 难度系数 0–1，越高越难 */
  coef: number
  images: string[]
  source: QuestionSource | null
  /** 所属试卷（试卷库中的 id） */
  paperId: string
  createdAt: string
}

/** default 综合（按试卷、题号）/ latest 最新入库 / easy 由易到难 / hard 由难到易 */
export type BankSort = 'default' | 'latest' | 'easy' | 'hard'

export interface BankQuery {
  stage?: string
  subject?: string
  /** 知识点所在的知识树（mock 按路径匹配时需要） */
  treeId?: string
  /** 知识点节点，含所有下级知识点；多个时含任一即可 */
  nodeIds?: string[]
  /** 教材章或节（见 chapters） */
  chapterId?: string
  type?: QuestionType
  diff?: '容易' | '适中' | '较难'
  /** 场景：试卷类型或名称含任一关键词，如 ['期中', '期末'] */
  paperTypes?: string[]
  /** '2026'；'<2024' 表示更早 */
  year?: string
  /** 省级地区，如「北京」 */
  region?: string
  grade?: string
  term?: '上' | '下'
  q?: string
  paperId?: string
  sort?: BankSort
  limit?: number
  offset?: number
}

export interface Page<T> {
  items: T[]
  total: number
}

export interface FacetCount {
  name: string
  count: number
}

/** 试卷库中的一份试卷：同一份原卷入库的题；id 为来源解析任务 id */
export interface PaperSummary {
  id: string
  title: string
  meta: PaperMeta
  fileName: string
  /** 原卷文件类型；PDF 可预览原卷（仅管理员、组长），来源任务缺失时为空 */
  fileType: 'pdf' | 'docx' | 'image' | ''
  /** 已入库题数 */
  questionCount: number
  /** 原卷拆出的题数，部分入库时大于 questionCount */
  sourceQuestionCount: number
  totalScore: number
  typeCounts: Partial<Record<QuestionType, number>>
  /** 按分值加权的平均难度系数 */
  avgCoef: number | null
  /** 最近一次入库时间 */
  updatedAt: string
}

export interface PaperFacets {
  stages: FacetCount[]
  grades: FacetCount[]
  subjects: FacetCount[]
  paperTypes: FacetCount[]
  /** 命题学校 */
  schools: FacetCount[]
}

/** 选题「更多」筛选的可选值 */
export interface QuestionFacets {
  regions: FacetCount[]
  grades: FacetCount[]
  years: FacetCount[]
}

export interface ChapterSection {
  id: string
  name: string
  /** 对应的知识点名称：题目知识点（含各级上级）属于其中之一即归入本节 */
  knowledge: string[]
}

export interface ChapterItem {
  id: string
  name: string
  sections: ChapterSection[]
}

/** 一册教材，如「必修 第一册」 */
export interface TextbookBook {
  id: string
  name: string
  grade: string
  /** 平台标注的「新教材」「旧教材」；新教材目录未上线时为旧教材 */
  edition: string
  chapters: ChapterItem[]
}

/** 教材版本，如「人教A版」；同一学科多个版本时第一个为默认 */
export interface TextbookVersion {
  name: string
  /** 适用地区，如「厦门」 */
  region: string
  books: TextbookBook[]
}

export interface PaperPage extends Page<PaperSummary> {
  /** 各维度在其余筛选条件下的试卷数；没有分类的记为「未分类」 */
  facets: PaperFacets
}

export interface PaperDetail extends PaperSummary {
  /** 按原卷题号排列 */
  questions: BankQuestion[]
}

export interface PaperQuery {
  stage?: string
  grade?: string
  subject?: string
  paperType?: string
  /** 命题学校 */
  school?: string
  /** 试卷分类（同步教学、阶段测试等）：试卷类型或名称含任一关键词 */
  category?: string[]
  q?: string
  limit?: number
  offset?: number
}

/** AI 组卷 */
export interface ComposeMessage {
  role: 'user' | 'assistant'
  content: string
}

export interface ComposeRequest {
  stage: string
  subject: string
  model?: string
  /** 老师当前的设置；对话中要求改变时以返回结果为准 */
  total: number
  difficulty: number
  /** 完整对话，最后一条为本次的要求 */
  messages: ComposeMessage[]
  /** 继续已有的组卷记录；为空时新建 */
  sessionId?: string
}

export interface ComposeModels {
  defaultModel: string | null
  models: string[]
}

export interface ComposeSection {
  type: QuestionType
  score: number
  items: { question: BankQuestion; score: number }[]
}

export interface ComposeResult {
  /** 给老师的组卷说明 */
  reply: string
  title: string
  total: number
  /** 目标平均难度 */
  difficulty: number
  /** 实际平均难度（按分值加权） */
  actualDifficulty: number
  sections: ComposeSection[]
  /** 重点知识点及选入的题数 */
  focus: { name: string; path: string | null; weight: number; count: number }[]
  /** 题库不足等提示 */
  gaps: string[]
  /** 需求是否由大模型理解；否则为按关键词匹配 */
  ai: boolean
  model: string | null
  /** AI 依次做了什么；旧记录没有 */
  steps?: string[]
  /** 保存到的组卷记录 */
  sessionId?: string | null
}

/** 组卷接口逐行返回的消息：若干进度，最后是结果或错误 */
export type ComposeEvent =
  | { type: 'step'; text: string }
  | { type: 'result'; result: ComposeResult }
  | { type: 'error'; message: string }

/** 本人的一条组卷记录 */
export interface ComposeSessionItem {
  id: string
  title: string
  stage: string
  subject: string
  /** 提出要求的次数 */
  turns: number
  questionCount: number
  total: number
  /** 最近一次要求的摘要 */
  preview: string
  createdAt: string
  updatedAt: string
}

export interface ComposeSessionDetail {
  id: string
  title: string
  stage: string
  subject: string
  model: string | null
  total: number
  difficulty: number
  messages: ComposeMessage[]
  /** 题目按当前数据权限重新读取，被删除的题不再显示 */
  result: ComposeResult | null
  createdAt: string
  updatedAt: string
}

/** 题库巡检：每天在大模型空闲时段抽查并修正一部分题 */
export interface AuditStatus {
  enabled: boolean
  /** 每日题数 */
  daily: number
  /** 空闲时段（北京时间，时） */
  startHour: number
  endHour: number
  /** 最近一次巡检，尚未运行过时为 null */
  lastAt: string | null
  scanned: number
  fixed: number
  flagged: number
  failed: number
}

export interface BankApi {
  listQuestions(query: BankQuery): Promise<Page<BankQuestion>>
  /** 选题「更多」筛选的可选值 */
  questionFacets(stage: string, subject: string): Promise<QuestionFacets>
  /** 学段学科的教材版本与章节目录 */
  chapters(stage: string, subject: string): Promise<TextbookVersion[]>
  /** 某册教材各章、节的入库题数，没有题的不返回 */
  chapterCounts(bookId: string): Promise<Record<string, number>>
  /** 知识树各节点（含下级）的入库题数，没有题的节点不返回 */
  knowledgeCounts(treeId: string): Promise<Record<string, number>>
  listPapers(query: PaperQuery): Promise<PaperPage>
  getPaper(paperId: string): Promise<PaperDetail>
  /** 修改已入库的题（仅管理员），同步到原卷草稿题；审核与归属不变 */
  updateQuestion(questionId: string, patch: DraftQuestionPatch): Promise<BankQuestion>
  /** 撤销 Agent 对本题的最近一次修改（仅管理员），之后巡检不再改动本题 */
  restoreQuestion(questionId: string): Promise<BankQuestion>
  /** 题库巡检的设置与最近一次结果（仅管理员、组长） */
  auditStatus(): Promise<AuditStatus>
  /** 修改试卷属性（仅管理员），同步到原卷解析结果与本卷已入库的题；改了学科的题需重新审核 */
  updatePaperMeta(paperId: string, meta: PaperMeta): Promise<PaperDetail>
  /** 移出试卷库：删除该卷已入库的题，原卷草稿题恢复为未保存，可在试卷解析中重新保存 */
  removePaper(paperId: string): Promise<void>
  /** 为本卷已入库、缺少答案的题（或其中指定的题）生成 AI 答案，直接写入题库；生成后需重新审核（仅管理员、组长） */
  generateAnswers(paperId: string, questionIds?: string[]): Promise<AnswerTask>
  /** 本卷最近一次 AI 生成答案任务的进度，没有时为 null */
  answerTask(paperId: string): Promise<AnswerTask | null>
  listComposeModels(): Promise<ComposeModels>
  /** AI 组卷：按学生情况与要求从题库选题并赋分；多轮修改时传入完整对话，只改动要求涉及的部分。
   *  onStep 接收进度；signal 中止时抛出 AbortError */
  compose(req: ComposeRequest, onStep?: (text: string) => void, signal?: AbortSignal): Promise<ComposeResult>
  /** 本人的组卷记录，最近使用的在前 */
  listComposeSessions(stage: string, subject: string): Promise<ComposeSessionItem[]>
  getComposeSession(id: string): Promise<ComposeSessionDetail>
  renameComposeSession(id: string, title: string): Promise<ComposeSessionItem>
  deleteComposeSession(id: string): Promise<void>
}
