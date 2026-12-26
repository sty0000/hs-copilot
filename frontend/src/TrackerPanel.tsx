import React from 'react'
import type { ReferenceState } from './deckReference'
import './tracker.css'

type Odds = { card_id: string; remaining: number; next_draw: number | null; within_draws: number | null }
const sources = { deck: '抽取', returned: '回手', generated: '生成', unknown: '来源未知' }
const triggers = { spell: '施法必触发', minion: '下怪必触发', attack: '攻击相关', other: '其他' }
type Trigger = keyof typeof triggers
export type PublicTracker = {
  manual_reference?: boolean
  zone_counts?: {
    own_hand: number | null
    own_deck: number | null
    opponent_hand: number | null
    opponent_deck: number | null
  }
  hand_order_known?: boolean
  elapsed_seconds?: number | null
  board_attack?: [number, number]
  fatigue?: [number, number]
  faces?: Record<string, { name: string; cost: number | null }>
  remaining_deck?: { cards: Odds[]; exact: boolean; draws: number }
  held_cards?: { turns: number; source: keyof typeof sources }[]
  own_played_counts?: Record<string, number>
  opponent_played_counts?: Record<string, number>
  secret_slots?: { candidates: Trigger[]; excluded: Trigger[] }[]
}

const odds = (value: number | null) => value == null ? '—' : (value * 100).toFixed(1) + '%'
const pair = (values?: number[]) => values?.join(' / ') ?? '—'
const clock = (sec: number) => [Math.floor(sec / 60), sec % 60].map(n => String(n).padStart(2, '0')).join(':')

export function TrackerPanel({ tracker, turn, live, reference, referenceFailed }: {
  tracker: PublicTracker; turn: number; live: boolean; reference?: ReferenceState; referenceFailed?: boolean
}) {
  const { elapsed_seconds, board_attack, fatigue, held_cards = [], secret_slots = [] } = tracker
  const manual = tracker.manual_reference
  const estimate = manual && live && reference?.active && reference.eligible &&
    reference.cards.reduce((n, card) => n + card.remaining, 0) === tracker.zone_counts?.own_deck
  const faces = estimate ? { ...tracker.faces, ...Object.fromEntries(reference.cards.map(c => [c.card_id, c])) }
    : tracker.faces ?? {}
  const deck = manual ? undefined : tracker.remaining_deck
  const cards = estimate ? reference.cards.map(c => ({ ...c, next_draw: null, within_draws: null })) : deck?.cards || []
  const name = (id: string) => faces[id]?.name || id
  const cost = (id: string) => faces[id]?.cost ?? Infinity
  const rows = [...cards].sort((a, b) =>
    cost(a.card_id) - cost(b.card_id) || name(a.card_id).localeCompare(name(b.card_id), 'zh-CN'))
  const played = (counts: Record<string, number> = {}) =>
    Object.entries(counts).map(([id, n]) => name(id) + (n > 1 ? ' ×' + n : '')).join('、') || '暂无'
  const visibleOdds = live && deck?.exact
  const referenceNotice = !live ? '等待日志恢复同步' : reference?.reason ||
    (referenceFailed ? '手选牌表读取失败，正在重试' : estimate ? '牌库已空' : '正在核对手选牌表')
  const ordered = tracker.hand_order_known === true && tracker.zone_counts?.opponent_hand === held_cards.length
  const slots = ordered ? held_cards : [...held_cards].sort((a, b) => b.turns - a.turns)
  return <section className="tracker-panel" aria-label="公开记牌">
    <div className="turn-strip">
      <b>第 {turn} 回合 · {live && elapsed_seconds != null ? clock(elapsed_seconds) : '—'}</b>
      <span title="己方 / 对方随从面板攻击力">场攻 {pair(board_attack)}</span>
      <span title="己方 / 对方疲劳计数">疲劳 {pair(fatigue)}</span>
    </div>
    <details open>
      <summary>剩余牌表 <small>{manual ? '本局手选 · 仅估算' : !live ? '上次快照' : !deck?.exact ? '牌表待核实' : '均匀抽牌概率'}</small></summary>
      {rows.length > 0 ? <div className="deck-scroll">
        <table><thead><tr><th>费用</th><th>卡牌</th><th>余</th>{!manual && <><th>下抽</th><th>{deck?.draws} 抽内</th></>}</tr></thead>
          <tbody>{rows.map(row => <tr key={row.card_id}>
            <td>{faces[row.card_id]?.cost ?? '—'}</td><td title={name(row.card_id)}>{name(row.card_id)}</td>
            <td>×{row.remaining}</td>{!manual && <><td>{visibleOdds ? odds(row.next_draw) : '—'}</td>
            <td>{visibleOdds ? odds(row.within_draws) : '—'}</td></>}
          </tr>)}</tbody>
        </table>
      </div> : <p>{manual ? referenceNotice : deck?.exact ? '牌库已空' : '等待可识别的己方牌表'}</p>}
    </details>
    {slots.length > 0 && <div className="held-row">
      <small>对方手牌 · {ordered ? '按槽位' : '位置未知，按停留时长'}</small>
      {slots.map((slot, index) => <span key={index}>
        {ordered && <b>#{index + 1}</b>}{slot.turns} 回合 · {sources[slot.source] || sources.unknown}
      </span>)}
    </div>}
    {secret_slots.map((slot, index) => <p key={index}>奥秘候选 {index + 1} · {slot.candidates.map(t => triggers[t]).join(' / ')}
      {!!slot.excluded.length && <small> 已排除 {slot.excluded.map(t => triggers[t]).join('、')}</small>}
    </p>)}
    <details><summary>双方公开出牌</summary>
      <p>己方 · {played(tracker.own_played_counts)}</p><p>对方 · {played(tracker.opponent_played_counts)}</p>
    </details>
  </section>
}
