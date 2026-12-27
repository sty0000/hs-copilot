import React, { useEffect, useRef, useState } from 'react'
import { Trophy } from 'lucide-react'
import { isDeckCode, watchVersions, type SavedDeck } from './deckVersions'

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
type Breakdown = {
  groups: (Matchup & Record<Result, number>)[]
  recent: (Matchup & { outcome: Result })[]
}
type History = {
  enabled: boolean
  counts: Record<Outcome, number>
  win_rate: number | null
  recent: Outcome[]
  write_error: boolean
  matchups?: Breakdown & { enabled: boolean }
  versions?: { enabled: boolean; recorded: number }
}
type View = History | 'loading' | 'saving' | 'unavailable'

function validMatchup(row: Matchup) {
  return row && (row.own === null || classKeys.includes(row.own))
    && (row.opponent === null || classKeys.includes(row.opponent))
    && (row.first === null || typeof row.first === 'boolean')
}

function validBreakdown(matchups: Breakdown, counts: History['counts'], limit = Infinity) {
  if (!Array.isArray(matchups?.groups) || !Array.isArray(matchups.recent)
      || matchups.recent.length > 10) return false
  // Only opted-in matches have a breakdown. The basic counters are an upper bound.
  const remaining = { ...counts }
  const keyFor = (row: Matchup) => [row.own, row.opponent, row.first].join('/')
  const available = new Map<string, Record<Result, number>>()
  for (const group of matchups.groups) {
    if (!validMatchup(group) || available.has(keyFor(group))) return false
    available.set(keyFor(group), { ...group })
    for (const key of results) {
      if (!Number.isSafeInteger(group[key]) || group[key] < 0 || group[key] > remaining[key]) return false
      remaining[key] -= group[key]
      limit -= group[key]
    }
  }
  // Each recent result must have a matching outcome left in its own group.
  if (limit < 0) return false
  for (const row of matchups.recent) {
    if (!validMatchup(row) || !results.includes(row.outcome)) return false
    const group = available.get(keyFor(row))
    if (!group || !group[row.outcome]) return false
    group[row.outcome]--
  }
  return true
}

function validDetails({ enabled, counts, matchups, versions }: History) {
  if (versions !== undefined && (typeof versions?.enabled !== 'boolean' || (versions.enabled && !enabled)
      || !Number.isSafeInteger(versions.recorded) || versions.recorded < 0
      || versions.recorded > results.reduce((n, key) => n + counts[key], 0))) return false
  return matchups === undefined || (typeof matchups?.enabled === 'boolean' && (!matchups.enabled || enabled)
    && validBreakdown(matchups, counts))
}

async function browserHistory(api: string, path: '' | '/version', body?: object): Promise<unknown> {
  const response = await fetch(api + '/api/tracker/history' + path, {
    headers: { 'X-Local-History': 'local', 'Content-Type': 'application/json' },
    cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(5000),
    ...(body === undefined ? {} : { method: 'POST', body: JSON.stringify(body) }),
  })
  if (!response.ok) throw new Error('History unavailable')
  return response.json()
}

async function requestHistory(api: string, enabled?: boolean, matchups?: boolean, versions?: boolean): Promise<History> {
  const bridge = window.hsCopilot
  let data
  if (!bridge) data = await browserHistory(api, '', enabled === undefined ? undefined : { enabled, matchups, versions })
  else if (versions !== undefined) data = await bridge.localHistory(true, undefined, versions)
  else if (matchups !== undefined) data = await bridge.localHistory(true, matchups)
  else data = await bridge.localHistory(enabled)
  const result = data as History
  if (typeof result?.enabled !== 'boolean' || typeof result.write_error !== 'boolean' ||
      (enabled !== undefined && result.enabled !== enabled) ||
      !outcomes.every(key => Number.isSafeInteger(result.counts?.[key]) && result.counts[key] >= 0) ||
      !Array.isArray(result.recent) || !result.recent.every(key => outcomes.includes(key)) ||
      !validDetails(result) || (matchups !== undefined && result.matchups?.enabled !== matchups)
      || (versions !== undefined && result.versions?.enabled !== versions)) {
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
  let canSetVersions = false
  let stopped = false
  async function request(enabled?: boolean, matchups?: boolean, versions?: boolean) {
    // A switch supersedes an in-flight poll. A poll never supersedes a switch.
    if (stopped || (enabled === undefined ? pending : !writable)) return
    const id = ++generation
    pending = true
    if (enabled !== undefined) {
      writable = false
      update('saving')
    }
    try {
      const history = await requestHistory(api, enabled, matchups, versions)
      if (id !== generation) return
      writable = true
      canSetMatchups = history.enabled && !!history.matchups
      canSetVersions = history.enabled && !!history.versions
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
    setVersions: (enabled: boolean) => canSetVersions ? request(true, undefined, enabled) : Promise.resolve(),
    stop() {
      stopped = true
      generation++
      clearInterval(timer)
    },
  }
}

type Filters = Record<keyof Matchup, string>
const all: Filters = { own: 'all', opponent: 'all', first: 'all' }

export function matchupStats(groups: Breakdown['groups'], filters: Filters) {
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

type VersionView = Breakdown | 'loading' | 'unavailable'

export function loadVersionHistory(api: string, deckstring: string, counts: History['counts'], recorded: number,
                                   update: (view: VersionView) => void) {
  let stopped = false
  async function read() {
    try {
      if (!isDeckCode(deckstring)) throw new Error('Invalid deck code')
      const data = await (window.hsCopilot ? window.hsCopilot.versionHistory(deckstring)
        : browserHistory(api, '/version', { deckstring })) as Breakdown
      if (!validBreakdown(data, counts, recorded)) throw new Error('Invalid version results')
      if (!stopped) update(data)
    } catch {
      if (!stopped) update('unavailable')
    }
  }
  update('loading')
  void read()
  return () => { stopped = true }
}

function VersionResults({ api, deckstring, counts, recorded, filters }: {
  api: string; deckstring: string; counts: History['counts']; recorded: number; filters: Filters
}) {
  const [view, setView] = useState<VersionView>('loading')
  const [attempt, retry] = useState(0)
  // Existing associations are immutable. Only new results need another query.
  useEffect(() => loadVersionHistory(api, deckstring, counts, recorded, setView), [api, deckstring, recorded, attempt])
  if (view === 'loading') return <p role="status">正在读取该版本战绩</p>
  if (view === 'unavailable') return <div role="alert" className="notice">
    无法确认该版本战绩。<button className="ghost-btn" onClick={() => retry(attempt + 1)}>重试</button>
  </div>
  return <MatchupResults {...view} filters={filters} version />
}

function MatchupDetails({ api, history }: { api: string; history: History }) {
  const [filters, setFilters] = useState(all)
  const [library, setLibrary] = useState<SavedDeck[] | null>([])
  const [selected, select] = useState<SavedDeck>()
  const { versions, matchups } = history
  const supported = !!versions
  useEffect(() => {
    if (!supported) return
    return watchVersions(items => {
      setLibrary(items)
      select(old => old && items?.find(v => v.id === old.id && v.code === old.code && v.name === old.name))
    })
  }, [supported])
  return <details className="matchup-details">
    <summary>{versions ? '按套牌与对阵筛选' : '职业对阵与先后手'}</summary>
    {versions && <>
      {library?.length ? <label className="version-filter">
        本地套牌版本
        <select name="version" value={selected?.id ?? 'all'}
          onChange={e => select(library.find(v => String(v.id) === e.target.value))}>
          <option value="all">全部已保存的职业对阵</option>
          {library.map(v => <option key={v.id} value={v.id}>#{v.id} · {v.name}</option>)}
        </select>
      </label> : library
        ? <p className="muted">在「粘贴套牌码」保存版本后，即可按套牌查战绩。</p>
        : <p className="notice" role="alert">无法读取已存套牌，仅显示职业对阵。</p>}
      {selected && <p className="muted">模式、英雄及主备牌相同的版本共享战绩。未记录项显示未知。</p>}
    </>}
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
    {versions && selected
      ? <VersionResults key={selected.code + '/' + versions.recorded} api={api} deckstring={selected.code}
          counts={history.counts} recorded={versions.recorded} filters={filters} />
      : matchups && <MatchupResults {...matchups} filters={filters} />}
  </details>
}

function MatchupResults({ groups, recent, filters, version }: Breakdown & { filters: Filters; version?: boolean }) {
  const { totals, decisions, rate } = matchupStats(groups, filters)
  return <>
    <div role="status" className="matchup-stats">
      <strong>筛选胜率 {rate === null ? '—' : (rate * 100).toFixed(1) + '%'}</strong>
      <span>胜负共 {decisions} 局</span>
      <span>{results.map(key => labels[key] + ' ' + totals[key]).join(' · ')}</span>
    </div>
    {recent.length > 0
      ? <>
        <p className="muted">{version && '该版本'}最近 {recent.length} 局{version ? '' : '职业对阵'} · 不限职业与先后手</p>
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
      : <p className="muted">{version ? '暂无该版本战绩' : '暂无已保存的职业对阵'}</p>}
  </>
}

type Switch = (enabled: boolean) => void
export function HistoryCard({ api, view, onChange, onMatchups, onVersions }: {
  api: string; view: View; onChange: Switch; onMatchups: Switch; onVersions: Switch
}) {
  return <article className="history-card">
    <div className="history-heading">
      <h2><Trophy aria-hidden="true" />本地战绩</h2>
      <details className="history-settings">
        <summary>保存设置 · {typeof view === 'string' ? '待确认' : view.enabled ? '已开启' : '未开启'}</summary>
        {typeof view !== 'string' && <>
          <div className="history-options">
            <label className="tracker-switch">
              <input type="checkbox" checked={view.enabled} onChange={e => onChange(e.target.checked)} />
              保存基础战绩
            </label>
            {view.matchups && <label className="tracker-switch matchup-switch">
              <input type="checkbox" checked={view.matchups.enabled} disabled={!view.enabled}
                onChange={e => onMatchups(e.target.checked)} />
              同时保存职业与先后手
            </label>}
            {view.versions && <label className="tracker-switch version-switch">
              <input type="checkbox" checked={view.versions.enabled} disabled={!view.enabled}
                onChange={e => onVersions(e.target.checked)} />
              同时保存套牌版本
            </label>}
          </div>
          <p className="muted">完整对局自动去重，含启动时重读的日志。关闭后保留已有战绩。</p>
          {(view.matchups || view.versions) && <p className="muted">
            {!view.enabled && '需先开启基础战绩。'}附加信息只记录新保存的对局，已有战绩不补录。
            {view.versions && <>已关联 {view.versions.recorded} 局。</>}
          </p>}
        </>}
      </details>
    </div>
    {typeof view === 'string'
      ? <div role="status" className="notice">{view === 'unavailable' ? '无法确认保存设置，正在重试'
        : view === 'saving' ? '正在更新保存设置' : '正在读取本地战绩'}</div>
      : <>
        {view.write_error && <div role="alert" className="notice">有战绩未能写入，统计可能不完整</div>}
        <div className="history-overview">
          <div>
            <span>总胜率（胜负共 {view.counts.win + view.counts.loss} 局）</span>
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
        {(view.matchups || view.versions) && <MatchupDetails api={api} history={view} />}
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
  return <HistoryCard api={api} view={view} onChange={enabled => void watch.current?.setEnabled(enabled)}
    onMatchups={enabled => void watch.current?.setMatchups(enabled)}
    onVersions={enabled => void watch.current?.setVersions(enabled)} />
}
