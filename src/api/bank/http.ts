import { query, request, requestLines } from '../request'
import type { AnswerTask } from '../parse/types'
import type {
  AuditStatus, BankApi, BankQuestion, ComposeEvent, ComposeModels, ComposeResult, ComposeSessionDetail, ComposeSessionItem, Page, PaperDetail, PaperPage, QuestionFacets, TextbookVersion,
} from './types'

export const httpBankApi: BankApi = {
  listQuestions: (p) => request<Page<BankQuestion>>('GET', `/api/bank/questions?${query({
    stage: p.stage, subject: p.subject, nodeId: p.nodeIds?.join(','), chapterId: p.chapterId, type: p.type, diff: p.diff,
    paperType: p.paperTypes?.join(','), year: p.year, region: p.region, grade: p.grade, term: p.term, q: p.q,
    paperId: p.paperId, sort: p.sort, limit: p.limit, offset: p.offset,
  })}`),
  questionFacets: (stage, subject) => request<QuestionFacets>('GET', `/api/bank/facets?${query({ stage, subject })}`),
  chapters: (stage, subject) => request<TextbookVersion[]>('GET', `/api/chapters?${query({ stage, subject })}`),
  chapterCounts: (bookId) => request<Record<string, number>>('GET', `/api/bank/chapter-counts?${query({ bookId })}`),
  knowledgeCounts: (treeId) => request<Record<string, number>>('GET', `/api/bank/knowledge-counts?${query({ treeId })}`),
  listPapers: (p) => request<PaperPage>('GET', `/api/papers?${query({
    stage: p.stage, grade: p.grade, subject: p.subject, paperType: p.paperType, school: p.school,
    category: p.category?.join(','), q: p.q, limit: p.limit, offset: p.offset,
  })}`),
  getPaper: (id) => request<PaperDetail>('GET', `/api/papers/${encodeURIComponent(id)}`),
  updateQuestion: (id, patch) => request<BankQuestion>('PATCH', `/api/bank/questions/${encodeURIComponent(id)}`, patch),
  restoreQuestion: (id) => request<BankQuestion>('POST', `/api/bank/questions/${encodeURIComponent(id)}/restore`),
  auditStatus: () => request<AuditStatus>('GET', '/api/bank/audit'),
  updatePaperMeta: (id, meta) => request<PaperDetail>('PUT', `/api/papers/${encodeURIComponent(id)}/meta`, meta),
  removePaper: (id) => request<void>('DELETE', `/api/papers/${encodeURIComponent(id)}`),
  generateAnswers: (id, questionIds) =>
    request<AnswerTask>('POST', `/api/papers/${encodeURIComponent(id)}/generate-answers`, { questionIds }),
  answerTask: (id) => request<AnswerTask | null>('GET', `/api/papers/${encodeURIComponent(id)}/answer-task`),
  listComposeModels: () => request<ComposeModels>('GET', '/api/compose/models'),
  compose: async (req, onStep, signal) => {
    let result: ComposeResult | undefined
    await requestLines<ComposeEvent>('POST', '/api/compose/stream', req, (e) => {
      if (e.type === 'step') onStep?.(e.text)
      else if (e.type === 'error') throw new Error(e.message)
      else if (e.type === 'result') result = e.result
    }, signal)
    if (!result) throw new Error('组卷中断，没有收到结果，请重试')
    return result
  },
  listComposeSessions: (stage, subject) =>
    request<ComposeSessionItem[]>('GET', `/api/compose/sessions?${query({ stage, subject })}`),
  getComposeSession: (id) => request<ComposeSessionDetail>('GET', `/api/compose/sessions/${encodeURIComponent(id)}`),
  renameComposeSession: (id, title) =>
    request<ComposeSessionItem>('PATCH', `/api/compose/sessions/${encodeURIComponent(id)}`, { title }),
  deleteComposeSession: (id) => request<void>('DELETE', `/api/compose/sessions/${encodeURIComponent(id)}`),
}
