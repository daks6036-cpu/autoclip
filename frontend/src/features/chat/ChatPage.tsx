/**
 * AI 助手页面（#/chat）
 *
 * 真实的对话界面：接后端 /api/v1/chat，答案来自设置页里配置的服务商，
 * 支持 SSE 逐字输出、停止生成、重新生成、会话持久化、关联项目上下文。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useNavigate } from 'react-router-dom'
import { Alert, Empty, Popconfirm, Select, Spin, Tooltip, message } from 'antd'
import {
  DeleteOutlined,
  PlusOutlined,
  SendOutlined,
  StopOutlined,
  ReloadOutlined,
  CopyOutlined,
  SettingOutlined,
  RobotOutlined,
} from '@ant-design/icons'
import { t } from '../../i18n'
import Markdown from './Markdown'
import {
  chatApi,
  regenerateMessage,
  streamMessage,
  type ChatMessage,
  type ChatSession,
  type ChatStatus,
} from './chatApi'
import { projectApi } from '../../services/api'
import type { Project } from '../../store/useProjectStore'
import './chat.css'

const SUGGESTIONS = [
  '这个项目里评分最高的三条切片是哪几条？为什么？',
  '把最值得发的一条切片改写成小红书风格的标题和正文',
  '根据现有切片，给我一份本周的发布排期',
  '这批切片有哪些共同问题，下期拍摄要怎么改？',
]

function relativeTime(value?: string | null): string {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  const diff = Date.now() - date.getTime()
  const minutes = Math.round(diff / 60000)
  if (minutes < 1) return t('刚刚')
  if (minutes < 60) return t('{{n}} 分钟前', { n: minutes })
  const hours = Math.round(minutes / 60)
  if (hours < 24) return t('{{n}} 小时前', { n: hours })
  return date.toLocaleDateString()
}

export default function ChatPage() {
  useTranslation()
  const navigate = useNavigate()

  const [status, setStatus] = useState<ChatStatus | null>(null)
  const [statusLoading, setStatusLoading] = useState(true)
  const [sessions, setSessions] = useState<ChatSession[]>([])
  const [activeId, setActiveId] = useState<string | null>(null)
  const [session, setSession] = useState<ChatSession | null>(null)
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [projects, setProjects] = useState<Project[]>([])
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [errorText, setErrorText] = useState('')
  const [sessionLoading, setSessionLoading] = useState(false)
  const [showSettings, setShowSettings] = useState(false)

  const abortRef = useRef<AbortController | null>(null)
  // 新建会话后立刻发消息时，跳过「切换会话」的拉取，避免把刚发的消息冲掉
  const justCreatedRef = useRef<string | null>(null)
  const scrollRef = useRef<HTMLDivElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)

  const activeSession = useMemo(
    () => sessions.find(item => item.id === activeId) || session,
    [sessions, activeId, session],
  )

  const scrollToBottom = useCallback(() => {
    const node = scrollRef.current
    if (node) node.scrollTop = node.scrollHeight
  }, [])

  useEffect(() => {
    scrollToBottom()
  }, [messages, scrollToBottom])

  // 首次加载：服务商状态 + 会话列表 + 项目列表（作为可关联上下文）
  useEffect(() => {
    let alive = true
    void (async () => {
      try {
        const [statusResult, sessionList, projectsResult] = await Promise.allSettled([
          chatApi.status(),
          chatApi.listSessions(),
          projectApi.getProjects(),
        ])
        if (!alive) return
        if (statusResult.status === 'fulfilled') setStatus(statusResult.value)
        else setErrorText(String((statusResult.reason as Error)?.message || statusResult.reason))
        if (sessionList.status === 'fulfilled') {
          setSessions(sessionList.value)
          if (sessionList.value.length) setActiveId(sessionList.value[0].id)
        }
        if (projectsResult.status === 'fulfilled') setProjects(projectsResult.value || [])
      } finally {
        if (alive) setStatusLoading(false)
      }
    })()
    return () => {
      alive = false
      abortRef.current?.abort()
    }
  }, [])

  // 切换会话：拉取完整消息
  useEffect(() => {
    if (!activeId) {
      setSession(null)
      setMessages([])
      return
    }
    if (justCreatedRef.current === activeId) {
      justCreatedRef.current = null
      setSessionLoading(false)
      return
    }
    let alive = true
    setSessionLoading(true)
    void (async () => {
      try {
        const detail = await chatApi.getSession(activeId)
        if (!alive) return
        setSession(detail)
        setMessages(detail.messages || [])
        setErrorText('')
      } catch (error) {
        if (alive) setErrorText(String((error as Error)?.message || error))
      } finally {
        if (alive) setSessionLoading(false)
      }
    })()
    return () => {
      alive = false
    }
  }, [activeId])

  const refreshSessions = useCallback(async () => {
    try {
      const list = await chatApi.listSessions()
      setSessions(list)
      return list
    } catch {
      return sessions
    }
  }, [sessions])

  const createSession = useCallback(async (projectId?: string | null) => {
    const created = await chatApi.createSession({ project_id: projectId ?? null })
    const list = await refreshSessions()
    if (!list.some(item => item.id === created.id)) setSessions(prev => [created, ...prev])
    justCreatedRef.current = created.id
    setActiveId(created.id)
    setSession(created)
    setMessages([])
    return created
  }, [refreshSessions])

  const patchSession = useCallback(async (changes: Partial<{ title: string; project_id: string | null; model: string | null; temperature: number | null; system_prompt: string }>) => {
    if (!activeId) return
    try {
      const updated = await chatApi.updateSession(activeId, changes)
      setSession(updated)
      setSessions(prev => prev.map(item => (item.id === updated.id
        ? { ...item, ...updated, messages: undefined }
        : item)))
    } catch (error) {
      message.error(String((error as Error)?.message || error))
    }
  }, [activeId])

  const appendStreamingAnswer = useCallback((assistantId: string, model: string) => {
    setMessages(prev => [
      ...prev,
      {
        id: assistantId,
        session_id: activeId || '',
        seq: (prev[prev.length - 1]?.seq ?? 0) + 1,
        role: 'assistant',
        content: '',
        model,
        usage: {},
        error: null,
        pending: true,
      } as ChatMessage,
    ])
  }, [activeId])

  const runStream = useCallback(async (starter: (signal: AbortSignal) => Promise<void>) => {
    const controller = new AbortController()
    abortRef.current = controller
    setBusy(true)
    setErrorText('')
    try {
      await starter(controller.signal)
    } catch (error) {
      if ((error as Error)?.name !== 'AbortError') {
        setErrorText(String((error as Error)?.message || error))
      }
    } finally {
      abortRef.current = null
      setBusy(false)
      setMessages(prev => prev.map(item => (item.pending ? { ...item, pending: false } : item)))
      void refreshSessions()
      window.setTimeout(() => textareaRef.current?.focus(), 50)
    }
  }, [refreshSessions])

  const handleEvent = useCallback((assistantRef: { id: string; text: string }) =>
    (event: import('./chatApi').StreamEvent) => {
      if (event.type === 'meta') {
        assistantRef.id = event.data.assistant_message_id
        appendStreamingAnswer(event.data.assistant_message_id, event.data.model)
      } else if (event.type === 'delta') {
        assistantRef.text += event.data.text
        setMessages(prev => prev.map(item => (item.id === assistantRef.id
          ? { ...item, content: item.content + event.data.text }
          : item)))
      } else if (event.type === 'done') {
        setMessages(prev => prev.map(item => (item.id === assistantRef.id
          ? { ...item, content: event.data.content, usage: event.data.usage, pending: false, error: null }
          : item)))
      } else if (event.type === 'error') {
        setErrorText(event.data.message)
        setMessages(prev => prev.map(item => (item.id === assistantRef.id
          ? { ...item, pending: false, error: event.data.message }
          : item)))
      }
    }, [appendStreamingAnswer])

  const send = useCallback(async (text: string) => {
    const content = text.trim()
    if (!content || busy) return
    let targetId = activeId
    if (!targetId) {
      const created = await createSession()
      targetId = created.id
    }
    const userMessage: ChatMessage = {
      id: `local-${Date.now()}`,
      session_id: targetId,
      seq: (messages[messages.length - 1]?.seq ?? 0) + 1,
      role: 'user',
      content,
      usage: {},
      error: null,
    }
    setMessages(prev => [...prev, userMessage])
    setDraft('')
    const assistantRef = { id: '', text: '' }
    await runStream(signal => streamMessage(targetId as string, content, {
      onEvent: handleEvent(assistantRef),
    }, signal))
    // 用服务端返回的真实 id 覆盖本地消息（标题、序号）
    void chatApi.getSession(targetId as string).then(detail => {
      setSession(detail)
      setMessages(detail.messages || [])
    }).catch(() => undefined)
  }, [activeId, busy, createSession, handleEvent, messages, runStream])

  const regenerate = useCallback(async () => {
    if (!activeId || busy) return
    const assistantRef = { id: '', text: '' }
    // 服务端会删掉最后一条回答，界面上同步移除，避免旧回答和新回答同时显示
    setMessages(prev => {
      const next = [...prev]
      while (next.length && next[next.length - 1].role === 'assistant') next.pop()
      return next
    })
    await runStream(signal => regenerateMessage(activeId, {
      onEvent: handleEvent(assistantRef),
    }, signal))
    void chatApi.getSession(activeId).then(detail => {
      setSession(detail)
      setMessages(detail.messages || [])
    }).catch(() => undefined)
  }, [activeId, busy, handleEvent, runStream])

  const stop = useCallback(() => {
    abortRef.current?.abort()
  }, [])

  const removeSession = useCallback(async (id: string) => {
    try {
      await chatApi.deleteSession(id)
      const list = await refreshSessions()
      if (activeId === id) {
        setActiveId(list[0]?.id || null)
        if (!list.length) {
          setMessages([])
          setSession(null)
        }
      }
    } catch (error) {
      message.error(String((error as Error)?.message || error))
    }
  }, [activeId, refreshSessions])

  const copyMessage = useCallback((content: string) => {
    void navigator.clipboard?.writeText(content).then(() => message.success(t('已复制')))
  }, [])

  const configured = status?.configured !== false

  return (
    <div className="ac-chat">
      <aside className="ac-chat-side">
        <button type="button" className="ac-chat-new" onClick={() => void createSession()}>
          <PlusOutlined /> {t('新建对话')}
        </button>
        <div className="ac-chat-session-list">
          {sessions.length === 0 && <div className="ac-chat-side-empty">{t('还没有对话')}</div>}
          {sessions.map(item => (
            <div
              key={item.id}
              className={`ac-chat-session${item.id === activeId ? ' is-active' : ''}`}
              onClick={() => setActiveId(item.id)}
              role="button"
              tabIndex={0}
              onKeyDown={event => { if (event.key === 'Enter') setActiveId(item.id) }}
            >
              <div className="ac-chat-session-main">
                <div className="ac-chat-session-title">{item.title || t('新对话')}</div>
                <div className="ac-chat-session-meta">
                  {item.message_count > 0 ? t('{{n}} 条消息', { n: item.message_count }) : t('空对话')}
                  {item.last_message_at ? ` · ${relativeTime(item.last_message_at)}` : ''}
                </div>
              </div>
              <Popconfirm
                title={t('删除这个对话？')}
                okText={t('删除')}
                cancelText={t('取消')}
                onConfirm={event => { event?.stopPropagation?.(); void removeSession(item.id) }}
                onCancel={event => event?.stopPropagation?.()}
              >
                <button
                  type="button"
                  className="ac-chat-session-del"
                  aria-label={t('删除对话')}
                  onClick={event => event.stopPropagation()}
                >
                  <DeleteOutlined />
                </button>
              </Popconfirm>
            </div>
          ))}
        </div>
      </aside>

      <section className="ac-chat-main">
        <header className="ac-chat-head">
          <div className="ac-chat-head-title">
            <RobotOutlined />
            <span>{t('AI 助手')}</span>
            {statusLoading ? <Spin size="small" /> : status && (
              <span className={`ac-chat-model${configured ? '' : ' is-off'}`}>
                {configured
                  ? `${status.provider || t('服务商')} · ${status.model}${status.streaming ? '' : ` · ${t('整包模式')}`}`
                  : t('未配置服务商')}
              </span>
            )}
          </div>
          <div className="ac-chat-head-actions">
            <Select
              size="small"
              allowClear
              placeholder={t('关联项目（可选）')}
              style={{ minWidth: 200 }}
              value={activeSession?.project_id || undefined}
              loading={statusLoading}
              onChange={value => void patchSession({ project_id: value || null })}
              options={projects.map(project => ({ value: project.id, label: project.name }))}
            />
            <Tooltip title={t('会话设置')}>
              <button
                type="button"
                className={`ac-chat-icon-btn${showSettings ? ' is-on' : ''}`}
                onClick={() => setShowSettings(value => !value)}
                aria-label={t('会话设置')}
              >
                <SettingOutlined />
              </button>
            </Tooltip>
          </div>
        </header>

        {showSettings && activeSession && (
          <div className="ac-chat-settings">
            <label>
              <span>{t('会话标题')}</span>
              <input
                value={activeSession.title}
                onChange={event => {
                  const title = event.target.value
                  setSession(prev => (prev ? { ...prev, title } : prev))
                  setSessions(prev => prev.map(item => (item.id === activeSession.id ? { ...item, title } : item)))
                }}
                onBlur={event => void patchSession({ title: event.target.value.trim() || t('新对话') })}
              />
            </label>
            <label>
              <span>{t('温度')}</span>
              <input
                type="number"
                min={0}
                max={2}
                step={0.1}
                value={activeSession.temperature ?? ''}
                placeholder={t('跟随服务商默认')}
                onChange={event => {
                  const raw = event.target.value
                  const value = raw === '' ? null : Number(raw)
                  setSession(prev => (prev ? { ...prev, temperature: value } : prev))
                }}
                onBlur={() => void patchSession({ temperature: activeSession.temperature ?? null })}
              />
            </label>
            <label className="ac-chat-settings-wide">
              <span>{t('系统提示词（留空使用内置模板 + 项目上下文）')}</span>
              <textarea
                rows={3}
                value={activeSession.system_prompt || ''}
                onChange={event => {
                  const system_prompt = event.target.value
                  setSession(prev => (prev ? { ...prev, system_prompt } : prev))
                }}
                onBlur={() => void patchSession({ system_prompt: activeSession.system_prompt || '' })}
              />
            </label>
          </div>
        )}

        {!configured && !statusLoading && (
          <Alert
            type="warning"
            showIcon
            className="ac-chat-alert"
            message={status?.hint || t('尚未配置可用的 AI 服务商')}
            action={
              <button type="button" className="ac-chat-link-btn" onClick={() => navigate('/settings')}>
                {t('去设置')}
              </button>
            }
          />
        )}
        {errorText && configured && (
          <Alert
            type="error"
            showIcon
            closable
            className="ac-chat-alert"
            message={errorText}
            onClose={() => setErrorText('')}
          />
        )}

        <div className="ac-chat-scroll" ref={scrollRef}>
          {sessionLoading && <div className="ac-chat-center"><Spin /></div>}

          {!sessionLoading && messages.length === 0 && (
            <div className="ac-chat-empty">
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={(
                  <div>
                    <div className="ac-chat-empty-title">{t('问点什么？')}</div>
                    <div className="ac-chat-empty-sub">
                      {t('助手能看到你在 AutoClip 里的项目与切片，答案来自你自己配置的模型。')}
                    </div>
                  </div>
                )}
              />
              <div className="ac-chat-suggestions">
                {SUGGESTIONS.map(text => (
                  <button key={text} type="button" onClick={() => void send(t(text))} disabled={busy}>
                    {t(text)}
                  </button>
                ))}
              </div>
            </div>
          )}

          {messages.map(item => (
            <div key={item.id} className={`ac-chat-msg ac-chat-msg--${item.role}`}>
              <div className="ac-chat-avatar">
                {item.role === 'user' ? t('我') : <RobotOutlined />}
              </div>
              <div className="ac-chat-bubble">
                {item.role === 'assistant'
                  ? <Markdown content={item.content} />
                  : <div className="ac-chat-plain">{item.content}</div>}
                {item.pending && <span className="ac-chat-cursor" aria-hidden />}
                {item.error && (
                  <div className="ac-chat-msg-error">{item.error}</div>
                )}
                {item.role === 'assistant' && !item.pending && (
                  <div className="ac-chat-msg-actions">
                    <Tooltip title={t('复制')}>
                      <button type="button" onClick={() => copyMessage(item.content)} aria-label={t('复制')}>
                        <CopyOutlined />
                      </button>
                    </Tooltip>
                    {item.model && <span className="ac-chat-msg-meta">{item.model}</span>}
                    {typeof item.usage?.elapsed_ms === 'number' && (
                      <span className="ac-chat-msg-meta">
                        {((item.usage.elapsed_ms as number) / 1000).toFixed(1)}s
                      </span>
                    )}
                    {typeof item.usage?.total_tokens === 'number' && (
                      <span className="ac-chat-msg-meta">{String(item.usage.total_tokens)} tokens</span>
                    )}
                  </div>
                )}
              </div>
            </div>
          ))}
        </div>

        <div className="ac-chat-composer">
          <textarea
            ref={textareaRef}
            value={draft}
            rows={2}
            placeholder={t('问关于这个项目、切片、标题或发布计划的问题…（Enter 发送，Shift+Enter 换行）')}
            onChange={event => setDraft(event.target.value)}
            onKeyDown={event => {
              if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
                event.preventDefault()
                void send(draft)
              }
            }}
            disabled={busy}
          />
          <div className="ac-chat-composer-actions">
            {messages.some(item => item.role === 'assistant' && !item.pending) && !busy && (
              <button type="button" className="ac-chat-ghost" onClick={() => void regenerate()}>
                <ReloadOutlined /> {t('重新生成')}
              </button>
            )}
            {busy ? (
              <button type="button" className="ac-chat-send is-stop" onClick={stop}>
                <StopOutlined /> {t('停止')}
              </button>
            ) : (
              <button
                type="button"
                className="ac-chat-send"
                disabled={!draft.trim()}
                onClick={() => void send(draft)}
              >
                <SendOutlined /> {t('发送')}
              </button>
            )}
          </div>
        </div>
      </section>
    </div>
  )
}
