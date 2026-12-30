import { query, request } from './request'

export interface AiStatus {
  available: boolean
  /** 不可用时给老师看的说明 */
  message: string | null
}

/** 大模型是否可用（额度、Key）；model 为空时查询默认模型 */
export const aiApi = {
  status: (model?: string) => request<AiStatus>('GET', `/api/ai-status?${query({ model })}`),
}
