import React, { useEffect, useState } from 'react'
import { logState, type LogStatus } from './logHealth'
import './startup.css'

type Diagnostics = {
  version: string
  logs: LogStatus
  catalog: { total: number; patch: string | null; mixed: boolean }
  deck: {
    received: number; expected: number | null; mapped: number; missing: number
    ambiguous: number; complete: boolean; exact: boolean
  }
}

const logHints = {
  disconnected: '未连接，检查日志目录和读取权限',
  waiting: '等待对局开始或确认行动方',
  stale: '已停滞，检查日志是否仍在写入',
  error: '读取异常，检查日志格式和权限后重新开局',
  live: '同步中',
}

export function watchDiagnostics(api: string, update: (value: Diagnostics | null) => void) {
  let active = true
  let controller: AbortController | undefined
  async function poll() {
    controller?.abort()
    const request = controller = new AbortController()
    const timeout = setTimeout(() => request.abort(), 3500)
    try {
      const response = await fetch(api + '/api/diagnostics', { signal: request.signal, cache: 'no-store' })
      if (!response.ok) throw new Error()
      const data = await response.json()
      if (!data?.logs || !data.catalog || !data.deck || typeof data.version !== 'string') throw new Error()
      if (active && controller === request) update(request.signal.aborted ? null : data)
    } catch {
      if (active && controller === request) update(null)
    } finally {
      clearTimeout(timeout)
    }
  }
  void poll()
  const interval = setInterval(poll, 5000)
  return () => {
    active = false
    clearInterval(interval)
    controller?.abort()
  }
}

export function DiagnosticsSummary({ data }: { data: Diagnostics | null | undefined }) {
  if (data === undefined) return <div className="startup">正在连接本机服务…</div>
  if (!data) return <div className="startup">请检查本机后端是否启动及 8765 端口是否被占用。每 5 秒自动重试。</div>
  const { catalog, deck, logs } = data
  const phase = logState(logs)
  const patch = catalog.mixed ? '多个版本'
    : !catalog.patch || catalog.patch === 'unknown' || /[\\/]/.test(catalog.patch) ? '版本未知' : catalog.patch
  const time = logs.last_event_at ? new Date(logs.last_event_at * 1000).toLocaleTimeString('zh-CN', { hour12: false }) : '—'
  return <div className="startup">
    <span>日志{logHints[phase]} · 最近事件 {time}</span>
    <span>卡库 {catalog.total} 张 · {patch}</span>
    <span>牌表 {deck.received}/{deck.expected ?? '待确认'} · {deck.complete ? '完整' : '待补全'}</span>
    <span>按副本映射 {deck.mapped} · 缺失 {deck.missing} · 冲突 {deck.ambiguous}</span>
    <span>{deck.exact && phase === 'live' ? '精确概率可用' : '精确概率暂停'}</span>
    {(!catalog.total || deck.missing > 0) && <strong>请在「知识库与速记」导入对应版本的本地卡表。</strong>}
    {deck.ambiguous > 0 && <strong>卡牌编号冲突，请核对本地卡库的重复映射。</strong>}
    {!deck.complete && !deck.missing && !deck.ambiguous && <strong>等待完整牌表。若持续缺失，请重新选择套牌并排队。</strong>}
  </div>
}

export function StartupDiagnostics({ api, children }: { api: string; children: React.ReactNode }) {
  const [data, setData] = useState<Diagnostics | null>()
  useEffect(() => watchDiagnostics(api, setData), [api])
  return <>
    <header className="dash-header">{children}
      <span className={`badge ${data ? 'green' : 'gold'}`} role="status">
        {data === undefined ? '连接中' : data ? `本机服务在线 · v${data.version}` : '本机服务离线'}
      </span>
    </header>
    <DiagnosticsSummary data={data} />
  </>
}
