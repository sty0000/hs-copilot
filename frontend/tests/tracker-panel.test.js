import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { TrackerPanel } from '../src/TrackerPanel'
import { canAnalyze } from '../src/logHealth'
import { requestOverlayAnalysis } from '../src/main'

const tracker = {
  elapsed_seconds: 79, board_attack: [2, 5], fatigue: [0, 1],
  faces: { A: { name: '免费牌', cost: 0 }, B: { name: '随从', cost: 2 } },
  remaining_deck: { exact: true, draws: 3, cards: [
    { card_id: 'C', remaining: 1, next_draw: 0.25, within_draws: 0.75 },
    { card_id: 'B', remaining: 2, next_draw: 0.5, within_draws: 1 },
    { card_id: 'A', remaining: 1, next_draw: 0.25, within_draws: 0.75 },
  ] },
  held_cards: [{ turns: 3, source: 'returned', card_id: 'PRIVATE' }],
  own_played_counts: { A: 2 }, opponent_played_counts: { B: 1 },
  secret_slots: [{ candidates: ['attack', 'other'], excluded: ['spell'] }],
}
const html = (live, data = tracker) => renderToStaticMarkup(React.createElement(TrackerPanel, { tracker: data, live, turn: 5 }))
afterEach(() => vi.unstubAllGlobals())

describe('public overlay', () => {
  it('sorts zero cost first, unknown last and shows exact odds only on live logs', () => {
    const page = html(true)
    expect(page.indexOf('title="免费牌"')).toBeLessThan(page.indexOf('title="随从"'))
    expect(page.indexOf('title="随从"')).toBeLessThan(page.indexOf('title="C"'))
    expect(page).toContain('25.0%')
    expect(page).toContain('100.0%')
    expect(html(false)).not.toContain('%')
    expect(html(true, { remaining_deck: { ...tracker.remaining_deck, exact: false } })).not.toContain('%')
    expect(html(true, {})).toContain('等待可识别')
  })

  it('shows anonymous slots, public plays, counter pairs and trigger families', () => {
    const page = html(true)
    for (const label of ['01:19', '场攻 2 / 5', '疲劳 0 / 1', '3 回合 · 回手', '免费牌 ×2', '对方 · 随从', '已排除 施法必触发']) {
      expect(page).toContain(label)
    }
    expect(page).not.toContain('PRIVATE')
    expect(html(false)).not.toContain('01:19')
  })

  it('blocks every analysis mode in tracker-only mode before fetch', async () => {
    const state = { tracker_only: true, log_status: { status: 'live', connected: true, last_event_at: Date.now()/1000, stale_after_seconds: 30 } }
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)
    expect(canAnalyze(state)).toBe(false)
    for (const mode of [0, 1, 2, 3, 4]) await expect(requestOverlayAnalysis(mode, state)).rejects.toThrow('纯记牌')
    expect(fetch).not.toHaveBeenCalled()
  })
})
