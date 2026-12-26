import { describe, expect, it } from 'vitest'
import { advanceDraws, drawScope } from '../src/recentDraws'

const draw = (seq, card_id = 'A') => ({ seq, card_id })
const baseline = advanceDraws(undefined, 'game', [draw(1)], 0)
const pair = advanceDraws(baseline, 'game', [draw(1), draw(2), draw(3)], 500)

describe('draw highlights', () => {
  it('tracks successive unnamed games by service and reset epoch', () => {
    const first = drawScope(true, 'service', null, 1)
    const next = drawScope(true, 'service', undefined, 2)
    const start = advanceDraws(undefined, first, [], 0)
    const shown = advanceDraws(start, first, [draw(1)], 500)
    expect(shown.active).toHaveLength(1)
    const reset = advanceDraws(shown, next, [draw(1)], 1000)
    expect(reset.active).toEqual([])
    expect(advanceDraws(reset, next, [draw(1), draw(2)], 1500).active.map(d => d.seq)).toEqual([2])
    expect(drawScope(true, 'another', null, 1)).not.toEqual(first)
    expect(drawScope(false, 'service', null, 1)).toBeUndefined()
    expect(drawScope(true, 'service', null, null)).toBeUndefined()
  })

  it('starts at the snapshot cursor and keeps separate copies of the same card', () => {
    expect(baseline.active).toEqual([])
    expect(pair.active).toEqual([{ ...draw(2), until: 4500 }, { ...draw(3), until: 4500 }])
    expect(advanceDraws(pair, 'game', [draw(2), draw(3)], 1000)).toBe(pair)
    const empty = advanceDraws(undefined, 'game', [], 0)
    expect(advanceDraws(empty, 'game', [draw(1)], 500).active).toHaveLength(1)
  })

  it('expires each batch on its own deadline even if it falls off the rolling history', () => {
    const next = advanceDraws(pair, 'game', [draw(4, 'B')], 1500)
    expect(advanceDraws(next, 'game', [draw(4, 'B')], 4499)).toBe(next)
    expect(next.active.map(d => d.seq)).toEqual([2, 3, 4])
    const one = advanceDraws(next, 'game', [draw(4, 'B')], 4500)
    expect(one.active).toEqual([{ ...draw(4, 'B'), until: 5500 }])
    const expired = advanceDraws(one, 'game', [], 5500)
    expect(expired.active).toEqual([])
    expect(advanceDraws(expired, 'game', [draw(3), draw(4, 'B')], 6000)).toBe(expired)
  })

  it('silently takes a fresh baseline across sessions, disconnects and malformed snapshots', () => {
    expect(advanceDraws(pair, 'other', [draw(5)], 600).active).toEqual([])
    const disconnected = advanceDraws(pair, undefined, [draw(4)], 600)
    expect(disconnected).toBeUndefined()
    expect(advanceDraws(disconnected, 'game', [draw(5)], 700).active).toEqual([])
    for (const events of [undefined, {}, [null], [draw(0)], [draw(3.2)], [draw(4, ' ')],
      [draw(4), draw(4)], [draw(5), draw(4)], Array.from({ length: 11 }, (_, i) => draw(i + 1))]) {
      const reset = advanceDraws(pair, 'game', events, 600)
      expect(reset).toBeUndefined()
      expect(advanceDraws(reset, 'game', [draw(6)], 700).active).toEqual([])
    }
  })
})
