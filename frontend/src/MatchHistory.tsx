import React, { useEffect, useRef, useState } from 'react'
import { Trophy } from 'lucide-react'

const labels = { win: '胜', loss: '负', tie: '平', unknown: '未知', spectator: '观战' }
type Outcome = keyof typeof labels
const outcomes = Object.keys(labels) as Outcome[]
type History = {
  enabled: boolean
  counts: Record<Outcome, number>
  win_rate: number | null
  recent: Outcome[]
  write_error: boolean
}
type View = History | 'loading' | 'saving' | 'unavailable'

async function requestHistory(api: string, enabled?: boolean): Promise<History> {
  let data
  if (window.hsCopilot) {
    data = await window.hsCopilot.localHistory(enabled)
  } else {
    const response = await fetch(api + '/api/tracker/history', {
      headers: { 'X-Local-History': 'local', 'Content-Type': 'application/json' },
      cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(5000),
      ...(enabled === undefined ? {} : { method: 'POST', body: JSON.stringify({ enabled }) }),
    })
    if (!response.ok) throw new Error('History unavailable')
    data = await response.json()
  }
  const result = data as History
  if (typeof result?.enabled !== 'boolean' || typeof result.write_error !== 'boolean' ||
      (enabled !== undefined && result.enabled !== enabled) ||
      !outcomes.every(key => Number.isSafeInteger(result.counts?.[key]) && result.counts[key] >= 0) ||
      !Array.isArray(result.recent) || !result.recent.every(key => outcomes.includes(key))) {
    throw new Error('Invalid history')
  }
  const sample = result.counts.win + result.counts.loss
  if (result.win_rate !== (sample ? result.counts.win / sample : null)) throw new Error('Invalid win rate')
  return result
}

export function watchHistory(api: string, update: (view: View) => void) {
  let generation = 0
  let pending = false
  let writable = false
  let stopped = false
  async function request(enabled?: boolean) {
    // A switch supersedes an in-flight poll. A poll never supersedes a switch.
    if (stopped || (enabled === undefined ? pending : !writable)) return
    const id = ++generation
    pending = true
    if (enabled !== undefined) {
      writable = false
      update('saving')
    }
    try {
      const history = await requestHistory(api, enabled)
      if (id !== generation) return
      writable = true
      update(history)
    } catch {
      if (id !== generation) return
      writable = false
      update('unavailable')
    } finally {
      if (id === generation) pending = false
    }
  }
  update('loading')
  void request()
  const timer = setInterval(() => { void request() }, 5000)
  return {
    setEnabled: (enabled: boolean) => request(enabled),
    stop() {
      stopped = true
      generation++
      clearInterval(timer)
    },
  }
}

export function HistoryCard({ view, onChange }: { view: View; onChange: (enabled: boolean) => void }) {
  return <article className="history-card">
    <div className="history-heading">
      <h2><Trophy aria-hidden="true" />本地战绩</h2>
      {typeof view !== 'string' && <label className="tracker-switch">
        <input type="checkbox" checked={view.enabled} onChange={e => onChange(e.target.checked)} />
        保存基础战绩
      </label>}
    </div>
    {typeof view === 'string'
      ? <div role="status" className="notice">{view === 'unavailable' ? '无法确认保存设置，正在重试'
        : view === 'saving' ? '正在更新保存设置' : '正在读取本地战绩'}</div>
      : <>
        {view.write_error && <div role="alert" className="notice">有战绩未能写入，统计可能不完整</div>}
        <div className="history-overview">
          <div>
            <span>胜率（胜负共 {view.counts.win + view.counts.loss} 局）</span>
            <strong>{view.win_rate === null ? '—' : (view.win_rate * 100).toFixed(1) + '%'}</strong>
          </div>
          <div>
            <span>{outcomes.map(key => labels[key] + ' ' + view.counts[key]).join(' · ')}</span>
            {view.recent.length
              ? <div className="recent-games" role="group"
                  aria-label={'最近（新到旧） ' + view.recent.map(key => labels[key]).join(' · ')}>
                  <span aria-hidden="true">新 → 旧</span>
                  {view.recent.map((key, index) =>
                    <span aria-hidden="true" data-outcome={key} key={index}>{labels[key]}</span>)}
                </div>
              : <p>暂无已保存对局</p>}
          </div>
        </div>
      </>}
    <p className="muted">开启后自动去重保存完整对局，包括启动时重读的日志。关闭后保留已有战绩。</p>
  </article>
}

export function MatchHistory({ api }: { api: string }) {
  const [view, setView] = useState<View>('loading')
  const watch = useRef<ReturnType<typeof watchHistory> | null>(null)
  useEffect(() => {
    watch.current = watchHistory(api, setView)
    return () => { watch.current?.stop(); watch.current = null }
  }, [api])
  return <HistoryCard view={view} onChange={enabled => void watch.current?.setEnabled(enabled)} />
}
