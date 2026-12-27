import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import { HistoryCard, loadFilteredHistory, loadVersionHistory, matchupStats, watchHistory } from '../src/MatchHistory'

const data = {
  enabled: false, write_error: false, win_rate: 0.75,
  counts: { win: 3, loss: 1, tie: 2, unknown: 1, spectator: 1 },
  recent: ['tie', 'spectator', 'unknown', 'win', 'loss'],
}
const game = { own: 'MAGE', opponent: 'WARRIOR', first: true }
const group = { ...game, win: 2, loss: 1, tie: 1, unknown: 0 }
const matchups = {
  enabled: false,
  groups: [group, { ...group, first: false, win: 1, loss: 0, tie: 0 },
    { own: 'DEATHKNIGHT', opponent: null, first: null, win: 0, loss: 0, tie: 1, unknown: 1 }],
  recent: [{ ...game, outcome: 'win' }, { own: 'DEATHKNIGHT', opponent: null, first: null, outcome: 'unknown' }],
}
const render = view => renderToStaticMarkup(React.createElement(HistoryCard, { view, onChange: vi.fn() }))
const tick = (ms = 0) => vi.advanceTimersByTimeAsync(ms)
let history

function setup(localHistory, fetch = vi.fn()) {
  vi.useFakeTimers()
  vi.stubGlobal('window', localHistory ? { hsCopilot: { localHistory } } : {})
  vi.stubGlobal('fetch', fetch)
  const views = []
  history = watchHistory('http://127.0.0.1:8765', view => views.push(view))
  return views
}

afterEach(() => {
  history?.stop()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('keeps previous records when disabled and counts only wins and losses in the denominator', () => {
  const html = render(data)
  expect(html).not.toContain('checked=')
  expect(html).toContain('胜负共 4 局')
  expect(html).toContain('75.0%')
  expect(html).toContain('胜 3 · 负 1 · 平 2 · 未知 1 · 观战 1')
  expect(html).toContain('平 · 观战 · 未知 · 胜 · 负')
  expect(html).toContain('新 → 旧')
  expect([...html.matchAll(/data-outcome="(\w+)">([^<]+)/g)].map(m => m.slice(1))).toEqual([
    ['tie', '平'], ['spectator', '观战'], ['unknown', '未知'], ['win', '胜'], ['loss', '负'],
  ])
  const noDecisions = render({ ...data, enabled: true, write_error: true, win_rate: null,
    counts: { ...data.counts, win: 0, loss: 0 }, recent: ['tie', 'unknown'] })
  expect(noDecisions).toContain('checked=')
  expect(noDecisions).toContain('未能写入')
  expect(noDecisions).toContain('—')
  expect(noDecisions).not.toContain('%')
})

it('uses the desktop bridge, ignores a late poll and serializes writes', async () => {
  let oldRead, finish
  const bridge = vi.fn().mockResolvedValueOnce(data)
    .mockImplementationOnce(() => new Promise(resolve => { oldRead = resolve }))
    .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  const views = setup(bridge)
  await tick(5000)
  const change = history.setEnabled(true)
  await history.setEnabled(false)
  await tick(5000)
  expect(views.at(-1)).toBe('saving')
  expect(bridge.mock.calls).toEqual([[undefined], [undefined], [true]])
  finish({ ...data, enabled: true })
  await change
  oldRead(data)
  await tick()
  expect(views.at(-1).enabled).toBe(true)
  expect(fetch).not.toHaveBeenCalled()
  history.stop()
  await tick(5000)
  expect(bridge).toHaveBeenCalledTimes(3)
})

it('sends explicit local headers on browser reads and writes, without optimistic toggles', async () => {
  const fetch = vi.fn().mockResolvedValueOnce({ ok: true, json: async () => data })
    .mockResolvedValueOnce({ ok: false })
    .mockResolvedValueOnce({ ok: true, json: async () => ({ ...data, enabled: true }) })
  const views = setup(undefined, fetch)
  await tick()
  await history.setEnabled(true)
  expect(views.at(-1)).toBe('unavailable')
  expect(render(views.at(-1))).not.toContain('checkbox')
  await tick(5000)
  expect(views.at(-1).enabled).toBe(true)
  for (const [url, init] of fetch.mock.calls) {
    expect(url).toBe('http://127.0.0.1:8765/api/tracker/history')
    expect(init.headers['X-Local-History']).toBe('local')
  }
  expect(fetch.mock.calls[1][1]).toMatchObject({ method: 'POST', body: '{"enabled":true}' })
})

it('refuses malformed outcomes, a biased denominator and mismatched write replies', async () => {
  const bridge = vi.fn().mockResolvedValueOnce({ ...data, recent: ['private'] })
    .mockResolvedValueOnce({ ...data, win_rate: 3 / 8 }).mockResolvedValue(data)
  const views = setup(bridge)
  await tick(5000)
  expect(views).toEqual(['loading', 'unavailable', 'unavailable'])
  await tick(5000)
  expect(views.at(-1)).toEqual(data)
  await history.setEnabled(true)
  expect(views.at(-1)).toBe('unavailable')
})

it('keeps the breakdown readable after disabling storage and supports pre-matchup servers', () => {
  expect(render(data)).not.toContain('matchup-switch')
  const html = render({ ...data, matchups })
  expect(html).toMatch(/matchup-switch"><input[^>]*disabled=/)
  expect(html).toContain('只记录新保存的对局')
  expect(html).toContain('胜率 75.0%')
  expect(html).toContain('最近 2 局职业对阵')
  expect(html).toMatch(/data-outcome="win"><strong>胜.*法师.*战士.*先手/)
  expect(html).toMatch(/data-outcome="unknown"><strong>未知.*死亡骑士.*未知.*顺序未知/)
  expect(html.match(/value="unknown"/g)).toHaveLength(3)
  const empty = render({ ...data, enabled: true, matchups: { enabled: true, groups: [], recent: [] } })
  expect(empty).toContain('暂无已保存的职业对阵')
  expect(empty).toContain('胜率 —')
  expect(empty).toContain('胜负共 0 局')
})

it('combines all three filters, treats unknown separately and excludes ties from the denominator', () => {
  const stats = filters => matchupStats(matchups.groups, { own: 'all', opponent: 'all', first: 'all', ...filters })
  expect(stats({ own: 'MAGE', opponent: 'WARRIOR', first: 'first' })).toEqual({
    totals: { win: 2, loss: 1, tie: 1, unknown: 0 }, decisions: 3, rate: 2 / 3,
  })
  expect(stats({ first: 'second' })).toMatchObject({ decisions: 1, rate: 1 })
  expect(stats({ opponent: 'unknown', first: 'unknown' })).toEqual({
    totals: { win: 0, loss: 0, tie: 1, unknown: 1 }, decisions: 0, rate: null,
  })
  expect(stats({ own: 'HUNTER' })).toMatchObject({ decisions: 0, rate: null })
  expect(stats({ opponent: 'DRUID' })).toMatchObject({ decisions: 0, rate: null })
})

it('requires confirmed basic consent, then ignores stale polls and verifies the separate opt-in', async () => {
  const basic = { ...data, enabled: true, matchups }
  const full = { ...basic, matchups: { ...matchups, enabled: true } }
  let delayed
  const bridge = vi.fn().mockResolvedValueOnce({ ...data, matchups }).mockResolvedValueOnce(basic)
    .mockImplementationOnce(() => new Promise(resolve => { delayed = resolve })).mockResolvedValue(full)
  const views = setup(bridge)
  await tick()
  await history.setMatchups(true)
  expect(bridge).toHaveBeenCalledTimes(1)
  await history.setEnabled(true)
  await tick(5000)
  await history.setMatchups(true)
  delayed(basic)
  await tick()
  expect(bridge.mock.calls).toEqual([[undefined], [true], [undefined], [true, true]])
  expect(views.at(-1)).toEqual(full)
  await history.setMatchups(false)
  expect(bridge).toHaveBeenLastCalledWith(true, false)
  expect(views.at(-1)).toBe('unavailable')
})

it('writes matchup consent only on explicit browser requests', async () => {
  const basic = { ...data, enabled: true, matchups }
  const fetch = vi.fn().mockResolvedValueOnce({ ok: true, json: async () => basic })
    .mockResolvedValueOnce({ ok: true, json: async () => ({ ...basic, matchups: { ...matchups, enabled: true } }) })
  const views = setup(undefined, fetch)
  await tick()
  await history.setMatchups(true)
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({ enabled: true, matchups: true })
  expect(views.at(-1).matchups.enabled).toBe(true)
})

it.each([
  { groups: [{ ...group, own: 'private' }] }, { groups: [{ ...group, opponent: 'constructor' }] },
  { groups: [{ ...group, first: 1 }] }, { groups: [{ ...group, win: -1 }] },
  { groups: [group, group] }, { recent: [{ ...game, outcome: 'spectator' }] }, { enabled: true },
])('refuses malformed or inconsistent matchup data %o', async change => {
  const views = setup(vi.fn().mockResolvedValue({ ...data, matchups: { ...matchups, ...change } }))
  await tick()
  expect(views.at(-1)).toBe('unavailable')
})

const versions = { enabled: false, recorded: 4 }
const saved = { ...data, matchups, versions }
const byVersion = { groups: [group], recent: [{ ...game, outcome: 'win' }] }

const timed = { ...data, enabled: true, times: { enabled: true, recorded: 1 }, versions: { enabled: false, recorded: 1 } }
const day = '2024-02-29'
const row = { ...game, session_day: day, period: 'evening', outcome: 'win' }
const selection = { groups: [{ ...group, win: 1, loss: 0, tie: 0 }], recent: [row] }
const query = { since: day, until: day, period: 'evening', deckstring: 'AAECAQY=', own: 'MAGE', first: 'first' }

it('requires explicit and confirmed time consent, keeping old times available when saving is off', async () => {
  const disabled = { ...data, times: { enabled: false, recorded: 0 } }
  const bridge = vi.fn().mockResolvedValueOnce(disabled).mockResolvedValueOnce({ ...disabled, enabled: true })
    .mockResolvedValueOnce(timed).mockResolvedValueOnce(timed)
  const views = setup(bridge)
  await tick()
  await history.setTimes(true)
  expect(bridge).toHaveBeenCalledTimes(1)
  expect(render(views.at(-1))).not.toContain('name="period"')
  await history.setEnabled(true)
  await history.setTimes(true)
  expect(bridge).toHaveBeenLastCalledWith(true, undefined, undefined, true)
  expect(views.at(-1)).toEqual(timed)
  await history.setTimes(false)
  expect(views.at(-1)).toBe('unavailable')
  const html = render({ ...data, times: { enabled: false, recorded: 1 } })
  for (const item of ['name="since"', 'name="until"', 'name="period"', '跨午夜', '清空筛选']) {
    expect(html).toContain(item)
  }
})

it('rejects time counts larger than all non-spectator results', async () => {
  const views = setup(vi.fn().mockResolvedValue({ ...timed, times: { enabled: true, recorded: 8 } }))
  await tick()
  expect(views.at(-1)).toBe('unavailable')
})

it('drops late filtered responses and never falls back to unfiltered data or another transport', async () => {
  vi.useFakeTimers()
  let late
  const filteredHistory = vi.fn().mockImplementationOnce(() => new Promise(resolve => { late = resolve }))
    .mockResolvedValueOnce(selection).mockRejectedValueOnce(new Error('PRIVATE'))
  vi.stubGlobal('window', { hsCopilot: { filteredHistory } })
  vi.stubGlobal('fetch', vi.fn())
  const views = []
  const show = filters => loadFilteredHistory('', filters, timed, view => views.push(view))
  const cancel = show({ period: 'night' })
  cancel()
  show(query)
  await tick()
  late({ groups: [], recent: [] })
  await tick()
  expect(views).toEqual(['loading', 'loading', selection])
  show({})
  await tick()
  expect(views.slice(-2)).toEqual(['loading', 'unavailable'])
  expect(fetch).not.toHaveBeenCalled()
})

it('posts the combined selection locally and accepts undated or empty subsets', async () => {
  vi.useFakeTimers()
  vi.stubGlobal('window', {})
  const unknown = { ...selection, recent: [{ ...row, session_day: null, period: null }] }
  const fetch = vi.fn()
  vi.stubGlobal('fetch', fetch)
  for (const [filters, expected] of [[query, selection], [{ period: 'unknown' }, unknown],
    [{ since: '2026-01-01' }, { groups: [], recent: [] }]]) {
    fetch.mockResolvedValueOnce({ ok: true, json: async () => expected })
    const update = vi.fn()
    loadFilteredHistory('', filters, timed, update)
    await tick()
    expect(fetch).toHaveBeenLastCalledWith('/api/tracker/history/filter',
      expect.objectContaining({ method: 'POST', body: JSON.stringify(filters), cache: 'no-store' }))
    expect(update).toHaveBeenLastCalledWith(expected)
  }
})

it.each([
  { session_day: '2024-03-01' }, { session_day: '2024-02-28' }, { session_day: 'PRIVATE' },
  { period: 'night' }, { period: null }, { period: 'PRIVATE' }, { period: null, session_day: null },
  { first: false }, { own: 'ROGUE' },
])('rejects mismatched filtered result %#', async override => {
  vi.useFakeTimers()
  const changed = { ...selection, recent: [{ ...row, ...override }] }
  if (override.own || override.first === false) changed.groups = [{ ...selection.groups[0], ...override }]
  vi.stubGlobal('window', { hsCopilot: { filteredHistory: async () => changed } })
  const update = vi.fn()
  loadFilteredHistory('', query, timed, update)
  await tick()
  expect(update).toHaveBeenLastCalledWith('unavailable')
})

it('gates version consent on basic history and keeps the other opt-in independent', async () => {
  const basic = { ...saved, enabled: true }
  const both = { ...basic, matchups: { ...matchups, enabled: true }, versions: { ...versions, enabled: true } }
  const bridge = vi.fn().mockResolvedValueOnce(saved).mockResolvedValueOnce(basic)
    .mockResolvedValueOnce({ ...basic, matchups: both.matchups }).mockResolvedValueOnce(both)
    .mockResolvedValueOnce({ ...both, matchups }).mockResolvedValueOnce(saved)
  const views = setup(bridge)
  await tick()
  expect(render(data)).not.toContain('version-switch')
  const html = render(views.at(-1))
  const settings = html.match(/<details class="history-settings">.*?<\/details>/)?.[0]
  expect(settings).toContain('保存设置 · 未开启')
  expect(settings).toMatch(/version-switch"><input[^>]*disabled=/)
  expect(settings).toContain('已关联 4 局')
  expect(settings.match(/type="checkbox"/g)).toHaveLength(3)
  expect(html.replace(settings, '')).toContain('总胜率（胜负共 4 局）')
  expect(html.replace(settings, '')).toContain('筛选胜率 75.0%')
  await history.setVersions(true)
  expect(bridge).toHaveBeenCalledTimes(1)
  await history.setEnabled(true)
  await history.setMatchups(true)
  await history.setVersions(true)
  expect(bridge).toHaveBeenLastCalledWith(true, undefined, true)
  expect(views.at(-1)).toEqual(both)
  expect(render(views.at(-1))).toContain('保存设置 · 已开启')
  await history.setMatchups(false)
  expect(bridge).toHaveBeenLastCalledWith(true, false)
  expect(views.at(-1).versions.enabled).toBe(true)
  await history.setEnabled(false)
  expect(bridge).toHaveBeenLastCalledWith(false)
  expect(views.at(-1)).toEqual(saved)
})

it.each([
  { enabled: true, recorded: 1 }, { ...versions, recorded: -1 }, { ...versions, recorded: 8 },
  { ...versions, recorded: 1.5 }, { enabled: 0, recorded: 0 }, null,
])('rejects malformed version consent or counts %o', async invalid => {
  const views = setup(vi.fn().mockResolvedValue({ ...saved, versions: invalid }))
  await tick()
  expect(views.at(-1)).toBe('unavailable')
})

it('sends only the requested opt-in and one selected code to local browser endpoints', async () => {
  const basic = { ...saved, enabled: true }
  const fetch = vi.fn().mockResolvedValueOnce({ ok: true, json: async () => basic })
    .mockResolvedValueOnce({ ok: true, json: async () => basic })
    .mockResolvedValueOnce({ ok: true, json: async () => byVersion })
  const views = setup(undefined, fetch)
  await tick()
  await history.setVersions(true)
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({ enabled: true, versions: true })
  expect(views.at(-1)).toBe('unavailable') // server did not confirm the requested setting
  const update = vi.fn()
  loadVersionHistory('http://127.0.0.1:8765', 'AAECAQY=', data.counts, 4, update)
  await tick()
  expect(fetch).toHaveBeenLastCalledWith('http://127.0.0.1:8765/api/tracker/history/version', expect.objectContaining({
    body: '{"deckstring":"AAECAQY="}', method: 'POST', redirect: 'error', cache: 'no-store',
    headers: expect.objectContaining({ 'X-Local-History': 'local' }),
  }))
  expect(update).toHaveBeenLastCalledWith(byVersion)
})

it('drops the earlier selection even when desktop replies arrive in reverse order', async () => {
  vi.useFakeTimers()
  let late
  const versionHistory = vi.fn().mockImplementationOnce(() => new Promise(resolve => { late = resolve }))
    .mockResolvedValueOnce(byVersion).mockRejectedValueOnce(new Error('PRIVATE'))
  vi.stubGlobal('window', { hsCopilot: { versionHistory } })
  vi.stubGlobal('fetch', vi.fn())
  const views = []
  const show = code => loadVersionHistory('', code, data.counts, 4, v => views.push(v))
  const cancel = show('AAECAQY=')
  cancel()
  show('AAECAQg=')
  await tick()
  late({ groups: [], recent: [] })
  await tick()
  expect(views).toEqual(['loading', 'loading', byVersion])
  expect(versionHistory.mock.calls).toEqual([['AAECAQY='], ['AAECAQg=']])
  expect(matchupStats(views.at(-1).groups, { own: 'MAGE', opponent: 'WARRIOR', first: 'first' }))
    .toMatchObject({ decisions: 3, rate: 2 / 3 })
  show('AAECAQY=')
  await tick()
  expect(views.slice(-2)).toEqual(['loading', 'unavailable'])
  expect(fetch).not.toHaveBeenCalled()
})

it('rejects unsafe codes and version data exceeding consent or containing invalid details', async () => {
  vi.useFakeTimers()
  const versionHistory = vi.fn().mockResolvedValueOnce(byVersion)
    .mockResolvedValueOnce({ ...byVersion, recent: [{ ...game, outcome: 'spectator' }] })
    .mockResolvedValueOnce({ ...byVersion, groups: [{ ...group, own: 'PRIVATE' }] })
  vi.stubGlobal('window', { hsCopilot: { versionHistory } })
  const update = vi.fn()
  for (const [code, count] of [['# PRIVATE', 4], ['AAECAQY=', 3], ['AAECAQg=', 4], ['AAECAQY=', 4]]) {
    loadVersionHistory('', code, data.counts, count, update)
    await tick()
    expect(update).toHaveBeenLastCalledWith('unavailable')
  }
  expect(versionHistory).toHaveBeenCalledTimes(3)
})

it.each([
  { ...byVersion, groups: [] },
  { ...byVersion, recent: [{ ...game, first: false, outcome: 'win' }] },
  { ...byVersion, recent: [{ ...game, outcome: 'unknown' }] },
  { ...byVersion, recent: Array(2).fill({ ...game, outcome: 'loss' }) },
])('requires recent version outcomes to be accounted for by the matching group, case %#', async invalid => {
  vi.useFakeTimers()
  vi.stubGlobal('window', { hsCopilot: { versionHistory: vi.fn().mockResolvedValue(invalid) } })
  const update = vi.fn()
  loadVersionHistory('', 'AAECAQY=', data.counts, 4, update)
  await tick()
  expect(update).toHaveBeenLastCalledWith('unavailable')
})
