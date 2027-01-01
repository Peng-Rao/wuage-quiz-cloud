import type { UsageSummary } from '@/api/parse'

export const PURPOSE_LABELS: Record<string, string> = {
  parse: '版面识别',
  classify: '试卷分类',
  segment: '拆题',
  agent: 'Agent 精修',
  agent_segment: 'Agent 复核拆题',
  agent_check: 'Agent 核对答案',
  audit: '题库巡检',
  audit_check: '巡检核对答案',
  answer: 'AI 解答',
  answer_sheet: '参考答案识别',
  compose: 'AI 组卷',
  knowledge: '知识点标注',
  difficulty: '难度评估',
  similar: '相似题检索',
  embed: '题目向量化',
  probe: '可用性检查',
}

export const SOURCE_LABELS: Record<string, string> = {
  tencent: '腾讯云 TokenHub',
  aliyun: '阿里云百炼',
  openrouter: 'OpenRouter',
  manual: '手动配置',
}

/** 0.1234 → 12.3% */
export function formatPercent(v: number | null | undefined, digits = 1): string {
  return v == null ? '—' : (v * 100).toFixed(digits) + '%'
}

/** 12345 → 1.2 万；小于 1 万原样显示 */
export function formatTokens(n: number): string {
  if (n >= 10000) return (n / 10000).toFixed(n >= 100000 ? 0 : 1) + ' 万'
  return n.toLocaleString('zh-CN')
}

/** 金额较小时保留更多小数，避免显示成 0.00 */
export function formatCost(v: number | null | undefined, currency = '¥'): string {
  if (v == null) return '—'
  const digits = v === 0 ? 2 : v < 0.01 ? 4 : v < 1 ? 3 : 2
  return currency + v.toFixed(digits)
}

export function formatDuration(ms: number): string {
  const s = Math.round(ms / 1000)
  return s >= 60 ? `${Math.floor(s / 60)} 分 ${s % 60} 秒` : `${s} 秒`
}

/** 单价缺失时给出的说明 */
export function pricingNote(u: UsageSummary): string {
  if (u.cost == null) return '未配置单价，仅统计用量'
  if (!u.priced) return `未配置单价：${u.unpricedModels.join('、')}，费用未计入`
  return ''
}
