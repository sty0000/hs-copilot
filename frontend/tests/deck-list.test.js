import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import { fitsSingleColumn, TrackerPanel } from '../src/TrackerPanel'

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

it.each([[37, 19], [40, 20], [15, 8]])('sizes both columns for all %i visible card kinds', (kinds, rows) => {
  const page = render(fixture(kinds))
  expect(page).toContain(`--deck-rows:${rows}`)
  expect(page).toContain('tabindex="0"')
  expect(page.match(/class="card-label"/g)).toHaveLength(kinds)
})

it.each(['compact', 'table'])('separates cost groups and emphasizes extra copies in %s', layout => {
  vi.stubGlobal('localStorage', { getItem: k => k === 'hs-copilot.deck-layout.v1' ? layout : null })
  const tracker = fixture()
  tracker.faces.C2.cost = tracker.faces.C1.cost
  const page = render(tracker)
  // Two equal costs, twelve other known costs and one unknown cost.
  expect(page.match(/data-cost-end=/g)).toHaveLength(13)
  expect(page.match(/data-multiple=/g)).toHaveLength(7)
  expect(page.match(/×1/g)).toHaveLength(8)
  expect(page.match(/×2/g)).toHaveLength(7)
})

it('counts depleted rows when the user chooses to show them', () => {
  const tracker = fixture(37)
  tracker.remaining_deck.depleted = ['D1', 'D2', 'D3']
  expect(render(tracker)).toContain('--deck-rows:19')
  vi.stubGlobal('localStorage', { getItem: key => key === 'hs-copilot.depleted.v1' ? 'show' : null })
  expect(render(tracker)).toContain('--deck-rows:20')
})

it('shows only recognized printed types and keeps the real name accessible when space is short', () => {
  const tracker = fixture()
  const known = ['SPELL', 'MINION', 'HERO', 'LOCATION', 'WEAPON', 'HERO_POWER']
  const values = [...known, 'PRIVATE', 'constructor', '__proto__', null, { type: 'PRIVATE' }]
  values.forEach((type, index) => { tracker.faces['C' + (index + 1)].card_type = type })
  const page = render(tracker)
  expect(page.match(/class="printed-name"/g)).toHaveLength(known.length)
  expect(page.match(/class="type-landscape" aria-hidden="true"/g)).toHaveLength(known.length)
  expect(page).not.toMatch(/<image|<img|(?:src|href)="|url\(/)
  for (const kind of known) expect(page).toContain(`data-kind="${kind}"`)
  expect(page).toContain('aria-label="卡牌1 · 法术"')
  expect(page).not.toMatch(/PRIVATE|constructor|__proto__/)
  expect(page.match(/class="card-label"/g)).toHaveLength(15)
  vi.stubGlobal('localStorage', { getItem: k => k === 'hs-copilot.type-art.v1' ? 'off' : null })
  const plain = render(tracker)
  expect(plain).not.toContain('type-landscape')
  expect(plain).toContain('aria-label="卡牌1 · 法术"')
  expect(plain.match(/class="printed-name"/g)).toHaveLength(known.length)
})

it('keeps settings folded and gives fresh draws priority over verified opponent plays', () => {
  const tracker = adjustable()
  tracker.opponent_played_counts = { C1: 1, C2: 1 }
  tracker.own_played_counts = { C3: 1 }
  tracker.play_history = [
    { turn: 1, side: 'opponent', card_id: 'C1' },
    { turn: 2, side: 'opponent', card_id: 'C2', name: 'PRIVATE' },
    { turn: 3, side: 'me', card_id: 'C3' },
  ]
  const html = render(tracker)
  expect(html).toMatch(/<details class="deck-controls"><summary [^>]*aria-label="牌表设置"/)
  expect(html).toMatch(/对手已出 · T2<\/span><button [^>]*>卡牌2<\/button>/)
  expect(html).not.toContain('PRIVATE')
  const draw = render(tracker, { draws: [{ seq: 1, card_id: 'C1' }] })
  expect(draw).toContain('刚抽到 · 卡牌1')
  expect(draw).not.toContain('对手已出')
  expect(render(tracker, { live: false })).not.toContain('对手已出')
  tracker.play_history[1].turn = null
  expect(render(tracker)).toContain('对手已出</span>')
  tracker.play_history.push({ turn: 4, side: 'me', card_id: 'PRIVATE' })
  expect(render(tracker)).not.toMatch(/对手已出|PRIVATE/)
})

it('uses full-width rows for short pinned decks and keeps large decks in two columns', () => {
  const page = render(fixture(), { pinned: true })
  expect(page).toContain('data-single="true"')
  expect(page).toContain('--deck-rows:15')
  expect(page.match(/class="single-copy">×1/g)).toHaveLength(8)
  expect(page.match(/<b>×2/g)).toHaveLength(7)
  expect(page).toContain('未标数量为 1 张')
  expect(page).toContain('class="mana-cost">0</span>')
  expect(page).toContain('class="mana-cost">—</span>')
  expect(page).not.toContain('先左栏后右栏')
  expect(render(fixture(16), { pinned: true })).toContain('data-single="true"')
  const long = render(fixture(17), { pinned: true })
  expect(long).toContain('--deck-rows:9')
  expect(long).toContain('先左栏后右栏')
  expect(long).not.toContain('data-single')
})

it('does not automatically switch to one column if that would clip the last rows', () => {
  expect([17, 16, 15, 13, 10].map(n => fitsSingleColumn(n, 550))).toEqual([false, false, false, false, true])
  expect(fitsSingleColumn(16, 661)).toBe(false)
  expect(fitsSingleColumn(16, 662)).toBe(true)
  expect(fitsSingleColumn(17, 720)).toBe(false)
})

it('respects manual layouts and never adds odds to a stale single column', () => {
  vi.stubGlobal('localStorage', { getItem: k => k === 'hs-copilot.deck-layout.v1' ? 'single' : null })
  const page = render(fixture(37), { pinned: true, live: false })
  expect(page).toContain('--deck-rows:37')
  expect(page).toContain('上次快照')
  expect(page).not.toContain('%')
  vi.stubGlobal('localStorage', { getItem: k => k === 'hs-copilot.deck-layout.v1' ? 'compact' : null })
  expect(render(fixture(7), { pinned: true })).toContain('--deck-rows:4')
})

it('keeps a continuous live list only if it fits above the public hand strip', () => {
  for (const [height, kinds] of [[550, 15], [640, 20], [720, 24]]) {
    expect(fitsSingleColumn(kinds, height, true)).toBe(true)
    expect(fitsSingleColumn(kinds + 1, height, true)).toBe(false)
  }
  expect(render(fixture(21), { pinned: true, glance: true })).toContain('data-single="true"')
  expect(render(fixture(37), { pinned: true, glance: true })).toContain('--deck-rows:19')
  vi.stubGlobal('localStorage', { getItem: key => key === 'hs-copilot.deck-layout.v1' ? 'compact' : null })
  expect(render(fixture(15), { pinned: true, glance: true })).toContain('--deck-rows:8')
})

it('shows public opponent plays by most recent appearance, separate from cards still in the deck', () => {
  const tracker = fixture()
  tracker.faces.C1.cost = 0
  tracker.opponent_played_counts = { C1: 3, C2: 1 }
  tracker.own_played_counts = { C3: 1 }
  const play = (turn, card_id, side = 'opponent') => ({ turn, side, card_id })
  tracker.play_history = [play(1, 'C1'), play(null, 'C2'), play(7, 'C1'), play(8, 'C3', 'me')]
  const props = { pinned: true, rival: true, glance: true }
  const page = render(tracker, props)
  const rail = page.match(/<section class="opponent-plays".*?<\/section>/)[0]
  expect(rail).toContain('对手已出 · 2 种')
  expect(rail).toMatch(/mana-cost">0<.*卡牌1.*T7.*×2.*卡牌2.*<small>—<\/small><b>×1/)
  expect(rail).not.toMatch(/卡牌3|×3/)
  expect(page).not.toMatch(/PRIVATE|copy-odds|剩余牌表|deck-controls/)
  expect(render(tracker, { ...props, live: false })).not.toContain('opponent-plays')
  expect(render(tracker, { ...props, glance: false })).not.toContain('opponent-plays')
  tracker.play_history.push(play(9, 'PRIVATE'))
  const invalid = render(tracker, props)
  expect(invalid).toContain('暂无可核实的对手出牌')
  expect(invalid).not.toMatch(/PRIVATE|按最后一次打出/)
})

function adjustable() {
  const tracker = fixture()
  const series = f => Object.fromEntries(Array.from({ length: 9 }, (_, i) => [i + 2, f(i + 2)]))
  tracker.draw_odds = { 1: series(n => n / 22), 2: series(n => 1 - (22 - n) * (21 - n) / (22 * 21)) }
  return tracker
}

it.each(['compact', 'table'])('keeps a one-in-3003 miss distinct from certainty in %s mode', layout => {
  const settings = { 'hs-copilot.deck-layout.v1': layout, 'hs-copilot.draws.v1': '10' }
  vi.stubGlobal('localStorage', { getItem: k => settings[k] })
  const tracker = fixture(3)
  tracker.remaining_deck.deck_size = tracker.zone_counts.own_deck = 15
  tracker.draw_odds = {}
  tracker.remaining_deck.cards.forEach((card, i) => {
    const remaining = i + 4
    let miss = 1
    const series = tracker.draw_odds[remaining] = {}
    for (let n = 1; n <= 10; n++) {
      miss *= (16 - n - remaining) / (16 - n)
      if (n > 1) series[n] = 1 - miss
    }
    Object.assign(card, { remaining, next_draw: remaining / 15, within_draws: series[3] })
  })
  const page = render(tracker)
  expect(page.match(/&gt;99\.9%/g)).toHaveLength(1)
  expect(page.match(/100\.0%/g)).toHaveLength(1)
})

it.each(['compact', 'table'])('applies the same saved draw horizon to the %s probabilities', layout => {
  const tracker = adjustable()
  const settings = { 'hs-copilot.deck-layout.v1': layout, 'hs-copilot.draws.v1': '10' }
  vi.stubGlobal('localStorage', { getItem: k => settings[k] })
  const page = render(tracker)
  expect(page).toContain('未来抽牌次数')
  expect(page).toContain('抽牌概率说明')
  expect(page).toContain('10 抽内')
  for (const percent of ['4.5%', '9.1%', '45.5%', '71.4%']) expect(page).toContain(percent)
  expect(page).not.toContain('13.6%')
  expect(render(tracker, { live: false })).not.toMatch(/未来抽牌次数|抽牌概率说明|%/)
  expect(render({ ...tracker, manual_reference: true })).not.toMatch(/未来抽牌次数|抽牌概率说明|%/)
  tracker.remaining_deck.exact = false
  expect(render(tracker)).not.toMatch(/未来抽牌次数|抽牌概率说明|%/)
})

it('never labels a default probability with a missing or inconsistent user horizon', () => {
  const tracker = adjustable()
  vi.stubGlobal('localStorage', { getItem: () => 'malformed' })
  expect(render(tracker)).toContain('下抽 / 3 抽内')
  vi.stubGlobal('localStorage', { getItem: k => k === 'hs-copilot.draws.v1' ? '5' : null })
  expect(render(tracker)).toContain('下抽 / 5 抽内')
  for (const broken of [undefined, {}, { 1: tracker.draw_odds[1] },
    ...[NaN, 1.01, 0.1, 0.6].map(x => ({ ...tracker.draw_odds, 2: { ...tracker.draw_odds[2], 3: x } })),
    { ...tracker.draw_odds, 1: { ...tracker.draw_odds[1], 5: 0.02 } }]) {
    const page = render({ ...tracker, draw_odds: broken })
    expect(page).not.toMatch(/未来抽牌次数|下抽 \/ 5 抽内/)
    expect(page).toContain('下抽 / 3 抽内')
    expect(page).toContain('13.6%')
  }
})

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

it.each(['compact', 'single', 'table'])('keeps unverified cards searchable without claiming copy counts in %s', layout => {
  vi.stubGlobal('localStorage', { getItem: k => k === 'hs-copilot.deck-layout.v1' ? layout : null })
  const tracker = fixture()
  // The deck size is public, but we cannot tell which copy was lost.
  tracker.zone_counts.own_deck = tracker.remaining_deck.deck_size = 21
  tracker.remaining_deck.exact = false
  const page = render(tracker)
  expect(page).toContain('参考牌表')
  expect(page).toContain('逐牌数量待核实')
  expect(page.match(/aria-label="余量未知"/g)).toHaveLength(15)
  expect(page.match(/class="card-label"/g)).toHaveLength(15)
  expect(page).toContain('title="卡牌1"')
  expect(page).not.toMatch(/剩余牌表|15 种|×\d|data-multiple|single-copy|未标数量|%|下抽|抽内|显示耗尽牌/)
  const stale = render(tracker, { live: false })
  expect(stale).toContain('上次快照')
  expect(stale).not.toMatch(/剩余牌表|×\d|data-multiple|未标数量/)
  tracker.remaining_deck.cards[1].remaining = 1
  tracker.remaining_deck.exact = true
  expect(render(tracker)).toContain('剩余牌表 · 15 种')
  expect(render(tracker)).toContain('×2')
})

it('keeps the copy count next to a single recent draw even when zero rows are hidden', () => {
  const tracker = fixture()
  const draw = card_id => render(tracker, { draws: [{ seq: 1, card_id }] })
  expect(draw('C2')).toContain('余 1 张')
  expect(draw('C1')).toContain('余 2 张')
  tracker.remaining_deck.depleted = ['GONE']
  expect(draw('GONE')).toContain('已耗尽')
  expect(draw('GONE')).not.toContain('×0')
  expect(draw('OTHER')).not.toContain('已耗尽')
})

it('does not claim a count for ambiguous, stale or unverified draws', () => {
  const tracker = fixture()
  tracker.remaining_deck.depleted = ['GONE']
  const draws = [{ seq: 1, card_id: 'GONE' }]
  const count = /已耗尽|余 \d+ 张/
  expect(render(tracker, { draws, live: false })).not.toMatch(count)
  expect(render({ ...tracker, manual_reference: true }, { draws })).not.toMatch(count)
  expect(render(tracker, { draws: [...draws, { seq: 2, card_id: 'C2' }] })).not.toMatch(count)
  const conflict = { ...tracker.remaining_deck, depleted: ['C2'] }
  expect(render({ ...tracker, remaining_deck: conflict }, { draws: [{ seq: 1, card_id: 'C2' }] })).not.toMatch(count)
  tracker.remaining_deck.exact = false
  expect(render(tracker, { draws })).not.toMatch(count)
  expect(render(tracker, { draws: [{ seq: 1, card_id: 'C2' }] })).not.toMatch(count)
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
  cards[0].card_type = 'LOCATION'
  const page = render(tracker, { reference })
  expect(page).toContain(grid)
  expect(page).toContain('aria-label="手选牌0 · 地标"')
  expect(page).toContain('手选牌0')
  expect(page).not.toMatch(/卡牌14|PRIVATE|%/)
  for (const patch of [{ active: false }, { eligible: false }, { cards: cards.slice(1) }]) {
    expect(render(tracker, { reference: { ...reference, ...patch } })).not.toMatch(/手选牌0|卡牌14|PRIVATE|%/)
  }
})
