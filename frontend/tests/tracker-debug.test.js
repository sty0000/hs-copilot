import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import {
  callTrackerDebug,
  TrackerDebugPanel,
  validateDebugStatus,
  watchTrackerDebug,
} from '../src/TrackerDebug'

const sampleStatus = (overrides = {}) => ({
  enabled: false,
  log_file: null,
  log_rel_path: 'debug_logs/',
  auto_count: 0,
  manual_count: 0,
  dropped_count: 0,
  last_error: null,
  recent_lines_buffered: 0,
  recent_events: [],
  service_id: 'svc-1',
  ...overrides,
})

const jsonReply = (data, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => data,
})

let activeWatch

afterEach(() => {
  activeWatch?.stop()
  activeWatch = undefined
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

it('validates debug status payloads strictly and filters invalid recent events', () => {
  const valid = validateDebugStatus(sampleStatus({
    enabled: true,
    auto_count: 2,
    manual_count: 1,
    recent_events: [
      { event_id: 'ok-1', recorded_at: '2027-01-01T10:00:00Z', kind: 'auto', reason: 'r', category: 'deck', summary: 'valid' },
      { event_id: 'bad-kind', recorded_at: '2027-01-01T10:00:00Z', kind: 'other', summary: 'bad' },
      { event_id: 'no-time', kind: 'manual', summary: 'missing time' },
    ],
  }))
  expect(valid.enabled).toBe(true)
  expect(valid.auto_count).toBe(2)
  expect(valid.recent_events).toHaveLength(1)
  expect(valid.recent_events[0].event_id).toBe('ok-1')

  for (const bad of [
    null,
    {},
    sampleStatus({ enabled: 'true' }),
    sampleStatus({ auto_count: -1 }),
    sampleStatus({ manual_count: 1.5 }),
    sampleStatus({ dropped_count: -2 }),
    sampleStatus({ recent_lines_buffered: -1 }),
    sampleStatus({ recent_events: 'not-array' }),
  ]) {
    expect(() => validateDebugStatus(bad)).toThrow()
  }
})

it('polls status with X-Local-Debug header, toggles state, broadcasts invalidation, and marks mismatches', async () => {
  vi.useFakeTimers()
  const channels = []
  class FakeChannel {
    constructor(name) {
      this.name = name
      this.onmessage = null
      this.close = vi.fn()
      channels.push(this)
    }
    postMessage(data) {
      for (const peer of channels) {
        if (peer !== this && peer.name === this.name && peer.onmessage) {
          peer.onmessage({ data })
        }
      }
    }
  }
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(jsonReply(sampleStatus({ enabled: false })))
    .mockResolvedValueOnce(jsonReply(sampleStatus({ enabled: true })))
    .mockResolvedValueOnce(jsonReply({
      recorded: true,
      event: {
        event_id: 'ev-1',
        recorded_at: '2027-01-01T10:30:00Z',
        kind: 'manual',
        reason: 'manual_report',
        category: 'deck',
        summary: '手动标记（牌库/余牌）：少1张火球术',
        note: '少1张火球术',
        turn: 6,
        log_file: 'tracker_debug_20270101.jsonl',
      },
      status: sampleStatus({
        enabled: true,
        manual_count: 1,
        log_file: 'tracker_debug_20270101.jsonl',
        log_rel_path: 'debug_logs/tracker_debug_20270101.jsonl',
      }),
    }))
    .mockResolvedValueOnce(jsonReply({ detail: '请先开启记牌 Debug 开关' }, 409))

  vi.stubGlobal('fetch', fetchMock)
  vi.stubGlobal('BroadcastChannel', FakeChannel)

  const seen = []
  activeWatch = watchTrackerDebug('http://127.0.0.1:8765', view => seen.push(view))
  await vi.advanceTimersByTimeAsync(0)
  expect(seen.at(-1)).toMatchObject({ known: true, failed: false })
  expect(fetchMock.mock.calls[0][1].headers['X-Local-Debug']).toBe('local')

  const toggled = await activeWatch.setEnabled(true)
  expect(toggled).toBe('ok')
  expect(seen.at(-1).status.enabled).toBe(true)
  expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({ enabled: true })

  const ev = await activeWatch.markMismatch('deck', '少1张火球术')
  expect(ev.event_id).toBe('ev-1')
  expect(seen.at(-1).status.manual_count).toBe(1)
  expect(JSON.parse(fetchMock.mock.calls[2][1].body)).toEqual({ category: 'deck', note: '少1张火球术' })

  await expect(activeWatch.markMismatch('other', '')).rejects.toThrow('请先开启记牌 Debug 开关')
})

it('serializes writes against polling/toggles and aborts in-flight writes cleanly on stop()', async () => {
  vi.useFakeTimers()
  let resolveMark
  let markAborted = false
  let peerChannel
  class FakeChannel {
    constructor() { peerChannel = this }
    close = vi.fn()
    postMessage = vi.fn()
  }
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(jsonReply(sampleStatus({ enabled: true })))
    .mockImplementationOnce((_, { signal }) => new Promise((resolve, reject) => {
      resolveMark = resolve
      signal.addEventListener('abort', () => {
        markAborted = true
        reject(new Error('aborted'))
      })
    }))

  vi.stubGlobal('fetch', fetchMock)
  vi.stubGlobal('BroadcastChannel', FakeChannel)

  const seen = []
  activeWatch = watchTrackerDebug('', view => seen.push(view))
  await vi.advanceTimersByTimeAsync(0)
  expect(fetchMock).toHaveBeenCalledTimes(1)

  const pendingMark = activeWatch.markMismatch('deck', '慢请求')
  // Concurrent toggle and broadcast invalidation must not start overlapping fetches while mark is in flight
  expect(await activeWatch.setEnabled(false)).toBe('cancelled')
  peerChannel.onmessage({ data: 'invalidate' })
  await vi.advanceTimersByTimeAsync(1000)
  expect(fetchMock).toHaveBeenCalledTimes(2)

  // Stopping while mark is in-flight aborts it and suppresses post-disposal broadcast
  activeWatch.stop()
  expect(markAborted).toBe(true)
  await expect(pendingMark).rejects.toThrow()
  expect(peerChannel.postMessage).not.toHaveBeenCalled()
  expect(peerChannel.close).toHaveBeenCalledOnce()
  void resolveMark
})

it('marks view failed on request timeout and reloads on broadcast invalidation', async () => {
  vi.useFakeTimers()
  let peerChannel
  class FakeChannel {
    constructor() { peerChannel = this }
    close = vi.fn()
    postMessage = vi.fn()
  }
  const fetchMock = vi.fn()
    .mockImplementationOnce((_, { signal }) => new Promise((_, reject) => {
      signal.addEventListener('abort', () => reject(new Error('aborted')))
    }))
    .mockResolvedValueOnce(jsonReply(sampleStatus({ enabled: true, auto_count: 1 })))

  vi.stubGlobal('fetch', fetchMock)
  vi.stubGlobal('BroadcastChannel', FakeChannel)

  const seen = []
  activeWatch = watchTrackerDebug('', view => seen.push(view))
  await vi.advanceTimersByTimeAsync(3100)
  expect(seen.at(-1)).toMatchObject({ known: false, failed: true })

  peerChannel.onmessage({ data: 'invalidate' })
  await vi.advanceTimersByTimeAsync(0)
  expect(seen.at(-1)).toMatchObject({ known: true, failed: false })
  expect(seen.at(-1).status.auto_count).toBe(1)
  activeWatch.stop()
  expect(peerChannel.close).toHaveBeenCalledOnce()
})

it('prefers Electron IPC bridge when window.hsCopilot.trackerDebug is present', async () => {
  const trackerDebug = vi.fn().mockResolvedValue({ ok: true, status: 200, result: sampleStatus({ enabled: true }) })
  const fetchMock = vi.fn()
  vi.stubGlobal('window', { hsCopilot: { trackerDebug } })
  vi.stubGlobal('fetch', fetchMock)

  const reply = await callTrackerDebug('http://127.0.0.1:8765', { action: 'toggle', enabled: true })
  expect(reply.ok).toBe(true)
  expect(reply.result.enabled).toBe(true)
  expect(trackerDebug).toHaveBeenCalledWith({ action: 'toggle', enabled: true })
  expect(fetchMock).not.toHaveBeenCalled()
})

it('Electron tracker-debug IPC bridge allows dashboard & overlay, adds X-Local-Debug, and rejects bad frames/payloads', async () => {
  const handlers = new Map()
  const dashSender = { mainFrame: { url: 'dashboard' } }
  const overlaySender = { mainFrame: { url: 'overlay' } }
  let currentEvent = { sender: dashSender, senderFrame: dashSender.mainFrame }
  const fetchMock = vi.fn(async () => ({ ok: true, status: 200, json: async () => sampleStatus({ enabled: true }) }))
  const electron = {
    app: { whenReady: () => new Promise(() => {}), on() {}, getAppPath: () => '' },
    ipcMain: { handle: (name, handler) => handlers.set(name, handler), on() {} },
    ipcRenderer: { invoke: async (name, ...args) => handlers.get(name)(currentEvent, ...args) },
    contextBridge: { exposeInMainWorld: (_, api) => { electron.api = api } },
  }
  const requireFn = name => name === 'electron' ? electron : { rendererUrl: (_, route) => route }
  const source = name => readFileSync(new URL('../electron/' + name + '.cjs', import.meta.url), 'utf8')
  runInNewContext(source('main') + '\ndashboard = fakeDashboard; overlay = fakeOverlay', {
    require: requireFn, fetch: fetchMock, AbortSignal, process: { env: {} },
    fakeDashboard: { webContents: dashSender, isDestroyed: () => false },
    fakeOverlay: { webContents: overlaySender, isDestroyed: () => false },
  })
  runInNewContext(source('preload'), { require: requireFn })

  // Dashboard can read & toggle
  await expect(electron.api.trackerDebug({ action: 'status' })).resolves.toMatchObject({ ok: true, status: 200 })
  expect(fetchMock.mock.calls[0][1].headers['X-Local-Debug']).toBe('local')

  // Overlay can mark mismatch
  currentEvent = { sender: overlaySender, senderFrame: overlaySender.mainFrame }
  await expect(electron.api.trackerDebug({ action: 'mark', category: 'deck', note: '少1张' }))
    .resolves.toMatchObject({ ok: true, status: 200 })
  expect(fetchMock.mock.calls[1][0]).toBe('http://127.0.0.1:8765/api/tracker/debug/mark')

  // Invalid payloads rejected before fetch
  for (const bad of [
    null,
    'status',
    { action: 'toggle', enabled: 'true' },
    { action: 'toggle', enabled: true, extra: 1 },
    { action: 'mark', category: 'invalid', note: '' },
    { action: 'mark', category: 'deck', note: 'x'.repeat(401) },
  ]) {
    await expect(electron.api.trackerDebug(bad)).rejects.toThrow('Invalid debug request')
  }
  expect(fetchMock).toHaveBeenCalledTimes(2)

  // Unauthorized/navigated frame blocked
  currentEvent = { sender: overlaySender, senderFrame: { url: 'https://evil.example' } }
  await expect(electron.api.trackerDebug({ action: 'status' })).rejects.toThrow('Invalid debug request')
  expect(fetchMock).toHaveBeenCalledTimes(2)
})

it('renders dashboard TrackerDebugPanel cleanly for both OFF and ON states and keeps glance CSS overflow-safe', () => {
  const offHtml = renderToStaticMarkup(createElement(TrackerDebugPanel, {
    api: '',
    initial: sampleStatus({ enabled: false }),
  }))
  expect(offHtml).toContain('记牌 Debug 日志')
  expect(offHtml).toContain('已关闭（不写盘）')
  expect(offHtml).toContain('debug_logs/')
  expect(offHtml).toContain('记录当前对不上')

  const onHtml = renderToStaticMarkup(createElement(TrackerDebugPanel, {
    api: '',
    initial: sampleStatus({
      enabled: true,
      auto_count: 2,
      manual_count: 1,
      log_file: 'tracker_debug_20270101.jsonl',
      log_rel_path: 'debug_logs/tracker_debug_20270101.jsonl',
      recent_events: [
        {
          event_id: 'ev-auto',
          recorded_at: '2027-01-01T10:30:00Z',
          kind: 'auto',
          reason: 'deck_size_mismatch',
          category: 'deck',
          summary: '牌库张数对不上：公开牌库 20 张，推导余牌 19 + 未知衍生 0 张',
          turn: 7,
        },
        {
          event_id: 'ev-manual',
          recorded_at: '2027-01-01T10:31:00Z',
          kind: 'manual',
          reason: 'manual_report',
          category: 'secret',
          summary: '手动标记（奥秘/排除）：镜像实体未排除',
          turn: 8,
        },
      ],
    }),
  }))
  expect(onHtml).toContain('已开启 · 自动 2 / 手动 1')
  expect(onHtml).toContain('debug_logs/tracker_debug_20270101.jsonl')
  expect(onHtml).toContain('自动')
  expect(onHtml).toContain('手动')
  expect(onHtml).toContain('T7')
  expect(onHtml).toContain('牌库张数对不上')
  expect(onHtml).toContain('镜像实体未排除')

  // Verify narrow single-rail glance layout guards prevent clipping window controls
  const css = readFileSync(new URL('../src/trackerDebug.css', import.meta.url), 'utf8')
  expect(css).toContain('.overlay[data-glance] .header-icons { flex: none; }')
  expect(css).toContain('.overlay[data-glance] .session-strip { flex: 1 1 0; min-width: 0; overflow: hidden; }')
  expect(css).toContain('.overlay[data-glance][data-debug] .overlay-titlebar { flex-wrap: wrap;')
  expect(css).toContain('.overlay .debug-strip')
  expect(css).toContain('-webkit-app-region: no-drag')
})
