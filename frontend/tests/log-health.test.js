import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { canAnalyze, LogHealth, logState } from '../src/logHealth'

const logs = { connected: true, status: 'live', last_event_at: 1000, stale_after_seconds: 30 }
const live = { log_status: logs, current_player: 'me', hero_health: 30, opponent_health: 1, state_revision: 0 }
const render = (online, status) => renderToStaticMarkup(React.createElement(LogHealth, { online, logs: status }))

describe('Power.log freshness', () => {
  beforeEach(() => { vi.useFakeTimers(); vi.setSystemTime(1000_000) })
  afterEach(() => vi.useRealTimers())

  it('shows service, log health and last event separately', () => {
    const html = render(true, logs)
    expect(html).toContain('服务已连接')
    expect(html).toContain('日志同步中')
    expect(html).toMatch(/最近事件 \d+:\d+:\d+/)
    expect(render(false, logs)).toContain('服务离线')
    expect(render(true, undefined)).toContain('日志未连接')
    expect(render(true, { ...logs, last_event_at: null })).toContain('最近事件 —')
  })

  it('keeps a confirmed finish distinct from a stalled game, including older snapshots', () => {
    const ended = { ...logs, ended: true }
    for (const now of [1000_000, 1030_000]) {
      vi.setSystemTime(now)
      const older = renderToStaticMarkup(React.createElement(LogHealth, {
        online: true, pure: true, logs, gameOver: true,
      }))
      for (const page of [older, render(true, ended), render(true, { ...ended, status: 'stale' })]) {
        expect(page).toContain('data-log="ended"')
        expect(page).toContain('本局已结束 · 等待下一局')
        expect(page).toMatch(/服务已连接 · 最近事件 [\d:]+/)
        expect(page).not.toMatch(/已停滞|同步中|战术建议已暂停/)
      }
      expect(canAnalyze({ ...live, log_status: ended })).toBe(false)
    }
    expect(logState(ended)).toBe('stale')
    expect(render(true, logs)).toContain('日志已停滞')
    expect(render(true, { ...logs, last_event_at: 1030 })).toContain('日志同步中')
  })

  it('prioritizes faults and missing connections over a previous finish', () => {
    const ended = { ...logs, ended: true }
    expect(render(false, ended)).toContain('服务离线')
    expect(render(true, { ...ended, connected: false })).toContain('日志未连接')
    expect(render(true, { ...ended, status: 'error' })).toContain('日志读取异常')
    expect(render(true, { ...ended, status: 'waiting' })).toContain('等待对局')
    expect(render(true, { ...logs, ended: 'true' })).toContain('同步中')
  })

  it('keeps a labeled live clock and spells out the last event when stale', () => {
    expect(render(true, logs)).toMatch(/<time aria-label="最近事件 [\d:]+" title="最近事件 [\d:]+">[\d:]+<\/time>/)
    const stale = renderToStaticMarkup(React.createElement(LogHealth, {
      online: true, pure: true, logs: { ...logs, status: 'stale' },
    }))
    expect(stale).toContain('data-log="stale"')
    expect(stale).toMatch(/日志已停滞 · 最近事件 [\d:]+/)
    expect(stale).not.toContain('战术建议')
  })

  it('condenses only live tracker status and keeps the full service, log and clock description', () => {
    const compact = props => renderToStaticMarkup(React.createElement(LogHealth, {
      online: true, pure: true, compact: true, logs, ...props,
    }))
    const html = compact({})
    const time = html.match(/同步中 <time>(\d{2}:\d{2}:\d{2})<\/time>/)[1]
    const detail = '服务已连接 · 日志同步中 · 最近事件 ' + time
    expect(html).toContain(`aria-label="${detail}"`)
    expect(html).toContain(`title="${detail}"`)
    expect(compact({ now: 1030_000 })).toContain('服务已连接 · 日志已停滞 · 最近事件')
    expect(compact({ online: false })).toContain('服务离线 · 日志未连接 · 最近事件')
    expect(compact({ logs: { ...logs, status: 'error' } })).toContain('日志读取异常 · 最近事件')
    expect(compact({ pure: false })).toContain('服务已连接 · 日志同步中 · <time')
  })

  it('disables analysis at the deadline even when snapshots keep arriving', () => {
    expect(canAnalyze(live)).toBe(true)
    vi.advanceTimersByTime(30_000)
    expect(logState(logs)).toBe('stale')
    expect(canAnalyze(live)).toBe(false)
    expect(render(true, logs)).toContain('日志已停滞')
    expect(canAnalyze({ ...live, log_status: { ...logs, last_event_at: 1030 } })).toBe(true)
  })

  it('explains an unbound opening without enabling live features or losing the event clock', () => {
    const opening = { ...logs, status: 'waiting', wait_reason: 'perspective' }
    const html = renderToStaticMarkup(React.createElement(LogHealth, { online: true, logs: opening, pure: true }))
    expect(html).toContain('data-log="waiting"')
    expect(html).toContain('已读到对局 · 等待确认己方')
    expect(html).toMatch(/服务已连接 · 最近事件 [\d:]+/)
    expect(html).not.toMatch(/等待对局|战术建议/)
    expect(canAnalyze({ ...live, log_status: opening })).toBe(false)
    expect(render(true, opening)).toContain('战术建议已暂停')
    vi.advanceTimersByTime(30_000)
    expect(render(true, opening)).toContain('日志已停滞')
    expect(render(true, opening)).not.toContain('等待确认己方')
  })

  it('requires an explicit, connected perspective wait with a timestamp', () => {
    const opening = { ...logs, status: 'waiting', wait_reason: 'perspective' }
    expect(render(false, opening)).toContain('服务离线 · 日志未连接')
    for (const change of [{ connected: false }, { last_event_at: null }, { wait_reason: undefined },
      { wait_reason: 'other' }, { status: 'live' }, { status: 'error' }, { status: 'stale' }]) {
      expect(render(true, { ...opening, ...change })).not.toContain('等待确认己方')
    }
    expect(render(true, { ...opening, wait_reason: undefined })).toContain('等待对局')
  })

  it.each(['waiting', 'disconnected', 'error', 'stale'])('blocks shortcuts and suggestions when %s', status => {
    const log_status = { ...logs, status }
    expect(canAnalyze({ ...live, log_status })).toBe(false)
    expect(render(true, log_status)).toContain('战术建议已暂停')
  })

  it('fails closed without a live game or a timestamp', () => {
    expect(canAnalyze({})).toBe(false)
    expect(canAnalyze({ ...live, log_status: { ...logs, last_event_at: null } })).toBe(false)
    expect(canAnalyze({ ...live, log_status: { ...logs, connected: false } })).toBe(false)
  })

  it.each([
    { current_player: 'unknown' }, { current_player: 'opponent' }, { current_player: undefined },
    { hero_health: 0 }, { opponent_health: -1 }, { hero_health: undefined }, { opponent_health: '30' },
    { game_over: true }, { tracker_only: true }, { state_revision: undefined },
  ])('requires a stamped, playable own turn for %j', change => {
    expect(canAnalyze({ ...live, ...change })).toBe(false)
  })
})
