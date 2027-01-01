import React, { useCallback, useEffect, useRef, useState } from 'react'
import './trackerDebug.css'

export type DebugCategory = 'deck' | 'hand' | 'counter' | 'secret' | 'board' | 'other'

export type DebugEventSummary = {
  event_id: string
  recorded_at: string
  kind: 'auto' | 'manual'
  reason: string
  category: string
  summary: string
  note?: string
  match_id?: string | null
  turn?: number | null
  log_file?: string
  log_rel_path?: string
}

export type DebugStatus = {
  enabled: boolean
  log_file: string | null
  log_rel_path: string
  auto_count: number
  manual_count: number
  dropped_count: number
  last_error: string | null
  recent_lines_buffered: number
  recent_events: DebugEventSummary[]
  service_id?: string
}

export type DebugView = {
  status?: DebugStatus
  known: boolean
  busy: boolean
  failed: boolean
}

export type DebugTransportRequest =
  | { action: 'status' }
  | { action: 'toggle'; enabled: boolean }
  | { action: 'mark'; category: DebugCategory; note: string }

export type DebugTransportReply = {
  ok: boolean
  status: number
  result: any
}

export const DEBUG_CATEGORIES: { id: DebugCategory; label: string }[] = [
  { id: 'deck', label: '牌库/余牌' },
  { id: 'hand', label: '手牌/抽牌' },
  { id: 'counter', label: '计数/机制' },
  { id: 'secret', label: '奥秘/排除' },
  { id: 'board', label: '场面/攻防' },
  { id: 'other', label: '其他异常' },
]

const channelName = 'hs-copilot-tracker-debug'
let channel: BroadcastChannel | undefined
const listeners = new Set<() => void>()

function openChannel() {
  try { return new BroadcastChannel(channelName) }
  catch { return undefined }
}

export function notifyTrackerDebug() {
  const sender = channel ?? openChannel()
  try { sender?.postMessage('invalidate') }
  finally { if (sender !== channel) sender?.close() }
}

export function subscribeTrackerDebug(listener: () => void) {
  listeners.add(listener)
  channel ??= openChannel()
  if (channel) channel.onmessage = event => {
    if (event.data === 'invalidate') listeners.forEach(refresh => refresh())
  }
  return () => {
    listeners.delete(listener)
    if (!listeners.size) {
      channel?.close()
      channel = undefined
    }
  }
}

export async function callTrackerDebug(
  api: string,
  request: DebugTransportRequest,
  signal?: AbortSignal,
): Promise<DebugTransportReply> {
  const bridge = typeof window !== 'undefined' ? window.hsCopilot?.trackerDebug : undefined
  if (bridge) {
    const reply = await bridge(request)
    if (signal?.aborted) throw new Error('aborted')
    if (!reply || typeof reply.ok !== 'boolean' || typeof reply.status !== 'number') {
      throw new Error('Invalid debug bridge reply')
    }
    return reply
  }
  const path = request.action === 'mark' ? '/api/tracker/debug/mark' : '/api/tracker/debug'
  const init: RequestInit = {
    signal: signal ?? AbortSignal.timeout(4500),
    cache: 'no-store',
    redirect: 'error',
    headers: { 'Content-Type': 'application/json', 'X-Local-Debug': 'local' },
  }
  if (request.action === 'toggle') {
    init.method = 'POST'
    init.body = JSON.stringify({ enabled: request.enabled })
  } else if (request.action === 'mark') {
    init.method = 'POST'
    init.body = JSON.stringify({ category: request.category, note: request.note })
  }
  const response = await fetch(api + path, init)
  const result = await response.json().catch(() => null)
  return { ok: response.ok, status: response.status, result }
}

export function validateDebugStatus(value: unknown): DebugStatus {
  const raw = value as Record<string, unknown> | null
  if (!raw || typeof raw !== 'object' || typeof raw.enabled !== 'boolean' ||
      typeof raw.log_rel_path !== 'string' ||
      !Number.isSafeInteger(raw.auto_count) || (raw.auto_count as number) < 0 ||
      !Number.isSafeInteger(raw.manual_count) || (raw.manual_count as number) < 0 ||
      !Array.isArray(raw.recent_events)) {
    throw new Error('Invalid debug status')
  }
  if (raw.dropped_count !== undefined &&
      (!Number.isSafeInteger(raw.dropped_count) || (raw.dropped_count as number) < 0)) {
    throw new Error('Invalid debug status')
  }
  if (raw.recent_lines_buffered !== undefined &&
      (!Number.isSafeInteger(raw.recent_lines_buffered) || (raw.recent_lines_buffered as number) < 0)) {
    throw new Error('Invalid debug status')
  }
  return {
    enabled: raw.enabled,
    log_file: typeof raw.log_file === 'string' ? raw.log_file : null,
    log_rel_path: raw.log_rel_path,
    auto_count: raw.auto_count as number,
    manual_count: raw.manual_count as number,
    dropped_count: typeof raw.dropped_count === 'number' ? raw.dropped_count : 0,
    last_error: typeof raw.last_error === 'string' ? raw.last_error : null,
    recent_lines_buffered: typeof raw.recent_lines_buffered === 'number' ? raw.recent_lines_buffered : 0,
    recent_events: raw.recent_events.filter(
      (item): item is DebugEventSummary => Boolean(
        item && typeof item === 'object' &&
        typeof (item as Record<string, unknown>).event_id === 'string' &&
        typeof (item as Record<string, unknown>).summary === 'string' &&
        typeof (item as Record<string, unknown>).recorded_at === 'string' &&
        ((item as Record<string, unknown>).kind === 'auto' || (item as Record<string, unknown>).kind === 'manual')
      )
    ),
    service_id: typeof raw.service_id === 'string' ? raw.service_id : undefined,
  }
}

export function watchTrackerDebug(api: string, update: (view: DebugView) => void) {
  let current: AbortController | undefined
  let writeController: AbortController | undefined
  let writing = false
  let disposed = false
  let view: DebugView = { known: false, busy: false, failed: false }

  const publish = (next: DebugView) => {
    view = next
    if (!disposed) update(view)
  }

  const cancelRead = () => {
    const old = current
    current = undefined
    old?.abort()
  }

  const read = async (): Promise<void> => {
    if (disposed || writing || current) return
    const controller = current = new AbortController()
    const timeout = setTimeout(() => controller.abort(), 3000)
    try {
      const reply = await callTrackerDebug(api, { action: 'status' }, controller.signal)
      if (!reply.ok) throw new Error('Unavailable')
      const next = validateDebugStatus(reply.result)
      if (disposed || controller.signal.aborted || current !== controller) return
      publish({ status: next, known: true, busy: false, failed: false })
    } catch {
      if (!disposed && current === controller) {
        publish({ status: undefined, known: false, busy: false, failed: true })
      }
    } finally {
      clearTimeout(timeout)
      if (current === controller) current = undefined
    }
  }

  const setEnabled = async (enabled: boolean): Promise<'ok' | 'cancelled' | 'error'> => {
    if (disposed || writing) return 'cancelled'
    cancelRead()
    writing = true
    const controller = writeController = new AbortController()
    publish({ ...view, busy: true, failed: false })
    const timeout = setTimeout(() => controller.abort(), 3500)
    try {
      const reply = await callTrackerDebug(api, { action: 'toggle', enabled }, controller.signal)
      if (disposed || controller.signal.aborted) return 'cancelled'
      if (!reply.ok) throw new Error('Toggle failed')
      const next = validateDebugStatus(reply.result)
      if (disposed || controller.signal.aborted) return 'cancelled'
      publish({ status: next, known: true, busy: false, failed: false })
      notifyTrackerDebug()
      return 'ok'
    } catch {
      if (disposed) return 'cancelled'
      publish({ ...view, busy: false, failed: true })
      return 'error'
    } finally {
      clearTimeout(timeout)
      if (writeController === controller) {
        writeController = undefined
        writing = false
      }
    }
  }

  const markMismatch = async (category: DebugCategory = 'other', note = ''): Promise<DebugEventSummary> => {
    if (disposed) throw new Error('窗口已关闭')
    if (writing) throw new Error('正在处理其他 Debug 操作，请稍候')
    cancelRead()
    writing = true
    const controller = writeController = new AbortController()
    publish({ ...view, busy: true })
    const timeout = setTimeout(() => controller.abort(), 4500)
    try {
      const reply = await callTrackerDebug(api, { action: 'mark', category, note }, controller.signal)
      if (disposed) throw new Error('窗口已关闭')
      if (controller.signal.aborted) throw new Error('记录超时，请确认本机服务在线')
      if (!reply.ok) {
        const detail = typeof reply.result?.detail === 'string' && reply.result.detail.trim()
          ? reply.result.detail : '记录异常失败，请确认本机服务与 Debug 开关状态'
        throw new Error(detail)
      }
      const nextStatus = validateDebugStatus(reply.result?.status)
      if (disposed) throw new Error('窗口已关闭')
      if (controller.signal.aborted) throw new Error('记录超时，请确认本机服务在线')
      publish({ status: nextStatus, known: true, busy: false, failed: false })
      notifyTrackerDebug()
      if (!reply.result?.event || typeof reply.result.event.event_id !== 'string') {
        throw new Error('记录结果无效')
      }
      return reply.result.event as DebugEventSummary
    } finally {
      clearTimeout(timeout)
      if (writeController === controller) {
        writeController = undefined
        writing = false
        if (!disposed && view.busy) publish({ ...view, busy: false })
      }
    }
  }

  const unsubscribe = subscribeTrackerDebug(() => {
    if (disposed || writing) return
    cancelRead()
    void read()
  })

  void read()
  const timer = setInterval(() => { void read() }, 4000)

  return {
    setEnabled,
    markMismatch,
    refresh: read,
    stop() {
      disposed = true
      clearInterval(timer)
      unsubscribe()
      cancelRead()
      const activeWrite = writeController
      writeController = undefined
      writing = false
      activeWrite?.abort()
    },
  }
}

export function useTrackerDebug(api: string, initial?: DebugStatus) {
  const [view, setView] = useState<DebugView>(() => initial
    ? { status: initial, known: true, busy: false, failed: false }
    : { known: false, busy: false, failed: false })
  const [marking, setMarking] = useState(false)
  const [justMarked, setJustMarked] = useState(false)
  const [markError, setMarkError] = useState<string | null>(null)
  const watchRef = useRef<ReturnType<typeof watchTrackerDebug> | null>(null)
  const mountedRef = useRef(true)
  const markingRef = useRef(false)
  const togglingRef = useRef(false)
  const toastTimer = useRef<number | undefined>(undefined)
  const errTimer = useRef<number | undefined>(undefined)

  useEffect(() => {
    mountedRef.current = true
    const current = watchRef.current = watchTrackerDebug(api, setView)
    return () => {
      mountedRef.current = false
      current.stop()
      watchRef.current = null
      if (typeof window !== 'undefined') {
        window.clearTimeout(toastTimer.current)
        window.clearTimeout(errTimer.current)
      }
    }
  }, [api])

  const setEnabled = useCallback(async (enabled: boolean) => {
    if (!watchRef.current || togglingRef.current || markingRef.current) return false
    togglingRef.current = true
    setMarkError(null)
    try {
      const outcome = await watchRef.current.setEnabled(enabled)
      if (!mountedRef.current) return false
      if (outcome === 'error') {
        setMarkError('切换 Debug 开关失败，请确认本机服务在线')
        if (typeof window !== 'undefined') {
          window.clearTimeout(errTimer.current)
          errTimer.current = window.setTimeout(() => {
            if (mountedRef.current) setMarkError(null)
          }, 4000)
        }
      }
      return outcome === 'ok'
    } finally {
      togglingRef.current = false
    }
  }, [])

  const markMismatch = useCallback(async (category: DebugCategory = 'other', note = '') => {
    if (!watchRef.current || markingRef.current || togglingRef.current) return null
    markingRef.current = true
    setMarking(true)
    setMarkError(null)
    try {
      const event = await watchRef.current.markMismatch(category, note)
      if (!mountedRef.current) return null
      setJustMarked(true)
      if (typeof window !== 'undefined') {
        window.clearTimeout(toastTimer.current)
        toastTimer.current = window.setTimeout(() => {
          if (mountedRef.current) setJustMarked(false)
        }, 2000)
      }
      return event
    } catch (err) {
      if (!mountedRef.current) return null
      const msg = err instanceof Error && err.message ? err.message : '记录失败，请确认服务在线'
      setMarkError(msg)
      if (typeof window !== 'undefined') {
        window.clearTimeout(errTimer.current)
        errTimer.current = window.setTimeout(() => {
          if (mountedRef.current) setMarkError(null)
        }, 4000)
      }
      return null
    } finally {
      markingRef.current = false
      if (mountedRef.current) setMarking(false)
    }
  }, [])

  return {
    ...view,
    enabled: !!view.status?.enabled,
    marking,
    justMarked,
    markError,
    setEnabled,
    markMismatch,
  }
}

function formatEventTime(iso: string) {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleTimeString('zh-CN', { hour12: false })
}

export function TrackerDebugPanel({ api, initial }: { api: string; initial?: DebugStatus }) {
  const debug = useTrackerDebug(api, initial)
  const [category, setCategory] = useState<DebugCategory>('deck')
  const [note, setNote] = useState('')
  const [feedback, setFeedback] = useState<string | null>(null)
  const status = debug.status

  const submitManual = async (event: React.FormEvent) => {
    event.preventDefault()
    setFeedback(null)
    const recorded = await debug.markMismatch(category, note)
    if (recorded) {
      setNote('')
      setFeedback(`已记录异常快照（${recorded.log_file || 'debug_logs'}）`)
    }
  }

  return <details className="tracker-debug">
    <summary>
      记牌 Debug 日志
      <span>{status
        ? status.enabled
          ? `已开启 · 自动 ${status.auto_count} / 手动 ${status.manual_count}`
          : '已关闭（不写盘）'
        : debug.failed ? '服务离线' : '读取中'}</span>
      {status?.last_error && <strong role="alert">写入受限（{status.last_error}）</strong>}
    </summary>
    <div className="tracker-debug-body">
      <div className="tracker-debug-row">
        <label className="tracker-debug-toggle">
          <input type="checkbox" checked={debug.enabled} disabled={!debug.known || debug.busy}
            onChange={e => { setFeedback(null); void debug.setEnabled(e.target.checked) }} />
          开启对战对不上时自动记录日志（仅本次服务有效，关闭不写盘）
        </label>
        <span className="tracker-debug-path">日志位置：<code>{status?.log_rel_path || 'debug_logs/'}</code></span>
      </div>
      <p className="tracker-debug-hint">
        开启后会自动监测牌库张数不一致、精确计数降级、手牌/出牌计数偏差及日志解析异常并写入本地 JSONL；遇到实际对战与记牌器对不上时，也可随时手动抓拍当前公开快照与最近日志。已自动脱敏玩家名、战网标签、账号 ID、本机路径与自定义套牌名，不读取隐藏信息。
      </p>
      <form className="tracker-debug-form" onSubmit={submitManual}>
        <select aria-label="异常分类" value={category} disabled={!debug.enabled || debug.busy || debug.marking}
          onChange={e => setCategory(e.target.value as DebugCategory)}>
          {DEBUG_CATEGORIES.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
        </select>
        <input aria-label="对不上说明" value={note} maxLength={400} disabled={!debug.enabled || debug.busy || debug.marking}
          onChange={e => setNote(e.target.value)}
          placeholder="可选：简述哪里对不上（如：牌库多算了 1 张、某机制计数漏加）" />
        <button type="submit" disabled={!debug.enabled || debug.busy || debug.marking}>
          {debug.marking ? '记录中…' : '记录当前对不上'}
        </button>
      </form>
      {feedback && <div role="status" className="tracker-debug-feedback">{feedback}</div>}
      {debug.markError && <div role="alert" className="tracker-debug-error">{debug.markError}</div>}
      {!!status?.recent_events.length && <div className="tracker-debug-events" aria-label="最近 Debug 记录">
        {status.recent_events.slice(0, 8).map(item => <div className="tracker-debug-event" key={item.event_id}>
          <span className={`debug-tag ${item.kind}`}>{item.kind === 'auto' ? '自动' : '手动'}</span>
          {item.turn != null && <span className="debug-turn">T{item.turn}</span>}
          <strong title={item.note || item.summary}>{item.summary}</strong>
          <small>{formatEventTime(item.recorded_at)}</small>
        </div>)}
      </div>}
    </div>
  </details>
}
