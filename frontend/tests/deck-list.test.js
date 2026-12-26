import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import { TrackerPanel } from '../src/TrackerPanel'

function fixture(kinds = 15) {
  const size = kinds === 15 ? 22 : kinds
  const cards = Array.from({ length: kinds }, (_, i) => {
    const remaining = kinds === 15 && i % 2 ? 2 : 1
    return { card_id: 'C' + i, remaining, next_draw: remaining / size,
      within_draws: remaining === 2 ? 1 - 19 * 18 / (22 * 21) : 3 / size }
  })
  return {
    faces: Object.fromEntries(cards.slice(1).map(({ card_id }, i) =>
      [card_id, { name: '卡牌' + (i + 1), cost: kinds - 2 - i }])),
    remaining_deck: { exact: true, draws: 3, cards, deck_size: size },
    zone_counts: { own_deck: size, opponent_hand: 1 },
    held_cards: [{ turns: 2, source: 'deck', card_id: 'PRIVATE' }],
  }
}

const render = (tracker, props) => renderToStaticMarkup(createElement(TrackerPanel, { tracker, turn: 8, live: true, ...props }))
const grid = 'class="deck-grid"'
afterEach(() => vi.unstubAllGlobals())

it.each(['table', 'compact'])('shows exhausted originals separately from %s odds and highlights drawn copies', layout => {
  const tracker = fixture()
  tracker.remaining_deck.depleted = ['GONE']
  tracker.faces.GONE = { name: '耗尽样本', cost: 4 }
  const draws = [{ seq: 1, card_id: 'C1' }, { seq: 2, card_id: 'GONE' }, { seq: 3, card_id: 'GONE' }]
  const initial = render(tracker, { draws })
  expect(initial).not.toContain('×0')
  expect(initial).toContain('刚抽到 · 卡牌1、耗尽样本、耗尽样本')
  expect(initial.match(/data-drawn=/g)).toHaveLength(1)
  vi.stubGlobal('localStorage', { getItem: key => key === 'hs-copilot.depleted.v1' ? 'show' : layout })
  const all = render(tracker, { draws })
  expect(all).toContain('剩余牌表 · 15 种')
  expect(all).toContain('×0')
  expect(all.match(/data-drawn=/g)).toHaveLength(2)
  expect(all).toContain('class="depleted"')
  expect(all).toContain('4.5%')
  expect(all).not.toContain('余 0')
  expect(all.indexOf('title="耗尽样本"')).toBeLessThan(all.indexOf('title="卡牌1"'))
  expect(render(tracker, { draws, live: false })).not.toMatch(/刚抽到|耗尽样本|显示耗尽牌|data-drawn/)
  expect(render({ ...tracker, manual_reference: true })).not.toMatch(/耗尽样本|显示耗尽牌/)
  tracker.remaining_deck.exact = false
  expect(render(tracker)).not.toMatch(/耗尽样本|显示耗尽牌/)
})

it('labels an empty deck even with exhausted names visible', () => {
  vi.stubGlobal('localStorage', { getItem: () => 'show' })
  const tracker = fixture(0)
  tracker.remaining_deck.depleted = ['GONE']
  const page = render(tracker)
  expect(page).toContain('牌库已空')
  expect(page).toContain('×0')
  expect(page).not.toMatch(/%|余 0|1 种/)
})

it.each([11, 15, 30, 40])('keeps all %i distinct cards, including zero cost and unknown faces', kinds => {
  const page = render(fixture(kinds))
  expect(page).toContain(grid)
  expect([...page.matchAll(/title="(卡牌\d+|C0)"/g)].map(m => m[1])).toEqual([
    ...Array.from({ length: kinds - 1 }, (_, i) => '卡牌' + (kinds - 1 - i)), 'C0',
  ])
  expect(page).toContain('×1')
  expect(page).not.toContain('PRIVATE')
})

it.each([['table', 15, false], ['compact', 10, true], ['auto', 10, false], ['bad', 11, true]])(
  'applies %s layout to %i distinct cards', (layout, count, compact) => {
    const localStorage = { getItem: key => key === 'hs-copilot.deck-layout.v1' ? layout : null }
    vi.stubGlobal('window', { localStorage })
    vi.stubGlobal('localStorage', localStorage)
    const page = render(fixture(count))
    expect(page.includes(grid)).toBe(compact)
    expect(page.includes('<table')).toBe(!compact)
  })

it('uses the automatic threshold when storage is blocked', () => {
  const localStorage = { getItem() { throw new Error('denied') } }
  vi.stubGlobal('window', { localStorage })
  vi.stubGlobal('localStorage', localStorage)
  expect(render(fixture(10))).toContain('<table')
  expect(render(fixture(11))).toContain(grid)
})

it('groups equal odds once per copy count and suppresses conflicting or stale estimates', () => {
  const tracker = fixture()
  const page = render(tracker)
  expect(page).toContain('×2')
  for (const value of ['4.5%', '13.6%', '9.1%', '26.0%']) expect(page.split(value)).toHaveLength(2)
  expect(render(tracker, { live: false })).not.toContain('%')
  expect(render({ ...tracker, remaining_deck: { ...tracker.remaining_deck, exact: false } })).not.toContain('%')
  tracker.remaining_deck.cards[2].within_draws = 0.5
  expect(render(tracker)).not.toContain('%')
})

it('only shows manual rows with matching evidence and never attaches odds', () => {
  const tracker = { ...fixture(), manual_reference: true }
  const cards = Array.from({ length: 11 }, (_, i) => ({ card_id: 'M' + i, remaining: 2, name: '手选牌' + i, cost: i }))
  const reference = { active: true, eligible: true, cards }
  const page = render(tracker, { reference })
  expect(page).toContain(grid)
  expect(page).toContain('手选牌0')
  expect(page).not.toMatch(/卡牌14|PRIVATE|%/)
  for (const patch of [{ active: false }, { eligible: false }, { cards: cards.slice(1) }]) {
    expect(render(tracker, { reference: { ...reference, ...patch } })).not.toMatch(/手选牌0|卡牌14|PRIVATE|%/)
  }
})
