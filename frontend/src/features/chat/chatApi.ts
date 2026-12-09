/**
 * AI 助手 API 客户端。
 *
 * 普通 CRUD 走项目统一的 axios 实例（自动带重试、错误归一化）；
 * 发消息走 fetch，因为需要读 SSE 增量（axios 在浏览器里拿不到流式 body）。
 */
import api from '../../services/api'
import { apiConfigManager } from '../../utils/apiConfig'

export interface ChatStatus {
  configured: boolean
  streaming: boolean
  provider: string
  provider_id?: string
  model: string
  base_url?: string
  init_error_type?: string | null
  hint?: string
}

export interface ChatMessage {
  id: string
  session_id: string
  seq: number
  role: 'user' | 'assistant' | 'system'
  content: string
  model?: string | null
  usage?: Record<string, unknown>
  error?: string | null
  created_at?: string | null
  /** 仅前端使用：正在流式输出 */
  pending?: boolean
}

export interface ChatSession {
  id: string
  title: string
  project_id?: string | null
  system_prompt?: string
  model?: string | null
  temperature?: number | null
  message_count: number
  last_message_at?: string | null
  created_at?: string | null
  updated_at?: string | null
  messages?: ChatMessage[]
}

export interface SessionCreatePayload {
  title?: string
  project_id?: string | null
  system_prompt?: string
  model?: string | null
  temperature?: number | null
}

export type StreamEvent =
  | { type: 'meta'; data: { session_id: string; user_message_id: string; assistant_message_id: string; model: string; provider: string; streaming: boolean } }
  | { type: 'delta'; data: { text: string } }
  | { type: 'done'; data: { message_id: string; content: string; model: string; usage: Record<string, unknown>; finish_reason?: string | null } }
  | { type: 'error'; data: { code: string; message: string } }

const base = () => apiConfigManager.getBaseUrl().replace(/\/$/, '')

export const chatApi = {
  status: (): Promise<ChatStatus> => api.get('/chat/status'),

  listSessions: async (): Promise<ChatSession[]> => {
    const data = await api.get('/chat/sessions', { params: { limit: 100 } })
    return (data as unknown as { sessions: ChatSession[] })?.sessions || []
  },

  createSession: (payload: SessionCreatePayload = {}): Promise<ChatSession> =>
    api.post('/chat/sessions', payload),

  getSession: (id: string): Promise<ChatSession> => api.get(`/chat/sessions/${id}`),

  updateSession: (id: string, payload: Partial<SessionCreatePayload>): Promise<ChatSession> =>
    api.patch(`/chat/sessions/${id}`, payload),

  deleteSession: (id: string): Promise<void> => api.delete(`/chat/sessions/${id}`),
}

/** 逐条解析 SSE；返回一个异步生成器，调用方用 for await 消费。 */
async function* readSse(response: Response, signal: AbortSignal): AsyncGenerator<StreamEvent> {
  const reader = response.body?.getReader()
  if (!reader) throw new Error('当前浏览器不支持流式响应')
  const decoder = new TextDecoder('utf-8')
  let buffer = ''

  try {
    while (!signal.aborted) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      let boundary = buffer.indexOf('\n\n')
      while (boundary >= 0) {
        const raw = buffer.slice(0, boundary)
        buffer = buffer.slice(boundary + 2)
        const parsed = parseEvent(raw)
        if (parsed) yield parsed
        boundary = buffer.indexOf('\n\n')
      }
    }
    const tail = parseEvent(buffer.trim())
    if (tail) yield tail
  } finally {
    try {
      await reader.cancel()
    } catch {
      /* 已取消 */
    }
  }
}

function parseEvent(raw: string): StreamEvent | null {
  if (!raw.trim()) return null
  let name = 'message'
  const dataLines: string[] = []
  for (const line of raw.split('\n')) {
    if (line.startsWith('event:')) name = line.slice(6).trim()
    else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim())
  }
  if (!dataLines.length) return null
  try {
    const data = JSON.parse(dataLines.join('\n'))
    if (name === 'meta' || name === 'delta' || name === 'done' || name === 'error') {
      return { type: name, data } as StreamEvent
    }
  } catch {
    /* 上游心跳或半截 JSON：忽略 */
  }
  return null
}

export interface StreamHandlers {
  onEvent: (event: StreamEvent) => void
}

export async function streamMessage(
  sessionId: string,
  content: string,
  { onEvent }: StreamHandlers,
  signal: AbortSignal,
): Promise<void> {
  const response = await fetch(`${base()}/chat/sessions/${sessionId}/messages`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify({ content, stream: true }),
    signal,
  })
  if (!response.ok) {
    const detail = await response.text().catch(() => '')
    throw new Error(detail || `请求失败（HTTP ${response.status}）`)
  }
  for await (const event of readSse(response, signal)) onEvent(event)
}

export async function regenerateMessage(
  sessionId: string,
  { onEvent }: StreamHandlers,
  signal: AbortSignal,
): Promise<void> {
  const response = await fetch(`${base()}/chat/sessions/${sessionId}/regenerate?stream=true`, {
    method: 'POST',
    headers: { Accept: 'text/event-stream' },
    signal,
  })
  if (!response.ok) {
    const detail = await response.text().catch(() => '')
    throw new Error(detail || `请求失败（HTTP ${response.status}）`)
  }
  for await (const event of readSse(response, signal)) onEvent(event)
}
