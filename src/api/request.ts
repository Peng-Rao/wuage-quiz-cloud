/** 后端接口地址前缀；与页面同源部署时留空 */
export const BASE = import.meta.env.VITE_API_BASE ?? ''

/** 发送请求并返回成功的响应；失败时抛出带后端 message 的 Error，登录失效时跳到登录页 */
async function send(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<Response> {
  const res = await fetch(BASE + path, {
    method,
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
    credentials: 'include',
    signal,
  })
  if (!res.ok) {
    const err = await res.json().catch(() => null)
    // 管理后台与题库各自登录：后台接口失效时回到后台登录页
    const isConsole = path.startsWith('/api/admin/')
    const loginPage = isConsole ? '/admin/login' : '/login'
    if (res.status === 401 && !path.startsWith(isConsole ? '/api/admin/auth/' : '/api/auth/') && window.location.pathname !== loginPage) {
      window.location.replace(isConsole ? `${loginPage}?redirect=${encodeURIComponent(window.location.pathname)}` : loginPage)
    }
    throw Object.assign(new Error(err?.message ?? `请求失败（HTTP ${res.status}）`), { status: res.status })
  }
  return res
}

/** JSON 请求；失败时抛出带后端 message 的 Error */
export async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const res = await send(method, path, body)
  if (res.status === 204) return undefined as T
  return res.json() as Promise<T>
}

/** 逐行返回 JSON 的流式请求（NDJSON）：每收到一行调用一次 onLine，空行为心跳；signal 中止时抛出 AbortError */
export async function requestLines<T>(method: string, path: string, body: unknown, onLine: (line: T) => void, signal?: AbortSignal): Promise<void> {
  const res = await send(method, path, body, signal)
  const reader = res.body?.getReader()
  if (!reader) throw new Error('浏览器不支持流式响应，请升级后重试')
  const decoder = new TextDecoder()
  let rest = ''
  const emit = (line: string) => { if (line.trim()) onLine(JSON.parse(line) as T) }
  try {
    for (;;) {
      const { done, value } = await reader.read()
      // 一个数据块可能含多行，也可能在一行甚至一个汉字中间断开
      rest += done ? decoder.decode() : decoder.decode(value, { stream: true })
      const lines = rest.split('\n')
      rest = done ? '' : lines.pop() ?? ''
      lines.forEach(emit)
      if (done) return
    }
  } finally {
    // 出错提前退出时断开连接；已读完时无影响
    void reader.cancel().catch(() => {})
  }
}

/** 由对象生成查询串，跳过空值 */
export function query(params: Record<string, string | number | undefined | null>): string {
  const q = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== '') q.set(k, String(v))
  return q.toString()
}
