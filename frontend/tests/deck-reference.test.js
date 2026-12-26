import { afterEach, expect, it, vi } from 'vitest'
import { deckReference } from '../src/deckReference'
import { currentReference } from '../src/MatchReference'
import { TrackerPanel } from '../src/TrackerPanel'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

const stamp = { service_id: 'a'.repeat(32), state_revision: 4 }
const select = { ...stamp, deckstring: 'AAECAQY=' }
const card = { card_id: 'A', remaining: 2, name: '镜像', cost: 0 }
const data = { ...stamp, active: true, eligible: true, reason: null, turn: 3, cards: [card] }
const cleared = { ...data, active: false, cards: [], state_revision: 5 }
const local = { location: { origin: 'http://127.0.0.1:5173' } }

afterEach(() => vi.unstubAllGlobals())

it('rejects a delayed response from an earlier revision or service', () => {
  expect(currentReference(stamp, data)).toBe(data)
  expect(currentReference(stamp, { ...data, state_revision: 5 })).toBeUndefined()
  expect(currentReference(stamp, { ...data, service_id: 'b'.repeat(32) })).toBeUndefined()
  expect(currentReference(stamp, { ...data, active: false })).toBeUndefined()
})

it('only shows a matching manual estimate, never logged odds or stale rows', () => {
  const tracker = {
    manual_reference: true, zone_counts: { own_deck: 2 },
    remaining_deck: { exact: true, cards: [{ card_id: 'LOGGED', remaining: 2, next_draw: 1, within_draws: 1 }] },
  }
  const render = props => renderToStaticMarkup(createElement(TrackerPanel,
    { tracker, turn: 3, reference: data, live: true, ...props }))
  const html = render()
  expect(html).toContain('本局手选')
  expect(html).toContain('镜像')
  expect(html).toContain('×2')
  expect(html).toContain('>0</')
  expect(html).not.toMatch(/LOGGED|下抽|%/)
  for (const props of [{ live: false }, { reference: undefined }, { reference: cleared },
    { tracker: { ...tracker, zone_counts: { own_deck: 3 } } },
    { reference: { ...data, eligible: false, reason: '套牌与本局不符' } }]) {
    expect(render(props)).not.toMatch(/LOGGED|镜像|下抽|%/)
  }
  expect(render({ tracker: { ...tracker, manual_reference: false } })).toContain('LOGGED')
})

it('reads, selects and withdraws through the desktop bridge without an HTTP fallback', async () => {
  const bridge = vi.fn().mockResolvedValueOnce({ ok: true, result: { ...data, active: false, cards: [] } })
    .mockResolvedValueOnce({ ok: true, result: data }).mockResolvedValueOnce({ ok: true, result: cleared })
    .mockRejectedValueOnce(new Error('PRIVATE'))
  vi.stubGlobal('window', { ...local, hsCopilot: { deckReference: bridge } })
  vi.stubGlobal('fetch', vi.fn())
  expect((await deckReference()).active).toBe(false)
  expect(await deckReference(select)).toEqual(data)
  const undo = { ...stamp, deckstring: null }
  expect(await deckReference(undo)).toEqual(cleared)
  await expect(deckReference()).rejects.toThrow('无法确认')
  expect(bridge.mock.calls).toEqual([[undefined], [select], [undo], [undefined]])
  expect(fetch).not.toHaveBeenCalled()
})

it.each(['http://localhost:5173', local.location.origin])('uses only fixed loopback from %s', async origin => {
  vi.stubGlobal('window', { location: { origin } })
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => data })))
  await deckReference()
  await deckReference(select)
  for (const [url, init] of fetch.mock.calls) {
    expect(url).toBe('http://127.0.0.1:8765/api/tracker/reference')
    expect(init).toMatchObject({
      redirect: 'error', cache: 'no-store', credentials: 'omit', referrerPolicy: 'no-referrer',
      headers: { 'Content-Type': 'application/json', 'X-Local-Reference': 'local' },
    })
    expect(init.signal).toBeInstanceOf(AbortSignal)
  }
  expect(fetch.mock.calls[0][1].body).toBeUndefined()
  expect(fetch.mock.calls[1][1]).toMatchObject({ method: 'POST', body: JSON.stringify(select) })
})

it('rejects other origins, raw exports, extra fields and invalid stamps before sending', async () => {
  vi.stubGlobal('fetch', vi.fn())
  for (const origin of ['null', 'file:', 'https://example.com', 'http://localhost:5174']) {
    vi.stubGlobal('window', { location: { origin } })
    await expect(deckReference(select)).rejects.toThrow()
  }
  vi.stubGlobal('window', local)
  for (const patch of [{ name: 'PRIVATE' }, { deckstring: '# note\n' + select.deckstring },
    { deckstring: 'A'.repeat(1025) }, { state_revision: -1 }, { service_id: '' }]) {
    await expect(deckReference({ ...select, ...patch })).rejects.toThrow()
  }
  expect(fetch).not.toHaveBeenCalled()
})

it('reports backend conflicts, masks unrelated errors and accepts suspended references without rows', async () => {
  vi.stubGlobal('window', local)
  const suspended = { ...data, eligible: false, reason: '日志已中断', cards: [] }
  vi.stubGlobal('fetch', vi.fn()
    .mockResolvedValueOnce({ ok: false, status: 409, json: async () => ({ detail: '局面已变化' }) })
    .mockResolvedValueOnce({ ok: false, status: 500, json: async () => ({ detail: 'PRIVATE' }) })
    .mockResolvedValueOnce({ ok: true, json: async () => suspended }))
  await expect(deckReference(select)).rejects.toThrow('局面已变化')
  await expect(deckReference()).rejects.toThrow('无法确认')
  expect(await deckReference()).toEqual(suspended)
})

it.each([
  { service_id: 'b'.repeat(32) }, { state_revision: 3 }, { turn: -1 }, { active: false, cards: [] },
  { eligible: false, reason: '待核实' }, { cards: [card, card] }, { cards: [null] },
  { cards: [{ ...card, remaining: 0 }] }, { cards: [{ ...card, remaining: 1.5 }] },
  { cards: [card, { ...card, card_id: 'B', remaining: 99 }] }, { cards: [{ ...card, cost: '0' }] },
])('rejects mismatched or malformed reference replies, case %#', async patch => {
  vi.stubGlobal('window', { hsCopilot: { deckReference: async () => ({ ok: true, result: { ...data, ...patch } }) } })
  await expect(deckReference(select)).rejects.toThrow('无法确认')
})
