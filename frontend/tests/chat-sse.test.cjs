// AI 助手前端：SSE 解析 + Markdown 渲染。
// 这两块是对话页唯一自己实现的协议/渲染逻辑，后端测试覆盖不到。
const { test } = require('node:test')
const assert = require('node:assert/strict')
const { loadTs } = require('./load-ts.cjs')

const CHAT_DIR = require('node:path').join(__dirname, '../src/features/chat')

function loadChatApi(fetchImpl) {
  // chatApi 只在 CRUD 时用 axios 实例；流式走 fetch，所以这里给最小 mock。
  return loadTs('chatApi.ts', {
    '../../services/api': { default: { get: async () => ({}), post: async () => ({}), patch: async () => ({}), delete: async () => ({}) } },
    '../../utils/apiConfig': { apiConfigManager: { getBaseUrl: () => 'http://backend.test/api/v1' } },
    __globals: {
      fetch: fetchImpl,
      TextDecoder,
      console,
      setTimeout,
      clearTimeout,
    },
  }, CHAT_DIR)
}

function sseResponse(chunks, status = 200, body = '') {
  const encoder = new TextEncoder()
  const queue = chunks.map(chunk => encoder.encode(chunk))
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => body,
    body: {
      getReader: () => ({
        read: async () => (queue.length ? { value: queue.shift(), done: false } : { value: undefined, done: true }),
        cancel: async () => {},
      }),
    },
  }
}

test('streamMessage parses SSE split across chunk boundaries', async () => {
  const requests = []
  const chunks = [
    'event: meta\ndata: {"session_id":"s1","user_message_id":"u1","assistant_message_id":"a1","model":"qwen-plus","provider":"dashscope","streaming":true}\n\n',
    'event: delta\ndata: {"text":"你好"}\n\nevent: del',
    'ta\ndata: {"text":"，世界"}\n\n',
    'event: done\ndata: {"message_id":"a1","content":"你好，世界","model":"qwen-plus","usage":{"total_tokens":7},"finish_reason":"stop"}\n\n',
  ]
  const chatApi = loadChatApi(async (url, init) => {
    requests.push({ url, init })
    return sseResponse(chunks)
  })

  const events = []
  const controller = new AbortController()
  await chatApi.streamMessage('s1', '打个招呼', { onEvent: event => events.push(event) }, controller.signal)

  assert.equal(requests.length, 1)
  assert.equal(requests[0].url, 'http://backend.test/api/v1/chat/sessions/s1/messages')
  assert.equal(requests[0].init.method, 'POST')
  assert.deepEqual(JSON.parse(requests[0].init.body), { content: '打个招呼', stream: true })
  assert.equal(requests[0].init.headers.Accept, 'text/event-stream')

  assert.deepEqual(events.map(event => event.type), ['meta', 'delta', 'delta', 'done'])
  assert.equal(events[1].data.text, '你好')
  assert.equal(events[2].data.text, '，世界')
  assert.equal(events[3].data.content, '你好，世界')
})

test('streamMessage surfaces backend HTTP errors with the response body', async () => {
  const chatApi = loadChatApi(async () => sseResponse([], 409, '{"detail":"尚未配置可用的 AI 服务商"}'))
  await assert.rejects(
    () => chatApi.streamMessage('s1', 'hi', { onEvent: () => {} }, new AbortController().signal),
    /尚未配置可用的 AI 服务商/,
  )
})

test('regenerateMessage targets the regenerate endpoint', async () => {
  const urls = []
  const chatApi = loadChatApi(async url => {
    urls.push(url)
    return sseResponse(['event: delta\ndata: {"text":"重写好了"}\n\n'])
  })
  const events = []
  await chatApi.regenerateMessage('s2', { onEvent: event => events.push(event) }, new AbortController().signal)
  assert.equal(urls[0], 'http://backend.test/api/v1/chat/sessions/s2/regenerate?stream=true')
  assert.equal(events[0].data.text, '重写好了')
})

test('Markdown renders headings, lists, code, tables and rejects unsafe links', () => {
  const React = require('react')
  const { renderToStaticMarkup } = require('react-dom/server')
  const reactMock = { __esModule: true, default: React, useState: React.useState, useMemo: React.useMemo }
  const Markdown = loadTs('Markdown.tsx', { react: reactMock, 'react/jsx-runtime': require('react/jsx-runtime') }, CHAT_DIR).default
  const html = renderToStaticMarkup(React.createElement(Markdown, {
    content: [
      '## 发布建议',
      '',
      '**重点**：`0:12` 这条切片最好。',
      '',
      '- 第一条',
      '- 第二条',
      '',
      '| 平台 | 时间 |',
      '| --- | --- |',
      '| 抖音 | 20:00 |',
      '',
      '```js',
      'const a = 1',
      '```',
      '',
      '[安全链接](https://example.com/x) [危险链接](javascript:alert(1))',
    ].join('\n'),
  }))
  assert.match(html, /<h4>发布建议<\/h4>/)
  assert.match(html, /<strong>重点<\/strong>/)
  assert.match(html, /<code>0:12<\/code>/)
  assert.match(html, /<ul><li>第一条<\/li><li>第二条<\/li><\/ul>/)
  assert.match(html, /<table><thead><tr><th>平台<\/th><th>时间<\/th><\/tr><\/thead>/)
  assert.match(html, /<pre><code>const a = 1<\/code><\/pre>/)
  assert.match(html, /<a href="https:\/\/example.com\/x" target="_blank" rel="noreferrer noopener">安全链接<\/a>/)
  // 非 http(s)/mailto 的链接只显示原文，绝不产出可点击的 href
  assert.doesNotMatch(html, /href="javascript:/)
})
