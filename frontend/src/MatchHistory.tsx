import React, { useEffect, useRef, useState } from 'react'
import { Trophy } from 'lucide-react'

const labels = { win: '胜', loss: '负', tie: '平', unknown: '未知', spectator: '观战' }
type Outcome = keyof typeof labels
const outcomes = Object.keys(labels) as Outcome[]
const classes = {
  DEATHKNIGHT: '死亡骑士', DEMONHUNTER: '恶魔猎手', DRUID: '德鲁伊', HUNTER: '猎人',
  MAGE: '法师', PALADIN: '圣骑士', PRIEST: '牧师', ROGUE: '潜行者', SHAMAN: '萨满祭司',
  WARLOCK: '术士', WARRIOR: '战士',
}
const classKeys = Object.keys(classes) as (keyof typeof classes)[]
const results = ['win', 'loss', 'tie', 'unknown'] as const
type Result = typeof results[number]
type Matchup = { own: keyof typeof classes | null; opponent: keyof typeof classes | null; first: boolean | null }
type Matchups = {
  enabled: boolean
  groups: (Matchup & Record<Result, number>)[]
  recent: (Matchup & { outcome: Result })[]
}
type History = {
  enabled: boolean
  counts: Record<Outcome, number>
  win_rate: number | null
  recent: Outcome[]
  write_error: boolean
  matchups?: Matchups
}
type View = History | 'loading' | 'saving' | 'unavailable'

function validMatchup(row: Matchup) {
  return row && (row.own === null || classKeys.includes(row.own))
    && (row.opponent === null || classKeys.includes(row.opponent))
    && (row.first === null || typeof row.first === 'boolean')
}

function validMatchups({ enabled, counts, matchups }: History) {
  if (matchups === undefined) return true
  if (typeof matchups?.enabled !== 'boolean' || (matchups.enabled && !enabled)
      || !Array.isArray(matchups.groups) || !Array.isArray(matchups.recent)
      || matchups.recent.length > 10) return false
  // Only opted-in matches have a breakdown. The basic counters are an upper bound.
  const remaining = { ...counts }
  for (const group of matchups.groups) {
    if (!validMatchup(group)) return false
    for (const key of results) {
      if (!Number.isSafeInteger(group[key]) || group[key] < 0 || group[key] > remaining[key]) return false
      remaining[key] -= group[key]
    }
  }
  return matchups.recent.every(row => validMatchup(row) && results.includes(row.outcome))
}

async function requestHistory(api: string, enabled?: boolean, matchups?: boolean): Promise<History> {
  let data
  if (window.hsCopilot) {
    data = matchups === undefined ? await window.hsCopilot.localHistory(enabled)
      : await window.hsCopilot.localHistory(true, matchups)
  } else {
    const response = await fetch(api + '/api/tracker/history', {
      headers: { 'X-Local-History': 'local', 'Content-Type': 'application/json' },
      cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(5000),
      ...(enabled === undefined ? {} : { method: 'POST', body: JSON.stringify({ enabled, matchups }) }),
    })
    if (!response.ok) throw new Error('History unavailable')
    data = await response.json()
  }
  const result = data as History
  if (typeof result?.enabled !== 'boolean' || typeof result.write_error !== 'boolean' ||
      (enabled !== undefined && result.enabled !== enabled) ||
      !outcomes.every(key => Number.isSafeInteger(result.counts?.[key]) && result.counts[key] >= 0) ||
      !Array.isArray(result.recent) || !result.recent.every(key => outcomes.includes(key)) ||
      !validMatchups(result) || (matchups !== undefined && result.matchups?.enabled !== matchups)) {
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
  let canSetMatchups = false
  let stopped = false
  async function request(enabled?: boolean, matchups?: boolean) {
    // A switch supersedes an in-flight poll. A poll never supersedes a switch.
    if (stopped || (enabled === undefined ? pending : !writable)) return
    const id = ++generation
    pending = true
    if (enabled !== undefined) {
      writable = false
      update('saving')
    }
    try {
      const history = await requestHistory(api, enabled, matchups)
      if (id !== generation) return
      writable = true
      canSetMatchups = history.enabled && !!history.matchups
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
    setMatchups: (enabled: boolean) => canSetMatchups ? request(true, enabled) : Promise.resolve(),
    stop() {
      stopped = true
      generation++
      clearInterval(timer)
    },
  }
}

type Filters = Record<keyof Matchup, string>
const all: Filters = { own: 'all', opponent: 'all', first: 'all' }

export function matchupStats(groups: Matchups['groups'], filters: Filters) {
  const totals = { win: 0, loss: 0, tie: 0, unknown: 0 }
  for (const group of groups) {
    const order = group.first === null ? 'unknown' : group.first ? 'first' : 'second'
    if (filters.own !== 'all' && filters.own !== (group.own ?? 'unknown')) continue
    if (filters.opponent !== 'all' && filters.opponent !== (group.opponent ?? 'unknown')) continue
    if (filters.first !== 'all' && filters.first !== order) continue
    for (const key of results) totals[key] += group[key]
  }
  const decisions = totals.win + totals.loss
  return { totals, decisions, rate: decisions ? totals.win / decisions : null }
}

function MatchupDetails({ groups, recent }: Matchups) {
  const [filters, setFilters] = useState(all)
  const { totals, decisions, rate } = matchupStats(groups, filters)
  return <details className="matchup-details">
    <summary>职业对阵与先后手</summary>
    <div className="matchup-filters">
      {(['own', 'opponent', 'first'] as const).map(key =>
        <label key={key}>
          {{ own: '己方职业', opponent: '对方职业', first: '己方顺序' }[key]}
          <select name={key} value={filters[key]} onChange={e => setFilters({ ...filters, [key]: e.target.value })}>
            <option value="all">全部</option>
            {key === 'first'
              ? <><option value="first">先手</option><option value="second">后手</option></>
              : classKeys.map(id => <option value={id} key={id}>{classes[id]}</option>)}
            <option value="unknown">未知</option>
          </select>
        </label>)}
    </div>
    <div role="status" className="matchup-stats">
      <strong>胜率 {rate === null ? '—' : (rate * 100).toFixed(1) + '%'}</strong>
      <span>胜负共 {decisions} 局</span>
      <span>{results.map(key => labels[key] + ' ' + totals[key]).join(' · ')}</span>
    </div>
    {recent.length > 0
      ? <>
        <p className="muted">最近 {recent.length} 局职业对阵 · 新 → 旧 · 不受筛选影响</p>
        <ol className="matchup-recent">
          {recent.map((row, i) => <li key={i} data-outcome={row.outcome}>
            <strong>{labels[row.outcome]}</strong>
            <span>{row.own ? classes[row.own] : '未知'}</span>
            对
            <span>{row.opponent ? classes[row.opponent] : '未知'}</span>
            <span>{row.first === null ? '顺序未知' : row.first ? '先手' : '后手'}</span>
          </li>)}
        </ol>
      </>
      : <p className="muted">暂无已保存的职业对阵</p>}
  </details>
}

type Switch = (enabled: boolean) => void
export function HistoryCard({ view, onChange, onMatchups }: { view: View; onChange: Switch; onMatchups: Switch }) {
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
        <p className="muted">开启后自动去重保存完整对局，包括启动时重读的日志。关闭后保留已有战绩。</p>
        {view.matchups && <>
          <label className="tracker-switch matchup-switch">
            <input type="checkbox" checked={view.matchups.enabled} disabled={!view.enabled}
              onChange={e => onMatchups(e.target.checked)} />
            同时保存职业与先后手
          </label>
          <p className="muted">{!view.enabled && '需先开启基础战绩。'}只记录新保存的对局，已有战绩不补录。</p>
          <MatchupDetails {...view.matchups} />
        </>}
      </>}
  </article>
}

export function MatchHistory({ api }: { api: string }) {
  const [view, setView] = useState<View>('loading')
  const watch = useRef<ReturnType<typeof watchHistory> | null>(null)
  useEffect(() => {
    watch.current = watchHistory(api, setView)
    return () => { watch.current?.stop(); watch.current = null }
  }, [api])
  return <HistoryCard view={view} onChange={enabled => void watch.current?.setEnabled(enabled)}
    onMatchups={enabled => void watch.current?.setMatchups(enabled)} />
}
