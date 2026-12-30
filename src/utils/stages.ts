import type { JobStatus, ParseStage } from '@/api/parse'

export const STAGE_LABELS: Record<ParseStage, string> = {
  ocr: '版面识别与文字提取（OCR）',
  classify: '试卷分类：学段 / 学科 / 类型',
  segment: '题目切分与题型判断',
  knowledge: '知识点标注',
  difficulty: '难度评估',
  dedupe: '题库查重',
}

/** 任务列表中的简短阶段名 */
export const STAGE_SHORT: Record<ParseStage, string> = {
  ocr: '版面识别', classify: '试卷分类', segment: '拆题', knowledge: '知识点', difficulty: '难度评估', dedupe: '查重',
}

export const STATUS_LABELS: Record<JobStatus, string> = {
  uploading: '上传中', queued: '排队中', running: '解析中', done: '已完成', failed: '失败', cancelled: '已取消',
}

/** 因 AI 不可用而未完成解析的试卷，错误说明以此开头（与服务端 ai_status.UNFINISHED 一致） */
const UNFINISHED = '未完成：'

export function isUnfinished(j: { status: string; error: string | null }): boolean {
  return j.status === 'failed' && !!j.error?.startsWith(UNFINISHED)
}

export function statusLabel(j: { status: JobStatus; error: string | null }): string {
  return isUnfinished(j) ? '未完成' : STATUS_LABELS[j.status]
}

/** 失败原因；状态已显示「未完成」时去掉重复的前缀 */
export function failureText(error: string | null): string {
  return (error ?? '').replace(UNFINISHED, '') || '解析失败'
}
