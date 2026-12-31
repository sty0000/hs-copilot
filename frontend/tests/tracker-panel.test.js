import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { publicPlays, TrackerPanel } from '../src/TrackerPanel'
import { canAnalyze } from '../src/logHealth'
import { hasTrackerSnapshot, requestOverlayAnalysis, TrackerRow } from '../src/main'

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
const totals = (data, live = true, ready = false) =>
  renderToStaticMarkup(React.createElement(TrackerRow, { tracker: data, live, ready }))
const cells = page => [...page.matchAll(/<dd>(.*?)<\/dd>/g)].map(match => match[1])
afterEach(() => vi.unstubAllGlobals())

describe('public overlay', () => {
  it('keeps the panel out of the waiting overlay without discarding confirmed zero counts', () => {
    const empty = { zone_counts: { own_hand: null, opponent_hand: null, own_deck: null, opponent_deck: null },
      own_played_count: 0, opponent_played_count: 0, board_attack: [0, 0], fatigue: [0, 0] }
    expect(hasTrackerSnapshot()).toBe(false)
    expect(hasTrackerSnapshot(empty)).toBe(false)
    expect(hasTrackerSnapshot({ ...tracker, has_snapshot: false })).toBe(false)
    expect(hasTrackerSnapshot({ ...empty, has_snapshot: true })).toBe(true)
    expect(hasTrackerSnapshot({ ...empty, zone_counts: { own_hand: 0 } })).toBe(true)
  })

  it('shows the confirmed turn and never substitutes the engine default for an unknown turn', () => {
    const waiting = html(true, { ...tracker, turn_number: null })
    expect(waiting).toContain('回合待确认')
    expect(waiting).not.toMatch(/第 5 回合|01:19/)
    const first = { ...tracker, turn_number: 1, elapsed_seconds: 0 }
    expect(html(true, first)).toContain('第 1 回合 · 00:00')
    expect(html(false, first)).toContain('第 1 回合 · —')
  })

  it('shows both sets of public counts in tracker-only mode and labels stale snapshots', () => {
    const data = {
      zone_counts: { own_hand: 0, own_deck: 36, opponent_hand: 5, opponent_deck: null },
      own_played_count: 4, opponent_played_count: 0,
      candidate_coverage: 'exact', gate3: { status: 'completed', reranked: true },
    }
    const pure = totals(data)
    expect(pure).toContain('aria-label="己方"')
    expect(pure).toContain('aria-label="对手"')
    expect([...pure.matchAll(/<dt><span>(.*?)<\/span>/g)].map(m => m[1]))
      .toEqual(['手牌', '牌库', '已打出', '手牌', '牌库', '已打出'])
    expect(cells(pure)).toEqual(['0', '36', '4', '5', '—', '0'])
    expect(pure).not.toMatch(/候选覆盖|Gate 3|已重排/)
    const stale = totals(data, false, true)
    expect(stale).toContain('上次快照')
    expect(cells(stale)).toEqual(cells(pure))
    expect(stale).not.toMatch(/候选覆盖|Gate 3|已重排/)
    const active = totals(data, true, true)
    expect(active).toContain('exact')
    expect(active).toContain('已重排')
    expect(totals({ gate3: { status: 'not_run' } }, true, true)).not.toContain('Gate 3')
  })

  it('does not infer sizes from old snapshots, hidden cards or invalid values', () => {
    const legacy = { ...tracker, deck_size: 30, own_played_count: 2, opponent_hand: ['PRIVATE'] }
    const page = totals(legacy, false)
    expect(page).toContain('上次快照')
    expect(page).not.toContain('PRIVATE')
    expect(cells(page)).toEqual(['—', '—', '2', '—', '—', '—'])
    const zone_counts = { own_hand: -1, own_deck: 2.5, opponent_hand: '3', opponent_deck: NaN }
    expect(cells(totals({ zone_counts }))).toEqual(Array(6).fill('—'))
  })

  it('offers side selection only for an interactive live tracker and respects the lock', () => {
    const row = props => renderToStaticMarkup(React.createElement(TrackerRow,
      { tracker, live: true, ready: false, selectRival: vi.fn(), ...props }))
    expect(row({})).toMatch(/aria-pressed="true" aria-label="查看己方剩余牌表"/)
    const reference = row({ tracker: { ...tracker, zone_counts: { own_deck: 36 },
      remaining_deck: { ...tracker.remaining_deck, exact: false } } })
    expect(reference).toContain('aria-label="查看己方参考牌表"')
    expect(reference).toContain('title="查看己方参考牌表 · 手牌 / 牌库 / 已打出"')
    expect(cells(reference)[1]).toBe('36')
    expect(row({ rival: true })).toMatch(/aria-pressed="true" aria-label="查看对手公开出牌"/)
    expect(row({ locked: true }).match(/<button [^>]*disabled/g)).toHaveLength(2)
    expect(row({ live: false })).not.toContain('<button')
    expect(totals(tracker)).not.toContain('<button')
  })

  it('numbers anonymous slots only when the full ordered hand is confirmed', () => {
    const data = {
      zone_counts: { opponent_hand: 2 }, hand_order_known: true,
      held_cards: [{ turns: 0, source: 'deck' }, ...tracker.held_cards],
    }
    const ordered = html(true, data)
    expect(ordered).toContain('#1</b><span>0 回合</span><small>抽取</small>')
    expect(ordered).toContain('#2</b><span>3 回合</span><small>回手</small>')
    expect(ordered).not.toContain('PRIVATE')
    for (const patch of [{ hand_order_known: false }, { zone_counts: { opponent_hand: 3 } }, { zone_counts: undefined }]) {
      const page = html(true, { ...data, ...patch })
      expect(page).toContain('位置未知')
      expect(page).not.toMatch(/#\d|PRIVATE/)
      expect(page.indexOf('3 回合')).toBeLessThan(page.indexOf('0 回合'))
    }
    expect(html(true, data)).toEqual(ordered)
  })

  it('keeps witnessed hand entry, age and source together across both ordering modes', () => {
    const data = { turn_number: 5, hand_order_known: true, zone_counts: { opponent_hand: 4 },
      held_cards: [
        { turns: 2, source: 'returned', arrival: 3, card_id: 'PRIVATE' },
        { turns: 4, source: 'deck', arrival: 'opening' },
        { turns: 0, source: 'generated' },
        { turns: 4, source: 'deck', arrival: 1 },
      ] }
    const slots = page => [...page.match(/<div class="held-row".*?<\/ol>/)[0].matchAll(/<li>(.*?)<\/li>/g)]
      .map(row => row[1].split(/<[^>]+>/).filter(Boolean))
    const page = html(true, data)
    expect(page).toContain('入手')
    expect(slots(page)).toEqual([
      ['#1', 'T3', '2 回合', '回手'], ['#2', '起手', '4 回合', '抽取'],
      ['#3', '—', '0 回合', '生成'], ['#4', 'T1', '4 回合', '抽取'],
    ])
    const stale = html(false, { ...data, hand_order_known: false })
    expect(slots(stale)).toEqual([
      ['起手', '4 回合', '抽取'], ['T1', '4 回合', '抽取'],
      ['T3', '2 回合', '回手'], ['—', '0 回合', '生成'],
    ])
    expect(stale).not.toMatch(/#\d|PRIVATE/)
    expect(page).not.toContain('PRIVATE')
  })

  it('never derives the entry turn from age or renders invalid hand metadata', () => {
    const entries = (arrival, turn_number, turns = 2) => html(true, { turn_number,
      held_cards: [{ turns, source: 'deck', arrival }] })
    for (const arrival of [undefined, 'PRIVATE', '3', 'opening', 0, -1, 1.5, 1, 6, NaN, Infinity]) {
      expect(entries(arrival, 5)).not.toMatch(/held-arrival|PRIVATE/)
    }
    for (const turn of [undefined, null, 0, -1, 1.5]) {
      expect(entries(3, turn)).not.toContain('held-arrival')
      expect(entries('opening', turn, 0)).not.toContain('held-arrival')
    }
  })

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

  it('explains missing original identities without suggesting an empty deck', () => {
    const data = { zone_counts: { own_deck: 26 },
      remaining_deck: { exact: false, unknown_original: true, draws: 3, cards: [] } }
    expect(cells(totals(data))[1]).toBe('26')
    expect(html(true, data)).toContain('变形前的牌名未知')
    expect(html(true, data)).not.toMatch(/牌库已空|显示耗尽牌|%|等待可识别/)
  })

  it('keeps the live count while a transfer prevents per-card tracking', () => {
    const data = { zone_counts: { own_deck: 37 },
      remaining_deck: { exact: false, unknown_transfer: true, draws: 3, cards: [] } }
    expect(cells(totals(data))[1]).toBe('37')
    const page = html(true, data)
    expect(page).toContain('转手的牌尚未确认')
    expect(page).toContain('核实后自动恢复')
    expect(page).not.toMatch(/牌库已空|显示耗尽牌|%|等待可识别|变形前/)
    expect(html(false, data)).toContain('等待日志恢复同步')
    expect(html(true)).not.toContain('转手')
  })

  it('shows anonymous slots, public plays, counter pairs and trigger families', () => {
    const page = html(true)
    for (const label of ['01:19', '场攻 2 / 5', '疲劳 0 / 1', '3 回合回手', '免费牌 ×2', '对方 · 随从', '已排除 施法必触发']) {
      expect(page.replace(/<[^>]+>/g, '')).toContain(label)
    }
    expect(page).not.toContain('PRIVATE')
    expect(html(false)).not.toContain('01:19')
  })

  it('keeps anonymous secret evidence on short separate lines and preserves legacy labels', () => {
    const slot = { candidates: ['attack', 'other'], excluded: ['minion', 'spell'] }
    const page = html(true, { turn_number: 100, secret_slots: [
      { ...slot, excluded_at: { spell: 3, minion: 100 } }, slot,
    ] })
    const lines = [...page.matchAll(/<small><br\s*\/>已排除 ([^<]+)<\/small>/g)].map(m => m[1])
    expect(lines).toEqual(['下怪必触发 · T100 下怪未触发', '施法必触发 · T3 施法未触发'])
    expect(page).toContain('奥秘候选 2 · 攻击相关 / 其他<small> 已排除 下怪必触发、施法必触发</small>')
  })

  it('ignores conflicting, duplicate, unexcluded and private secret data', () => {
    const page = html(true, { turn_number: 5, secret_slots: [{
      candidates: ['spell', 'other', 'PRIVATE', 'constructor'],
      excluded: ['spell', 'PRIVATE', 'attack', 'minion', 'minion'], card_id: 'HIDDEN',
      excluded_at: { spell: 2, minion: 3, attack: 4, PRIVATE: 1, entity_id: 'HIDDEN' },
    }, { candidates: ['other'], excluded: [], excluded_at: { spell: 1 } }] })
    expect(page).not.toMatch(/PRIVATE|HIDDEN|constructor|已排除 施法|攻击相关|施法未触发/)
    expect(page.match(/已排除 下怪必触发 · T3 下怪未触发/g)).toHaveLength(1)
  })

  it('requires valid nonfuture secret evidence and a confirmed tracker turn', () => {
    const render = (turn_number, spell) => html(true, { turn_number, secret_slots: [
      { candidates: ['other'], excluded: ['spell'], excluded_at: { spell } },
    ] })
    for (const invalid of [undefined, null, 0, -1, 2.5, '3', Infinity, Number.MAX_SAFE_INTEGER + 1]) {
      expect(render(invalid, 1)).not.toContain('未触发')
      expect(render(5, invalid)).not.toContain('未触发')
    }
    expect(render(5, 6)).toContain('已排除 施法必触发</small>')
  })

  it('shows confirmed plays newest first without merging copies or guessing the opening turn', () => {
    const play_history = Object.freeze([
      { turn: null, side: 'me', card_id: 'A' },
      { turn: 3, side: 'opponent', card_id: 'B', name: 'PRIVATE', entity_id: 'HIDDEN' },
      { turn: 3, side: 'me', card_id: 'A' },
    ])
    const data = { ...tracker, play_history }
    const page = html(true, data)
    const list = page.match(/<ol class="play-history".*?<\/ol>/)?.[0]
    expect(list).toContain('tabindex="0"')
    expect(list).toContain('aria-label="已确认出牌，从新到旧"')
    expect(list.match(/class="card-label"/g)).toHaveLength(3)
    expect(list.replace(/<[^>]+>/g, '')).toBe('第 3 回合己方免费牌第 3 回合对方随从回合未知己方免费牌')
    expect(page).not.toMatch(/PRIVATE|HIDDEN/)
    expect(page.indexOf('play-history')).toBeLessThan(page.indexOf('played-cards'))
    expect(page).toContain('免费牌 ×2')
    expect(page).toContain('重连后可能缺少早期记录')
    expect(html(false, data)).toContain('上次快照 · 新 → 旧')
    expect(html(true, data)).toEqual(page)
  })

  it('partitions confirmed plays without changing order or merging repeated and shared cards', () => {
    const first = Object.freeze({ turn: 1, side: 'me', card_id: 'A' })
    const other = Object.freeze({ ...first, turn: 2, side: 'opponent' })
    const again = Object.freeze({ ...first, turn: 3 })
    const data = { ...tracker, opponent_played_counts: { A: 1 }, play_history: Object.freeze([first, other, again]) }
    expect(publicPlays(data)).toEqual({ all: [again, other, first], me: [again, first], opponent: [other] })
    expect(publicPlays({ ...data, play_history: [first] }).opponent).toEqual([])
    // Validate both sides before filtering, even when only our plays are requested.
    expect(publicPlays({ ...data, play_history: [first, other, other] })).toEqual({ all: [], me: [], opponent: [] })
  })

  it('defaults to all confirmed events, counts only the timeline and folds card totals', () => {
    const page = html(true, { ...tracker, play_history: [{ turn: 1, side: 'me', card_id: 'A' }] })
    const radios = page.match(/<input [^>]*type="radio"[^>]*>/g)
    expect(radios).toHaveLength(3)
    expect(radios.map(tag => tag.match(/value="([^"]+)"/)[1])).toEqual(['all', 'me', 'opponent'])
    const group = radios[0].match(/name="([^"]+)"/)[1]
    expect(radios.every(tag => tag.includes(`name="${group}"`))).toBe(true)
    expect(radios.filter(tag => tag.includes('checked'))).toEqual([radios[0]])
    expect(page.replace(/<[^>]+>|\s/g, '')).toContain('全部1己方1对方0')
    expect(page).toMatch(/<details(?![^>]*\bopen\b)[^>]*><summary>按牌名汇总/)
    expect(page).toContain('免费牌 ×2')
  })

  it('keeps the public totals without projecting missing, malformed or unconfirmed plays', () => {
    const play = { turn: 4, side: 'opponent', card_id: 'B' }
    for (const play_history of [
      undefined, [], {}, [null], [play, play], [{ ...play, card_id: 'A' }],
      [play, { ...play, card_id: 'PRIVATE' }], [{ ...play, side: 'unknown' }],
      ...[0, -1, 1.2, '3', undefined].map(turn => [{ ...play, turn }]),
    ]) {
      const page = html(true, { ...tracker, play_history })
      expect(page).not.toMatch(/play-history|PRIVATE|type="radio"|按牌名汇总/)
      if (play_history && play_history.length !== 0) expect(page).toContain('逐条记录无法核对')
      expect(page).toContain('免费牌 ×2')
    }
    const counts = { own_played_counts: { B: 1 }, opponent_played_counts: { B: 1 } }
    expect(html(true, { ...counts, play_history: [play, { ...play, side: 'me' }] })).toContain('play-history')
    expect(html(true, { ...counts, play_history: [play, play] })).not.toContain('play-history')
    for (const opponent_played_counts of [null, undefined, { B: '1' }, { B: 1.5 }]) {
      expect(html(true, { ...tracker, opponent_played_counts, play_history: [play] })).not.toContain('play-history')
    }
  })

  it('keeps repeated deaths, summons and anonymous deaths separate from played cards', () => {
    const death_history = Object.freeze([
      { turn: null, side: 'me', card_id: 'B' },
      { turn: 4, side: 'opponent', card_id: null, name: 'PRIVATE', entity_id: 'HIDDEN' },
      { turn: 5, side: 'me', card_id: 'B' },
      { turn: 5, side: 'opponent', card_id: 'TOKEN' },
    ])
    const data = { faces: tracker.faces, death_history }
    const page = html(true, data)
    expect(page).toContain('<details class="death-records"><summary>随从死亡记录 · 4')
    expect(page).toContain('按死亡时控制方')
    expect(page).toContain('并非复活池')
    expect(page).not.toMatch(/PRIVATE|HIDDEN|play-history|play-totals/)
    expect(page.replace(/<[^>]+>|\s/g, '')).toContain('全部4己方2对方2')
    const list = page.match(/<ol class="death-history".*?<\/ol>/)[0]
    expect(list).toContain('aria-label="随从死亡记录，从新到旧"')
    expect(list.replace(/<[^>]+>/g, '')).toBe('第 5 回合对方TOKEN第 5 回合己方随从第 4 回合对方牌名未知回合未知己方随从')
    expect(list.match(/class="card-label"/g)).toHaveLength(3)
    expect(list).toContain('<span>牌名未知</span>')
    expect(html(false, data)).toContain('上次快照 · 新 → 旧')
    expect(html(true, data)).toEqual(page)
  })

  it('uses separate side filters for deaths and plays even with the same card', () => {
    const event = { turn: 2, side: 'opponent', card_id: 'B' }
    const page = html(true, { ...tracker, play_history: [event], death_history: [event] })
    const groups = [...page.matchAll(/<input [^>]*type="radio"[^>]*name="([^"]+)"[^>]*>/g)]
    expect(groups).toHaveLength(6)
    expect(new Set(groups.map(match => match[1])).size).toBe(2)
    expect(groups.filter(match => match[0].includes('checked')).map(match => match[0])).toEqual([
      expect.stringContaining('value="all"'), expect.stringContaining('value="all"'),
    ])
    expect(page).toContain('按牌名汇总')
    expect(page).toContain('class="death-filter"')
  })

  it('distinguishes absent, empty and malformed death history without showing partial records', () => {
    expect(html(true)).not.toContain('death-records')
    expect(html(true, { death_history: [] })).toContain('暂无已确认的随从死亡')
    const good = { turn: 2, side: 'me', card_id: 'DONT_RENDER' }
    for (const death_history of [
      null, {}, [null], [good, { ...good, side: 'other' }],
      ...[undefined, 0, -1, 1.5, '1'].map(turn => [good, { ...good, turn }]),
      ...[undefined, '', ' ', 1, {}].map(card_id => [good, { ...good, card_id }]),
    ]) {
      const page = html(true, { ...tracker, death_history })
      expect(page).toContain('死亡记录无法核对')
      expect(page).not.toMatch(/death-filter|death-history|DONT_RENDER/)
      expect(page).toContain('免费牌 ×2')
    }
  })

  it('lists board returns by destination without linking anonymous names or inferring current positions', () => {
    const return_history = Object.freeze([
      { turn: null, side: 'me', card_id: 'B', destination: 'HAND' },
      { turn: 4, side: 'opponent', card_id: null, destination: 'DECK', name: 'PRIVATE', position: 'HIDDEN' },
      { turn: 5, side: 'opponent', card_id: 'B', destination: 'HAND' },
    ])
    const data = { faces: tracker.faces, return_history }
    const page = html(true, data)
    expect(page).toContain('<details class="return-records"><summary>回手与回牌库 · 3')
    expect(page).toContain('按离场时控制方筛选')
    expect(page).toContain('不表示当前位置')
    expect(page).not.toMatch(/PRIVATE|HIDDEN|洗牌|death-history|play-history/)
    expect(page.replace(/<[^>]+>|\s/g, '')).toContain('全部3己方1对方2')
    const list = page.match(/<ol class="return-history".*?<\/ol>/)[0]
    expect(list.replace(/<[^>]+>/g, '')).toBe('第 5 回合对方回手随从第 4 回合对方回牌库牌名未知回合未知己方回手随从')
    expect(list.match(/class="card-label"/g)).toHaveLength(2)
    expect(list).toContain('<span>牌名未知</span>')
    expect(html(false, data)).toContain('上次快照 · 新 → 旧')
    expect(html(true, data)).toEqual(page)
  })

  it('keeps all three history filters independent and ignores destination on other events', () => {
    const event = { turn: 3, side: 'me', card_id: 'A', destination: 'HAND' }
    const page = html(true, { ...tracker, play_history: [event], death_history: [event], return_history: [event] })
    const radios = [...page.matchAll(/<input [^>]*type="radio"[^>]*name="([^"]+)"[^>]*>/g)]
    expect(radios).toHaveLength(9)
    expect(new Set(radios.filter(m => m[0].includes('checked')).map(m => m[1])).size).toBe(3)
    expect(page).toContain('class="return-filter"')
    expect(page.match(/<span>回手<\/span>/g)).toHaveLength(1)
  })

  it('hides absent and empty returns and suppresses the entire list when a row is invalid', () => {
    expect(html(true)).not.toContain('return-records')
    expect(html(true, { return_history: [] })).not.toContain('return-records')
    const good = { turn: 3, side: 'me', card_id: 'DONT_RENDER', destination: 'HAND' }
    for (const return_history of [
      null, {}, [null], [good, { ...good, turn: 0 }], [good, { ...good, side: 'other' }],
      [good, { ...good, card_id: ' ' }], ...[undefined, null, 'hand', 'SECRET', 'GRAVEYARD', 1]
        .map(destination => [good, { ...good, destination }]),
    ]) {
      const page = html(true, { ...tracker, return_history })
      expect(page).toContain('回手与回牌库记录无法核对')
      expect(page).not.toMatch(/return-filter|return-history|DONT_RENDER/)
      expect(page).toContain('免费牌 ×2')
    }
  })

  it('lists confirmed causes separately from hand and deck sources and keeps hidden names anonymous', () => {
    const graveyard_history = Object.freeze([
      { turn: null, side: 'me', card_id: 'A', source: 'HAND', cause: 'discard' },
      { turn: 2, side: 'opponent', card_id: null, source: 'DECK', cause: 'burned', name: 'PRIVATE' },
      { turn: 3, side: 'opponent', card_id: null, source: 'HAND', cause: null, entity_id: 'HIDDEN' },
      { turn: 3, side: 'me', card_id: 'B', source: 'DECK', cause: null },
    ])
    const data = { faces: tracker.faces, graveyard_history }
    const page = html(true, data)
    expect(page).toContain('<details class="graveyard-records"><summary>手牌与牌库入墓 · 4')
    expect(page).toContain('按入墓时控制方筛选')
    expect(page).toContain('其余只标来源')
    expect(page).toContain('爆牌不代表手牌已满')
    expect(page).toContain('不等于复活池')
    expect(page).not.toMatch(/PRIVATE|HIDDEN|death-history|play-history|return-history/)
    expect(page.replace(/<[^>]+>|\s/g, '')).toContain('全部4己方2对方2')
    const list = page.match(/<ol class="graveyard-history".*?<\/ol>/)[0]
    expect(list).toContain('tabindex="0"')
    expect(list.replace(/<[^>]+>/g, '')).toBe('第 3 回合己方牌库随从第 3 回合对方手牌牌名未知第 2 回合对方爆牌牌名未知回合未知己方弃牌免费牌')
    expect(list.match(/class="card-label"/g)).toHaveLength(2)
    expect(list.match(/<span>牌名未知<\/span>/g)).toHaveLength(2)
    expect(html(false, data)).toContain('上次快照 · 新 → 旧')
    expect(html(true, data)).toEqual(page)
  })

  it('keeps the graveyard filter and causes independent of the three other histories', () => {
    const event = { turn: 3, side: 'me', card_id: 'A', destination: 'HAND', source: 'DECK', cause: 'burned' }
    const page = html(true, { ...tracker, play_history: [event], death_history: [event],
      return_history: [event], graveyard_history: [event] })
    const radios = [...page.matchAll(/<input [^>]*type="radio"[^>]*name="([^"]+)"[^>]*>/g)]
    expect(radios).toHaveLength(12)
    expect(new Set(radios.filter(m => m[0].includes('checked')).map(m => m[1])).size).toBe(4)
    expect(page).toContain('class="graveyard-filter"')
    expect(page.match(/<span>爆牌<\/span>/g)).toHaveLength(1)
    expect(page.match(/<span>回手<\/span>/g)).toHaveLength(1)
  })

  it('hides absent and empty graveyard records and rejects missing or conflicting evidence as a whole', () => {
    expect(html(true)).not.toContain('graveyard-records')
    expect(html(true, { graveyard_history: [] })).not.toContain('graveyard-records')
    const good = { turn: 3, side: 'me', card_id: 'DONT_RENDER', source: 'HAND', cause: 'discard' }
    for (const graveyard_history of [
      null, {}, [null], [good, { ...good, turn: 0 }], [good, { ...good, side: 'other' }],
      [good, { ...good, card_id: ' ' }], [good, { ...good, source: 'DECK' }],
      ...[undefined, null, 'hand', 'SECRET', 'PLAY', 1].map(source => [good, { ...good, source, cause: null }]),
      ...[undefined, 'burned', 'unknown', 0, false].map(cause => [good, { ...good, cause }]),
    ]) {
      const page = html(true, { ...tracker, graveyard_history })
      expect(page).toContain('手牌与牌库入墓记录无法核对')
      expect(page).not.toMatch(/graveyard-filter|graveyard-history|DONT_RENDER/)
      expect(page).toContain('免费牌 ×2')
    }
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
