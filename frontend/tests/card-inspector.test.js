import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import { cardFace, FaceSummary } from '../src/CardInspector'
import { TrackerPanel } from '../src/TrackerPanel'

const face = { card_id: 'A', name: '试验随从', cost: 0, attack: 0, health: 5, durability: null,
  card_type: 'MINION', text: '[x]<b>战吼：</b><br/>抽一张牌。<img src="x">' }
const render = patch => renderToStaticMarkup(createElement(FaceSummary, { face: { ...face, ...patch } }))
afterEach(() => vi.unstubAllGlobals())

it('requests just the printed ID locally, with no entry in a query string', async () => {
  const signal = new AbortController().signal
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => face })))
  expect(await cardFace('A', signal)).toEqual(face)
  const [url, init] = fetch.mock.calls[0]
  expect(url).toBe('http://127.0.0.1:8765/api/knowledge/card-face')
  expect(init).toMatchObject({ method: 'POST', redirect: 'error', credentials: 'omit', cache: 'no-store', signal })
  expect(JSON.parse(init.body)).toEqual({ card_id: 'A' })
})

it('distinguishes a missing face from wrong IDs, incomplete rows or service failures', async () => {
  vi.stubGlobal('fetch', vi.fn()
    .mockResolvedValueOnce({ status: 404 })
    .mockResolvedValueOnce({ status: 500 })
    .mockResolvedValueOnce({ ok: true, json: async () => ({ ...face, card_id: 'B' }) })
    .mockResolvedValueOnce({ ok: true, json: async () => ({ ...face, cost: '0' }) })
    .mockResolvedValueOnce({ ok: true, json: async () => ({ ...face, health: undefined }) }))
  const request = () => cardFace('A', new AbortController().signal)
  expect(await request()).toBeNull()
  for (let i = 0; i < 4; i++) await expect(request()).rejects.toThrow()
})

it('renders escaped text, true zeros, and only present stats', () => {
  const html = render()
  expect(html).toContain('0 费')
  expect(html).toContain('攻击 0')
  expect(html).toContain('生命 5')
  expect(html).toContain('战吼：\n抽一张牌。')
  expect(html).toContain('&lt;img')
  expect(html).not.toMatch(/<img|\[x\]|耐久/)
  expect(render({ health: null, card_type: 'WEAPON', durability: 2 })).toContain('耐久 2')
  expect(render({ attack: null, health: null, cost: null, card_type: 'SPELL' })).not.toMatch(/攻击|生命|0 费/)
})

it('offers lookup on the deck and public plays, never on anonymous hand slots or by prefetch', () => {
  vi.stubGlobal('fetch', vi.fn())
  const tracker = {
    held_cards: [{ card_id: 'PRIVATE', source: 'deck', turns: 2 }],
    own_played_counts: { A: 2 }, opponent_played_counts: { B: 1 },
    remaining_deck: { exact: false, cards: [{ card_id: 'C', remaining: 1 }] },
  }
  const html = renderToStaticMarkup(createElement(TrackerPanel, { tracker, turn: 1, live: true }))
  expect(html.match(/class="card-label"/g)).toHaveLength(3)
  expect(html).not.toMatch(/PRIVATE|role="tooltip"/)
  expect(fetch).not.toHaveBeenCalled()
})
