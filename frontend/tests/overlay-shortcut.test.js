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
  let socket, shortcut
  const fetch = vi.fn(() => new Promise(() => {}))
  vi.stubGlobal('fetch', fetch)
  vi.stubGlobal('WebSocket', class {
    constructor() { socket = this }
    close() {}
  })
  vi.stubGlobal('window', {
    clearTimeout, setTimeout, hsCopilot: { onAnalyze: callback => { shortcut = callback } },
  })
  const send = change => socket.onmessage({ data: JSON.stringify({
    current_player: 'me', hero_health: 2, opponent_health: 30, state_revision: 4,
    log_status: { status: 'live', connected: true, last_event_at: Date.now() / 1000, stale_after_seconds: 30 },
    ...change,
  }) })
  const cleanups = []
  try {
    const html = renderToStaticMarkup(React.createElement(Overlay))
    expect(html).toMatch(/disabled=""[^>]*>重新分析/)
    for (const effect of effects) cleanups.push(effect())
    shortcut()
    send({ current_player: 'unknown' })
    shortcut()
    send({ current_player: 'opponent' })
    shortcut()
    expect(fetch).not.toHaveBeenCalled()
    send({})
    expect(fetch).toHaveBeenCalledOnce()
    shortcut()
    expect(fetch).toHaveBeenCalledTimes(2)
    for (const change of [{ tracker_only: true }, { current_player: 'opponent' }, { hero_health: 0 }]) {
      send(change)
      shortcut()
    }
    send({})
    socket.onclose()
    shortcut()
    expect(fetch).toHaveBeenCalledTimes(2)
  } finally {
    for (const cleanup of cleanups) cleanup?.()
    vi.unstubAllGlobals()
  }
})
