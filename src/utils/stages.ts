import type { JobStatus, ParseStage } from '@/api/parse'

export const STAGE_LABELS: Record<ParseStage, string> = {
  ocr: '版面识别与文字提取（OCR）',
  classify: '试卷分类：学段 / 学科 / 类型',
  segment: '题目切分与题型判断',
  agent: 'Agent 精修：排版、核对答案、讲解',
  knowledge: '知识点标注',
  difficulty: '难度评估',
  dedupe: '题库查重',
}

/** 任务列表中的简短阶段名 */
export const STAGE_SHORT: Record<ParseStage, string> = {
  ocr: '版面识别', classify: '试卷分类', segment: '拆题', agent: 'Agent 精修', knowledge: '知识点', difficulty: '难度评估', dedupe: '查重',
}

export const STATUS_LABELS: Record<JobStatus, string> = {
  uploading: '上传中', queued: '排队中', running: '解析中', done: '已完成', failed: '失败', cancelled: '已取消',
}

/** 错误说明以这些前缀开头的失败任务另有状态名：
 *  因 AI 不可用而未完成（服务端 ai_status.UNFINISHED）、与另一份内容相同而不再解析（services.DUPLICATE） */
const SPECIAL: [prefix: string, label: string][] = [['未完成：', '未完成'], ['重复上传：', '重复']]

export function specialStatus(j: { status: string; error: string | null }): string | undefined {
  return j.status === 'failed' ? SPECIAL.find(([prefix]) => j.error?.startsWith(prefix))?.[1] : undefined
}

export function statusLabel(j: { status: JobStatus; error: string | null }): string {
  return specialStatus(j) ?? STATUS_LABELS[j.status]
}

/** 失败原因；状态已显示「未完成」「重复」时去掉前缀 */
export function failureText(error: string | null): string {
  const prefix = SPECIAL.find(([p]) => error?.startsWith(p))?.[0] ?? ''
  return (error ?? '').slice(prefix.length) || '解析失败'
}
