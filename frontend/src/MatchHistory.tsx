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
const periods = { night: '凌晨 00–06', morning: '上午 06–12', afternoon: '下午 12–18', evening: '晚上 18–24' }
const formats = { standard: '标准', wild: '狂野', classic: '经典', twist: '幻变' }
const gameTypes = { ranked: '天梯排位', casual: '休闲', arena: '竞技场', brawl: '乱斗', vs_ai: '人机', friendly: '好友对战' }
type Result = typeof results[number]
type Matchup = { own: keyof typeof classes | null; opponent: keyof typeof classes | null; first: boolean | null }
type Breakdown = {
  groups: (Matchup & Record<Result, number>)[]
  recent: (Matchup & { outcome: Result; session_day?: string | null; period?: keyof typeof periods | null })[]
}
type History = {
  enabled: boolean
  counts: Record<Outcome, number>
  win_rate: number | null
  recent: Outcome[]
  write_error: boolean
  matchups?: Breakdown & { enabled: boolean }
  versions?: { enabled: boolean; recorded: number }
  times?: { enabled: boolean; recorded: number }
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

function validDetails({ enabled, counts, matchups, versions, times }: History) {
  const games = results.reduce((n, key) => n + counts[key], 0)
  for (const setting of [versions, times]) {
    if (setting !== undefined && (typeof setting?.enabled !== 'boolean' || (setting.enabled && !enabled)
        || !Number.isSafeInteger(setting.recorded) || setting.recorded < 0 || setting.recorded > games)) return false
  }
  return matchups === undefined || (typeof matchups?.enabled === 'boolean' && (!matchups.enabled || enabled)
    && validBreakdown(matchups, counts))
}

async function browserHistory(api: string, path: '' | '/version' | '/filter', body?: object): Promise<unknown> {
  const response = await fetch(api + '/api/tracker/history' + path, {
    headers: { 'X-Local-History': 'local', 'Content-Type': 'application/json' },
    cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(5000),
    ...(body === undefined ? {} : { method: 'POST', body: JSON.stringify(body) }),
  })
  if (!response.ok) throw new Error('History unavailable')
  return response.json()
}

async function requestHistory(api: string, enabled?: boolean, matchups?: boolean, versions?: boolean,
                              times?: boolean): Promise<History> {
  const bridge = window.hsCopilot
  let data
  if (!bridge) data = await browserHistory(api, '', enabled === undefined ? undefined : { enabled, matchups, versions, times })
  else if (times !== undefined) data = await bridge.localHistory(true, undefined, undefined, times)
  else if (versions !== undefined) data = await bridge.localHistory(true, undefined, versions)
  else if (matchups !== undefined) data = await bridge.localHistory(true, matchups)
  else data = await bridge.localHistory(enabled)
  const result = data as History
  if (typeof result?.enabled !== 'boolean' || typeof result.write_error !== 'boolean' ||
      (enabled !== undefined && result.enabled !== enabled) ||
      !outcomes.every(key => Number.isSafeInteger(result.counts?.[key]) && result.counts[key] >= 0) ||
      !Array.isArray(result.recent) || !result.recent.every(key => outcomes.includes(key)) ||
      !validDetails(result) || (matchups !== undefined && result.matchups?.enabled !== matchups)
      || (versions !== undefined && result.versions?.enabled !== versions)
      || (times !== undefined && result.times?.enabled !== times)) {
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
  let canSetTimes = false
  let stopped = false
  async function request(enabled?: boolean, matchups?: boolean, versions?: boolean, times?: boolean) {
    // A switch supersedes an in-flight poll. A poll never supersedes a switch.
    if (stopped || (enabled === undefined ? pending : !writable)) return
    const id = ++generation
    pending = true
    if (enabled !== undefined) {
      writable = false
      update('saving')
    }
    try {
      const history = await requestHistory(api, enabled, matchups, versions, times)
      if (id !== generation) return
      writable = true
      canSetMatchups = history.enabled && !!history.matchups
      canSetVersions = history.enabled && !!history.versions
      canSetTimes = history.enabled && !!history.times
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
    setTimes: (enabled: boolean) => canSetTimes ? request(true, undefined, undefined, enabled) : Promise.resolve(),
    stop() {
      stopped = true
      generation++
      clearInterval(timer)
    },
  }
}

type Filters = Record<keyof Matchup, string>
const all: Filters = { own: 'all', opponent: 'all', first: 'all' }
const anyTime = { since: '', until: '', period: 'all' }
const anyMode = { format: 'all', game_type: 'all' }

export function opponentMatrix(groups: Breakdown['groups'], filters: Filters) {
  const byOpp = new Map<string, { opponent: keyof typeof classes | null; win: number; loss: number; tie: number; unknown: number }>()
  for (const group of groups) {
    if (!matches(group, filters)) continue
    const key = group.opponent ?? 'unknown'
    const row = byOpp.get(key) ?? { opponent: group.opponent, win: 0, loss: 0, tie: 0, unknown: 0 }
    row.win += group.win
    row.loss += group.loss
    row.tie += group.tie
    row.unknown += group.unknown
    byOpp.set(key, row)
  }
  return [...byOpp.values()]
    .map(row => {
      const decisions = row.win + row.loss
      return { ...row, total: decisions + row.tie + row.unknown, decisions, rate: decisions ? row.win / decisions : null }
    })
    .filter(row => row.total > 0)
    .sort((a, b) => b.total - a.total || (b.rate ?? -1) - (a.rate ?? -1))
}

export function buildHistoryCsv(groups: Breakdown['groups'], filters: Filters) {
  const header = '己方职业,对方职业,先后手,胜,负,平,未知,胜率'
  const lines = [header]
  for (const group of groups) {
    if (!matches(group, filters)) continue
    const decisions = group.win + group.loss
    const rate = decisions ? `${(group.win / decisions * 100).toFixed(1)}%` : ''
    lines.push([
      group.own ? classes[group.own] : '未知',
      group.opponent ? classes[group.opponent] : '未知',
      group.first === null ? '未知' : group.first ? '先手' : '后手',
      group.win, group.loss, group.tie, group.unknown, rate,
    ].join(','))
  }
  return '\ufeff' + lines.join('\n')
}

function matches(row: Matchup, filters: Partial<Filters>) {
  const order = row.first === null ? 'unknown' : row.first ? 'first' : 'second'
  return (!filters.own || filters.own === 'all' || filters.own === (row.own ?? 'unknown'))
    && (!filters.opponent || filters.opponent === 'all' || filters.opponent === (row.opponent ?? 'unknown'))
    && (!filters.first || filters.first === 'all' || filters.first === order)
}

export function matchupStats(groups: Breakdown['groups'], filters: Filters) {
  const totals = { win: 0, loss: 0, tie: 0, unknown: 0 }
  for (const group of groups) {
    if (!matches(group, filters)) continue
    for (const key of results) totals[key] += group[key]
  }
  const decisions = totals.win + totals.loss
  return { totals, decisions, rate: decisions ? totals.win / decisions : null }
}

type VersionView = Breakdown | 'loading' | 'unavailable'

function validDay(value: unknown): value is string {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value) || value.startsWith('0000')) return false
  const date = new Date(value)
  return Number.isFinite(date.valueOf()) && date.toISOString().slice(0, 10) === value
}

function validSelection(data: Breakdown, history: History, query: Record<string, string>) {
  const { since, until, period, deckstring } = query
  const dated = !!(since || until || (period && period !== 'unknown'))
  const recorded = history.times?.recorded ?? 0
  const total = results.reduce((n, key) => n + history.counts[key], 0)
  const limit = Math.min(deckstring ? history.versions?.recorded ?? 0 : total,
    dated ? recorded : period === 'unknown' ? total - recorded : total)
  if (!validBreakdown(data, history.counts, limit) || !data.groups.every(row => matches(row, query))) return false
  const sample = data.groups.reduce((n, row) => n + row.win + row.loss + row.tie + row.unknown, 0)
  if (data.recent.length !== Math.min(sample, 10)) return false
  let timed = 0
  for (const row of data.recent) {
    const day = row.session_day
    if (day === null && row.period === null && !dated) continue
    if (!validDay(day) || (since && day < since) || (until && day > until)
        || typeof row.period !== 'string' || !Object.keys(periods).includes(row.period)
        || (period && row.period !== period)) return false
    timed++
  }
  return timed <= recorded && data.recent.length - timed <= total - recorded
}

export function loadFilteredHistory(api: string, query: Record<string, string>, history: History,
                                    update: (view: VersionView) => void) {
  return loadBreakdown(async () => {
    if (query.deckstring !== undefined && !isDeckCode(query.deckstring)) throw new Error('Invalid deck code')
    const data = await (window.hsCopilot ? window.hsCopilot.filteredHistory(query)
      : browserHistory(api, '/filter', query)) as Breakdown
    if (!validSelection(data, history, query)) throw new Error('Invalid filtered results')
    return data
  }, update)
}

export function loadVersionHistory(api: string, deckstring: string, counts: History['counts'], recorded: number,
                                   update: (view: VersionView) => void) {
  return loadBreakdown(async () => {
    if (!isDeckCode(deckstring)) throw new Error('Invalid deck code')
    const data = await (window.hsCopilot ? window.hsCopilot.versionHistory(deckstring)
      : browserHistory(api, '/version', { deckstring })) as Breakdown
    if (!validBreakdown(data, counts, recorded)) throw new Error('Invalid version results')
    return data
  }, update)
}

function loadBreakdown(fetchData: () => Promise<Breakdown>, update: (view: VersionView) => void) {
  let stopped = false
  async function read() {
    try {
      const data = await fetchData()
      if (!stopped) update(data)
    } catch {
      if (!stopped) update('unavailable')
    }
  }
  update('loading')
  void read()
  return () => { stopped = true }
}

function FilteredResults({ api, query, history }: { api: string; query: Record<string, string>; history: History }) {
  const [view, setView] = useState<VersionView>('loading')
  const [attempt, retry] = useState(0)
  // The parent keys this component by query and counters, not the polling response object.
  useEffect(() => loadFilteredHistory(api, query, history, setView), [api, attempt])
  if (view === 'loading') return <p role="status">正在筛选战绩</p>
  if (view === 'unavailable') return <div role="alert" className="notice">
    无法确认筛选结果。<button className="ghost-btn" onClick={() => retry(attempt + 1)}>重试</button>
  </div>
  return <MatchupResults {...view} filters={all} timed />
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
  const [time, setTime] = useState(anyTime)
  const [mode, setMode] = useState(anyMode)
  const [dateReset, resetDates] = useState(0)
  const [open, setOpen] = useState(false)
  const [library, setLibrary] = useState<SavedDeck[] | null>([])
  const [selected, select] = useState<SavedDeck>()
  const { versions, matchups, times } = history
  const timed = times && (times.enabled || times.recorded > 0)
  const supportsModeFilter = Boolean(times)
  const hasModeFilter = supportsModeFilter && (mode.game_type !== 'all' || mode.format !== 'all')
  const useServerFilter = Boolean(timed || hasModeFilter)
  const query = Object.fromEntries(Object.entries({ ...filters, ...time, ...mode })
    .filter(([, value]) => value && value !== 'all'))
  if (selected) query.deckstring = selected.code
  const dateError = [time.since, time.until].some(value => value && !validDay(value))
    ? '请补全日期或清空筛选。'
    : time.until && time.since > time.until ? '起始日期不能晚于结束日期。' : ''
  function changeDay(key: 'since' | 'until', input: HTMLInputElement) {
    // An unfinished native date has an empty value, just like a deliberately cleared input.
    const value = input.validity.valid ? input.value : 'invalid'
    setTime(previous => ({ ...previous, [key]: value }))
  }
  const supported = !!versions
  useEffect(() => {
    if (!supported) return
    return watchVersions(items => {
      setLibrary(items)
      select(old => old && items?.find(v => v.id === old.id && v.code === old.code && v.name === old.name))
    })
  }, [supported])
  return <details className="matchup-details" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>{timed ? '按时间、套牌与对阵筛选' : versions ? '按套牌与对阵筛选' : '职业对阵与先后手'}</summary>
    {timed && <>
      <p className="muted">筛选全部非观战战绩。日期按日志会话开始日，跨午夜仍归原会话。时段按结算时钟。</p>
      <div className="matchup-filters history-time">
        {(['since', 'until'] as const).map(key => <label key={key}>
          {key === 'since' ? '会话日期从' : '会话日期至'}
          <input key={dateReset} type="date" name={key} min="0001-01-01" max="9999-12-31"
            disabled={time.period === 'unknown'} onInput={e => changeDay(key, e.currentTarget)}
            onBlur={e => changeDay(key, e.currentTarget)} />
        </label>)}
        <label>结算时段
          <select name="period" value={time.period} onChange={e => setTime({ ...time, period: e.target.value })}>
            <option value="all">全部</option>
            {Object.entries(periods).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            <option value="unknown" disabled={!!(time.since || time.until)}>未记录时间</option>
          </select>
        </label>
      </div>
    </>}
    {versions && <>
      {library?.length ? <label className="version-filter">
        本地套牌版本
        <select name="version" value={selected?.id ?? 'all'}
          onChange={e => select(library.find(v => String(v.id) === e.target.value))}>
          <option value="all">{timed ? '全部非观战战绩' : '全部已保存的职业对阵'}</option>
          {library.map(v => <option key={v.id} value={v.id}>#{v.id} · {v.name}</option>)}
        </select>
      </label> : library
        ? <p className="muted">在「粘贴套牌码」保存版本后，即可按套牌查战绩。</p>
        : <p className="notice" role="alert">无法读取已存套牌，暂不能按版本筛选。</p>}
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
      {supportsModeFilter && <>
        <label>模式
          <select name="game_type" value={mode.game_type} onChange={e => setMode({ ...mode, game_type: e.target.value })}>
            <option value="all">全部</option>
            {Object.entries(gameTypes).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
            <option value="unknown">未知</option>
          </select>
        </label>
        <label>赛制
          <select name="format" value={mode.format} onChange={e => setMode({ ...mode, format: e.target.value })}>
            <option value="all">全部</option>
            {Object.entries(formats).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
            <option value="unknown">未知</option>
          </select>
        </label>
      </>}
    </div>
    {useServerFilter && <button className="ghost-btn history-clear" disabled={!Object.keys(query).length}
      onClick={() => { select(undefined); setFilters(all); setTime(anyTime); setMode(anyMode); resetDates(n => n + 1) }}>清空筛选</button>}
    {useServerFilter ? dateError
      ? <p role="alert" className="notice">{dateError}</p>
      : open && <FilteredResults key={JSON.stringify([api, query, history.counts, times?.recorded, versions?.recorded])}
          api={api} query={query} history={history} />
      : versions && selected
      ? <VersionResults key={selected.code + '/' + versions.recorded} api={api} deckstring={selected.code}
          counts={history.counts} recorded={versions.recorded} filters={filters} />
      : matchups && <MatchupResults {...matchups} filters={filters} />}
  </details>
}

function MatchupResults({ groups, recent, filters, version, timed }: Breakdown & {
  filters: Filters; version?: boolean; timed?: boolean
}) {
  const { totals, decisions, rate } = matchupStats(groups, filters)
  const matrix = opponentMatrix(groups, filters)
  function downloadCsv() {
    const csv = buildHistoryCsv(groups, filters)
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = 'hs-copilot-matchups.csv'
    link.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
  return <>
    <div role="status" className="matchup-stats">
      <strong>筛选胜率 {rate === null ? '—' : (rate * 100).toFixed(1) + '%'}</strong>
      <span>{timed && <>匹配 {decisions + totals.tie + totals.unknown} 局 · </>}胜负共 {decisions} 局</span>
      <span>{results.map(key => labels[key] + ' ' + totals[key]).join(' · ')}</span>
      {matrix.length > 0 && <button type="button" className="ghost-btn export-csv" onClick={downloadCsv}>导出 CSV</button>}
    </div>
    {matrix.length > 1 && <details className="matchup-matrix">
      <summary>按对手职业胜率表（{matrix.length} 组）</summary>
      <table>
        <thead><tr><th>对手职业</th><th>胜 / 负</th><th>胜率</th></tr></thead>
        <tbody>{matrix.map(row => <tr key={row.opponent ?? 'unknown'}>
          <td>{row.opponent ? classes[row.opponent] : '未知'}</td>
          <td>{row.win} / {row.loss}{row.tie > 0 ? ` (${row.tie}平)` : ''}</td>
          <td>{row.rate === null ? '—' : `${(row.rate * 100).toFixed(1)}%`}</td>
        </tr>)}</tbody>
      </table>
    </details>}
    {recent.length > 0
      ? <>
        <p className="muted">{timed ? <>最近匹配 {recent.length} 局 · 按保存顺序</>
          : <>{version && '该版本'}最近 {recent.length} 局{version ? '' : '职业对阵'} · 不限职业与先后手</>}</p>
        <ol className="matchup-recent">
          {recent.map((row, i) => <li key={i} data-outcome={row.outcome}>
            <strong>{labels[row.outcome]}</strong>
            <span>{row.own ? classes[row.own] : '未知'}</span>
            对
            <span>{row.opponent ? classes[row.opponent] : '未知'}</span>
            <span>{row.first === null ? '顺序未知' : row.first ? '先手' : '后手'}</span>
            {timed && <small>{row.period ? row.session_day + ' · ' + periods[row.period] : '未记录时间'}</small>}
          </li>)}
        </ol>
      </>
      : <p className="muted">{timed ? '没有符合条件的战绩' : version ? '暂无该版本战绩' : '暂无已保存的职业对阵'}</p>}
  </>
}

type Switch = (enabled: boolean) => void
export function HistoryCard({ api, view, onChange, onMatchups, onVersions, onTimes }: {
  api: string; view: View; onChange: Switch; onMatchups: Switch; onVersions: Switch; onTimes: Switch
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
            {view.times && <label className="tracker-switch time-switch">
              <input type="checkbox" checked={view.times.enabled} disabled={!view.enabled}
                onChange={e => onTimes(e.target.checked)} />
              同时保存会话开始日与结算时段
            </label>}
          </div>
          <p className="muted">完整对局自动去重，含启动时重读的日志。关闭后保留已有战绩。</p>
          {(view.matchups || view.versions || view.times) && <p className="muted">
            {!view.enabled && '需先开启基础战绩。'}附加信息只记录新保存的对局，已有战绩不补录。
            {view.versions && <>已关联 {view.versions.recorded} 局。</>}
            {view.times && <>已记录时间 {view.times.recorded} 局，每段 6 小时。</>}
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
        {(view.matchups || view.versions || view.times) && <MatchupDetails api={api} history={view} />}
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
    onVersions={enabled => void watch.current?.setVersions(enabled)}
    onTimes={enabled => void watch.current?.setTimes(enabled)} />
}
