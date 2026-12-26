import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import { HistoryCard, watchHistory } from '../src/MatchHistory'

const data = {
  enabled: false, write_error: false, win_rate: 0.75,
  counts: { win: 3, loss: 1, tie: 2, unknown: 1, spectator: 1 },
  recent: ['tie', 'spectator', 'unknown', 'win', 'loss'],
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
