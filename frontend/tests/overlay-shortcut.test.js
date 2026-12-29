import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import { Overlay } from '../src/main'

// Run the overlay's subscription effect without a browser or an Electron host.
const effects = vi.hoisted(() => [])
vi.mock('react', async importOriginal => ({
  ...await importOriginal(),
  useEffect: effect => effects.push(effect),
}))

it('waits for a playable turn before startup and rechecks Alt+A on each snapshot', () => {
  let socket, shortcut, channel
  const fetch = vi.fn(() => new Promise(() => {}))
  vi.stubGlobal('fetch', fetch)
  vi.stubGlobal('BroadcastChannel', class {
    constructor() { channel = this }
    close() {}
  })
  vi.stubGlobal('WebSocket', class {
    constructor() { socket = this }
    close() {}
  })
  vi.stubGlobal('window', {
    clearTimeout, setTimeout, hsCopilot: { onAnalyze: callback => { shortcut = callback } },
  })
  const send = (change, target = socket) => target.onmessage({ data: JSON.stringify({
    current_player: 'me', hero_health: 2, opponent_health: 30, state_revision: 4,
    service_id: 'live', mode_epoch: 0, tracker_only: false,
    log_status: { status: 'live', connected: true, last_event_at: Date.now() / 1000, stale_after_seconds: 30 },
    ...change,
  }) })
  const cleanups = []
  try {
    const html = renderToStaticMarkup(React.createElement(Overlay))
    const header = html.match(/<header class="overlay-titlebar">(.+?)<\/header>/)[1]
    expect(Array.from(header.matchAll(/<button [^>]*aria-label="([^"]+)"/g), m => m[1])).toEqual([
      '开包保底', '打开控制台', '最小化悬浮窗', '隐藏悬浮窗', '关闭悬浮窗',
    ])
    expect(html.match(/data-log=/g)).toHaveLength(1)
    expect(html).toContain('服务离线 · 日志未连接')
    expect(html).toContain('纯记牌模式')
    expect(html).not.toContain('模型与战术建议已关闭')
    expect(html).not.toContain('重新分析')
    expect(html).not.toContain('本回合决策')
    for (const effect of effects) cleanups.push(effect())
    shortcut()
    send({ service_id: 'tracker-start', tracker_only: true, mode_epoch: 0 })
    shortcut()
    expect(fetch).not.toHaveBeenCalled()
    send({ current_player: 'unknown' })
    shortcut()
    send({ current_player: 'opponent' })
    shortcut()
    const previous = socket
    channel.onmessage({ data: 'invalidate' })
    expect(socket).not.toBe(previous)
    send({}, previous)
    shortcut()
    send({ tracker_only: true, mode_epoch: 2, state_revision: 7 })
    shortcut()
    expect(fetch).not.toHaveBeenCalled()
    send({ service_id: 'restarted' })
    expect(fetch).toHaveBeenCalledOnce()
    shortcut()
    expect(fetch).toHaveBeenCalledTimes(2)
    for (const change of [
      { current_player: 'opponent' }, { hero_health: 0 },
      { tracker_only: true, mode_epoch: 1, state_revision: 5 },
      {}, // A delayed older snapshot must not re-enable the shortcut.
    ]) {
      send({ service_id: 'restarted', ...change })
      shortcut()
    }
    send({ tracker_only: undefined })
    shortcut()
    socket.onclose()
    shortcut()
    expect(fetch).toHaveBeenCalledTimes(2)
  } finally {
    for (const cleanup of cleanups) cleanup?.()
    vi.unstubAllGlobals()
  }
})
