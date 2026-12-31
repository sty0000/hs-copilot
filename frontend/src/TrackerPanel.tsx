import React, { useState, useSyncExternalStore } from 'react'
import { SlidersHorizontal } from 'lucide-react'
import type { ReferenceState } from './deckReference'
import { useCardInspector } from './CardInspector'
import type { DrawEvent } from './recentDraws'
import './tracker.css'

type Odds = { card_id: string; remaining: number; next_draw: number | null; within_draws: number | null }
type HistoryEntry = { turn: number | null; side: 'me' | 'opponent'; card_id: string | null }
type PublicPlay = HistoryEntry & { card_id: string }
type BoardReturn = HistoryEntry & { destination: 'HAND' | 'DECK' }
type ShuffleMove = HistoryEntry & { source: 'HAND' | 'CREATED' }
type GraveyardMove = HistoryEntry & (
  { source: 'HAND'; cause: 'discard' | null } | { source: 'DECK'; cause: 'burned' | null }
)
const sources = { deck: '抽取', returned: '回手', generated: '生成', coin: '硬币', unknown: '来源未知' }
type HeldCard = {
  turns: number
  source: keyof typeof sources
  arrival?: 'opening' | number
  known_card_id?: string
  creator_card_id?: string
}
const triggers = { spell: '施法必触发', minion: '下怪必触发', attack: '攻击相关', other: '其他' }
type Trigger = keyof typeof triggers
type SecretProbe = { action: string; turn: number | null }
type NamedSecret = { card_id: string; trigger: Trigger }
type EliminatedSecret = NamedSecret & { turn?: number | null; action?: string; reason?: string }
type SecretSlot = {
  candidates: Trigger[]
  excluded: Trigger[]
  excluded_at?: { spell?: number; minion?: number }
  probes?: SecretProbe[]
  pool_scope?: 'class_format' | 'class_all' | 'unknown_pool' | 'no_catalog'
  secret_class?: string | null
  named_candidates?: NamedSecret[]
  eliminated_cards?: EliminatedSecret[]
  creator_card_id?: string
}
type MechanicSide = {
  corpses?: number
  cards_played_this_turn?: number
  spells_played?: number
  spell_schools?: string[]
  excavate?: number
  jade_golem?: number
  cthun?: [number, number]
  hero_power_uses?: number
  elemental_active?: boolean
}
type ResurrectMinion = { card_id: string; count: number; chance: number; distinct_chance: number | null }
type ResurrectSide = {
  total: number; known_total: number; distinct: number; unknown_deaths: number; minions: ResurrectMinion[]
}
type WeaponInfo = { card_id: string | null; attack: number; durability: number }
type SideboardRow = { owner_card_id: string | null; card_id: string; count: number }

const classNames: Record<string, string> = {
  DEATHKNIGHT: '死亡骑士', DEMONHUNTER: '恶魔猎手', DRUID: '德鲁伊', HUNTER: '猎人',
  MAGE: '法师', PALADIN: '圣骑士', PRIEST: '牧师', ROGUE: '潜行者', SHAMAN: '萨满祭司',
  WARLOCK: '术士', WARRIOR: '战士',
}
const formatNames: Record<string, string> = {
  standard: '标准', wild: '狂野', classic: '经典', twist: '幻变',
}
const schoolNames: Record<string, string> = {
  ARCANE: '奥', FIRE: '火', FROST: '冰', NATURE: '自', HOLY: '圣', SHADOW: '暗', FEL: '邪',
}

export type PublicTracker = {
  has_snapshot?: boolean
  turn_number?: number | null
  active_turn_side?: 'me' | 'opponent' | 'unknown'
  turn_timeout?: number | null
  format_type?: string
  game_type?: string
  own_class?: string | null
  opponent_class?: string | null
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
  effective_attack?: [number, number]
  hero_attack?: [number, number]
  weapons?: [WeaponInfo | null, WeaponInfo | null]
  fatigue?: [number, number]
  next_fatigue?: [number, number]
  faces?: Record<string, { name: string; cost: number | null; card_type?: string }>
  remaining_deck?: {
    cards: Odds[]; exact: boolean; draws: number; depleted?: string[]
    unknown_original?: boolean; unknown_transfer?: boolean
  }
  sideboard?: SideboardRow[]
  draw_odds?: Record<string, Record<string, number>>
  draw_epoch?: number | null
  recent_draws?: DrawEvent[]
  held_cards?: HeldCard[]
  own_played_counts?: Record<string, number>
  opponent_played_counts?: Record<string, number>
  play_history?: PublicPlay[]
  death_history?: HistoryEntry[]
  return_history?: BoardReturn[]
  graveyard_history?: GraveyardMove[]
  shuffle_history?: ShuffleMove[]
  resurrect_pool?: { me: ResurrectSide; opponent: ResurrectSide }
  mechanic_counters?: { me: MechanicSide; opponent: MechanicSide }
  secret_slots?: SecretSlot[]
}

export function hasReferenceList(tracker: PublicTracker) {
  const deck = tracker.remaining_deck
  return !tracker.manual_reference && deck?.exact !== true && !!deck?.cards?.length
}

const probability = (value: number | null): value is number => value != null && Number.isFinite(value) && value >= 0 && value <= 1
function odds(value: number | null) {
  if (!probability(value)) return '—'
  const rounded = (value * 100).toFixed(1)
  if (value < 1 && rounded === '100.0') return '>99.9%'
  if (value > 0 && rounded === '0.0') return '<0.1%'
  return rounded + '%'
}
const pair = (values?: number[]) => values?.join(' / ') ?? '—'
const clock = (sec: number) => [Math.floor(sec / 60), sec % 60].map(n => String(n).padStart(2, '0')).join(':')

function arrivalLabel({ arrival, turns }: HeldCard, current?: number | null) {
  if (current == null || !Number.isSafeInteger(current) || current < 1) return null
  // An older snapshot may have an age but no evidence of when the card entered.
  if (arrival === 'opening') return turns === current - 1 ? '起手' : null
  return typeof arrival === 'number' && Number.isSafeInteger(arrival) && arrival > 0 &&
    arrival <= current && turns === current - arrival ? `T${arrival}` : null
}

function secretSummary(slot: SecretSlot, current?: number | null) {
  if (!Array.isArray(slot.candidates) || !Array.isArray(slot.excluded)) return '待确认'
  const candidates = [...new Set(slot.candidates)].filter(t => Object.keys(triggers).includes(t))
  const excluded = [...new Set(slot.excluded)].filter((t): t is 'spell' | 'minion' =>
    (t === 'spell' || t === 'minion') && !candidates.includes(t))
  if (excluded.length === 0 && (slot.pool_scope === 'class_format' || slot.pool_scope === 'class_all') &&
      Array.isArray(slot.named_candidates) && (slot.eliminated_cards?.length ?? 0) > 0) {
    const active = (Object.keys(triggers) as (keyof typeof triggers)[]).filter(t => slot.named_candidates!.some(c => c.trigger === t))
    return active.length > 0 ? active.map(t => triggers[t]).join(' / ') : '当前池无匹配候选'
  }
  const evidence = excluded.map(t => {
    const at = slot.excluded_at?.[t]
    if (current == null || !Number.isSafeInteger(current) || typeof at !== 'number' ||
        !Number.isSafeInteger(at) || at < 1 || at > current) return null
    return ` · T${at} ${t === 'spell' ? '施法' : '下怪'}未触发`
  })
  return <>
    {candidates.map(t => triggers[t]).join(' / ')}
    {evidence.some(Boolean)
      ? excluded.map((t, i) => <small key={t}><br />已排除 {triggers[t]}{evidence[i]}</small>)
      : excluded.length > 0 && <small> 已排除 {excluded.map(t => triggers[t]).join('、')}</small>}
  </>
}

function SecretDetails({ slot, index, format, name, inspector }: {
  slot: SecretSlot; index: number; format?: string
  name: (id: string) => string; inspector: ReturnType<typeof useCardInspector>
}) {
  const named = slot.named_candidates ?? []
  const eliminated = slot.eliminated_cards ?? []
  const scope = slot.pool_scope
  if (!scope && !named.length && !eliminated.length) return null
  const clsLabel = slot.secret_class ? (classNames[slot.secret_class] || slot.secret_class) : null
  const fmtLabel = format && formatNames[format] ? formatNames[format] : null
  const scopeText = scope === 'class_format'
    ? [fmtLabel, clsLabel].filter(Boolean).join(' · ')
    : scope === 'class_all'
      ? `${clsLabel ?? '职业'} · 全模式池`
      : scope === 'unknown_pool'
        ? '跨职业或来源不明 · 池范围未限定'
        : '导入本地卡库后显示具名候选'
  return <div className="secret-named" aria-label={`奥秘 ${index + 1} 具名候选`}>
    <small className="secret-scope">
      {scopeText}
      {slot.creator_card_id && <> · 来源 {name(slot.creator_card_id)}</>}
      {named.length > 0 && <> · 剩余 {named.length} 种</>}
      {(scope === 'class_format' || scope === 'class_all') && named.length === 0 && eliminated.length > 0 &&
        <> · 剩余 0 种（可能来自衍生/跨职业）</>}
    </small>
    {named.length > 0 && <ul className="secret-chips">
      {named.map(item => <li key={item.card_id}>
        {inspector.label(item.card_id, name(item.card_id), `secret-${index}`)}
      </li>)}
    </ul>}
    {eliminated.length > 0 && <details className="secret-eliminated">
      <summary>已排除 {eliminated.length} 种（查看依据）</summary>
      <ul>{eliminated.map(item => <li key={item.card_id}>
        {inspector.label(item.card_id, name(item.card_id), `secret-elim-${index}`)}
        <small>{item.turn ? `T${item.turn} ` : ''}{item.reason || '试探未触发'}</small>
      </li>)}</ul>
    </details>}
  </div>
}

function recentDrawCount(deck: PublicTracker['remaining_deck'], draws: DrawEvent[]) {
  if (deck?.exact !== true || draws.length !== 1) return null
  const id = draws[0].card_id
  const matches = deck.cards.filter(row => row.card_id === id)
  // An absent row alone cannot establish depletion, especially for generated cards.
  if (deck.depleted?.includes(id)) return matches.length ? null : '已耗尽'
  if (matches.length !== 1) return null
  const copies = matches[0].remaining
  return Number.isSafeInteger(copies) && copies > 0 ? `余 ${copies} 张` : null
}

const horizons = Array.from({ length: 9 }, (_, i) => String(i + 2))

// Share the same height budget between automatic layout and the scrollport.
// A shrinking deck must not suddenly hide its most expensive cards when locked.
const minRow = 19
// A single title bar and icon counters leave more space for the live list.
const reservedHeight = (glance?: boolean) => glance ? 176 : 276
const handHeight = 82
function onResize(update: () => void) {
  window.addEventListener('resize', update)
  return () => window.removeEventListener('resize', update)
}
export function fitsSingleColumn(kinds: number, height: number, glance = false) {
  return kinds <= (glance ? 24 : 16) && kinds * minRow <= height - reservedHeight(glance) - handHeight
}

function useDeckSetting(key: string, options: string[], fallback = options[0]) {
  const [value, setValue] = useState(() => {
    try {
      const saved = localStorage.getItem(key)
      if (saved && options.includes(saved)) return saved
    } catch { /* Use the default when storage is blocked. */ }
    return fallback
  })
  const [temporary, setTemporary] = useState(false)
  function choose(next: string) {
    setValue(next)
    try {
      localStorage.setItem(key, next)
      setTemporary(false)
    } catch {
      setTemporary(true)
    }
  }
  return [value, choose, temporary] as const
}

function groupedOdds(rows: Odds[]) {
  // For uniform draws without replacement the odds depend only on copies left.
  const groups = new Map<number, Odds>()
  for (const row of rows) {
    const prior = groups.get(row.remaining)
    if (!Number.isSafeInteger(row.remaining) || row.remaining <= 0 ||
        !probability(row.next_draw) || !probability(row.within_draws) || row.within_draws < row.next_draw ||
        (prior && (prior.next_draw !== row.next_draw || prior.within_draws !== row.within_draws))) return []
    groups.set(row.remaining, row)
  }
  return [...groups.values()].sort((a, b) => a.remaining - b.remaining)
}

// Use the table only as a whole. An older or incomplete snapshot can still
// display its labelled default, never a default value under the user's N.
function supportsHorizons(groups: Odds[], table: PublicTracker['draw_odds'], base?: number) {
  if (!table || !groups.length || !horizons.includes(String(base))) return false
  return groups.every(group => {
    const series = table[group.remaining]
    if (!series || series[String(base)] !== group.within_draws) return false
    let previous = group.next_draw!
    for (const n of horizons) {
      const value = series[n]
      if (!probability(value) || value < previous) return false
      previous = value
    }
    return true
  })
}

function validEntry(row: HistoryEntry) {
  return row && (row.side === 'me' || row.side === 'opponent') &&
    (row.turn === null || (Number.isSafeInteger(row.turn) && row.turn > 0)) &&
    (row.card_id === null || (typeof row.card_id === 'string' && row.card_id.trim().length > 0))
}

function recentPlays(tracker: PublicTracker): PublicPlay[] {
  const history = tracker.play_history
  if (!Array.isArray(history) || !history.length) return []
  // The timeline must never introduce a name or a copy outside the public totals.
  const remaining = {
    me: new Map(Object.entries(tracker.own_played_counts ?? {})),
    opponent: new Map(Object.entries(tracker.opponent_played_counts ?? {})),
  }
  for (const play of history) {
    if (!validEntry(play) || play.card_id === null) return []
    const side = remaining[play.side]
    const copies = side.get(play.card_id) ?? 0
    if (!Number.isSafeInteger(copies) || copies < 1) return []
    side.set(play.card_id, copies - 1)
  }
  return history.slice().reverse()
}

function bySide<T extends HistoryEntry>(all: T[]) {
  return { all, me: all.filter(p => p.side === 'me'), opponent: all.filter(p => p.side === 'opponent') }
}

export function publicPlays(tracker: PublicTracker) {
  // Validate the entire public record before splitting it into views.
  return bySide(recentPlays(tracker))
}

function boardHistory<T extends HistoryEntry>(history: T[] | undefined, extraCheck?: (row: T) => boolean) {
  // Zone movements are independent of played-card totals.
  if (!Array.isArray(history)) return null
  for (const row of history) if (!validEntry(row) || (extraCheck && !extraCheck(row))) return null
  return bySide(history.slice().reverse())
}

const playSides = { all: '全部', me: '己方', opponent: '对方' }
type PlaySide = keyof typeof playSides
const historyLabels = {
  play: { title: '已确认出牌', filter: '按打出方筛选', empty: '出牌明细，可查看下方汇总。' },
  death: { title: '随从死亡记录', filter: '按死亡时控制方筛选', empty: '随从死亡记录。' },
  return: { title: '回手与回牌库', filter: '按离场时控制方筛选', empty: '回手或回牌库记录。' },
  graveyard: { title: '手牌与牌库入墓', filter: '按入墓时控制方筛选', empty: '手牌或牌库入墓记录。' },
  shuffle: { title: '洗入牌库', filter: '按洗入方筛选', empty: '洗入牌库记录。' },
}

function graveyardLabel(row: GraveyardMove) {
  if (row.cause === 'discard') return '弃牌'
  if (row.cause === 'burned') return '爆牌'
  return row.source === 'HAND' ? '手牌' : '牌库'
}

function HistoryList({ kind, entries, name, inspector, totals }: {
  kind: keyof typeof historyLabels
  entries: Record<PlaySide, (HistoryEntry | BoardReturn | GraveyardMove | ShuffleMove)[]>
  name: (id: string) => string
  inspector: ReturnType<typeof useCardInspector>
  totals?: (side: PublicPlay['side']) => React.ReactNode
}) {
  const group = React.useId()
  const [side, select] = useState<PlaySide>('all')
  const rows = entries[side]
  const { title, filter, empty } = historyLabels[kind]
  return <>
    <div className={`${kind}-filter`} data-history-filter role="radiogroup" aria-label={filter}>
      {(['all', 'me', 'opponent'] as const).map(value =>
        <label key={value}>
          <input type="radio" name={group} value={value} checked={side === value}
            onChange={() => { inspector.dismiss(); select(value) }} />
          <span>{playSides[value]} {entries[value].length}</span>
        </label>)}
    </div>
    {rows.length > 0
      ? <ol className={`${kind}-history`} data-history-list key={side} tabIndex={0}
        aria-label={`${side === 'all' ? '' : playSides[side]}${title}，从新到旧`}>
        {rows.map((row, i) => {
          const { turn, side: player, card_id } = row
          const index = rows.length - i - 1
          return <li key={index}>
            <span>{turn === null ? '回合未知' : `第 ${turn} 回合`}</span>
            <b data-side={player}>{playSides[player]}</b>
            {kind === 'return' && 'destination' in row &&
              <span>{row.destination === 'HAND' ? '回手' : '回牌库'}</span>}
            {kind === 'graveyard' && 'cause' in row && <span>{graveyardLabel(row)}</span>}
            {kind === 'shuffle' && 'source' in row &&
              <span>{row.source === 'HAND' ? '手牌洗回' : '生成洗入'}</span>}
            {card_id === null ? <span>牌名未知</span> : inspector.label(card_id, name(card_id), `${kind}-${side}-${index}`)}
          </li>
        })}
      </ol>
      : <p role="status">暂无{playSides[side]}{empty}</p>}
    {totals && <details className="play-totals" onToggle={e => { if (!e.currentTarget.open) inspector.dismiss() }}>
      <summary>按牌名汇总</summary>
      {side !== 'opponent' && totals('me')}
      {side !== 'me' && totals('opponent')}
    </details>}
  </>
}

function formatCounterPills(side: MechanicSide): string[] {
  const pills: string[] = []
  if (side.corpses != null) pills.push(`尸体 ${side.corpses}`)
  if (side.cards_played_this_turn) pills.push(`本回 ${side.cards_played_this_turn} 牌`)
  if (side.spells_played) {
    const schools = side.spell_schools?.length
      ? ` (${side.spell_schools.map(s => schoolNames[s] || s).join('/')})` : ''
    pills.push(`法术 ${side.spells_played}${schools}`)
  }
  if (side.excavate) pills.push(`发掘 ${side.excavate}`)
  if (side.jade_golem) pills.push(`青玉 ${side.jade_golem}/${side.jade_golem}`)
  if (side.cthun) pills.push(`克苏恩 ${side.cthun[0]}/${side.cthun[1]}`)
  if (side.hero_power_uses) pills.push(`技能 ${side.hero_power_uses}`)
  if (side.elemental_active) pills.push('元素连击')
  return pills
}

function MechanicBar({ counters }: { counters?: PublicTracker['mechanic_counters'] }) {
  if (!counters) return null
  const own = formatCounterPills(counters.me || {})
  const opp = formatCounterPills(counters.opponent || {})
  if (!own.length && !opp.length) return null
  return <div className="mechanic-bar" aria-label="本局机制计数">
    {own.length > 0 && <div className="mechanic-side" data-side="me">
      <b>己</b>{own.map(item => <span key={item}>{item}</span>)}
    </div>}
    {opp.length > 0 && <div className="mechanic-side" data-side="opponent">
      <b>对</b>{opp.map(item => <span key={item}>{item}</span>)}
    </div>}
  </div>
}

function ResurrectPoolPanel({ pool, name, inspector }: {
  pool: NonNullable<PublicTracker['resurrect_pool']>
  name: (id: string) => string
  inspector: ReturnType<typeof useCardInspector>
}) {
  const [side, setSide] = useState<'me' | 'opponent'>(pool.me.total >= pool.opponent.total ? 'me' : 'opponent')
  const active = pool[side]
  return <details className="resurrect-pool" onToggle={e => { if (!e.currentTarget.open) inspector.dismiss() }}>
    <summary>可复活随从池 · 己 {pool.me.total} / 对 {pool.opponent.total}</summary>
    <p><small>基于本次同步的已确认随从死亡。随机复活按张数占比，发现复活按种类占比。</small></p>
    <div className="resurrect-tabs" role="tablist" aria-label="按双方查看可复活池">
      {(['me', 'opponent'] as const).map(key =>
        <button type="button" role="tab" key={key} aria-selected={side === key}
          onClick={() => { inspector.dismiss(); setSide(key) }}>
          {key === 'me' ? '己方' : '对方'} · {pool[key].distinct} 种 / {pool[key].total} 只
        </button>)}
    </div>
    {active.minions.length > 0 ? <ol className="resurrect-list">
      {active.minions.map(item => <li key={item.card_id}>
        {inspector.label(item.card_id, name(item.card_id), `res-${side}`)}
        <b>×{item.count}</b>
        <small title="按张数随机复活概率 / 按种类发现概率">
          {odds(item.chance)}{item.distinct_chance != null && ` · 发现 ${odds(item.distinct_chance)}`}
        </small>
      </li>)}
    </ol> : <p>暂无可核实的死亡随从。</p>}
    {active.unknown_deaths > 0 && <p><small>另有 {active.unknown_deaths} 只未公开牌名的死亡随从。</small></p>}
  </details>
}

// Native Tab scrolling treats the area underneath sticky headers as visible.
// Correct only overlapping keyboard targets, before the inspector anchors its popup.
export function revealTrackerFocus(target: HTMLElement) {
  if (!target.matches(':focus-visible') || target.closest('.card-face')) return
  const overlay = target.closest<HTMLElement>('.overlay')
  if (!overlay) return
  const table = target.closest<HTMLElement>('.deck-scroll')
  function reveal(scroll: HTMLElement, header: Element | null) {
    if (!header) return
    const overlap = header.getBoundingClientRect().bottom + 4 - target.getBoundingClientRect().top
    if (overlap > 0) scroll.scrollTop -= Math.ceil(overlap)
  }
  // Bring the row below its own column headings before measuring the outer overlap.
  if (table) reveal(table, table.querySelector('th'))
  reveal(overlay, overlay.querySelector('.tracker-pinned'))
}

export function TurnStrip({ tracker, turn, live }: { tracker: PublicTracker; turn: number; live: boolean }) {
  const {
    elapsed_seconds, board_attack, effective_attack, weapons, fatigue, next_fatigue,
    turn_number = turn, active_turn_side, turn_timeout,
  } = tracker
  const remaining = live && elapsed_seconds != null && turn_timeout != null && turn_timeout > 0
    ? Math.max(0, turn_timeout - elapsed_seconds) : null
  const rope = remaining != null && remaining <= 15
  const showEffective = effective_attack && board_attack &&
    (effective_attack[0] !== board_attack[0] || effective_attack[1] !== board_attack[1])
  const weaponNote = weapons?.some(Boolean)
    ? `武器 ${weapons[0] ? `${weapons[0].attack}/${weapons[0].durability}` : '—'} / ${weapons[1] ? `${weapons[1].attack}/${weapons[1].durability}` : '—'}`
    : null
  const fatigueTip = next_fatigue ? `己方 / 对方疲劳计数（下抽将受 -${next_fatigue[0]} / -${next_fatigue[1]} 伤害）` : '己方 / 对方疲劳计数'
  return <div className="turn-strip" data-rope={rope || undefined}>
    <b>
      {turn_number == null ? '回合待确认' : <>
        第 {turn_number} 回合 · {live && elapsed_seconds != null ? clock(elapsed_seconds) : '—'}
        {remaining != null && <small className="turn-rem" data-rope={rope || undefined}> 剩{remaining}s</small>}
      </>}
      {live && active_turn_side && active_turn_side !== 'unknown' &&
        <em className="turn-owner" data-side={active_turn_side}>
          {active_turn_side === 'me' ? '己方' : '对手'}
        </em>}
    </b>
    <span title={showEffective ? `可攻击总伤（含英雄/风怒/排除冻结休眠）${pair(effective_attack)} · 面板随从 ${pair(board_attack)}` : '己方 / 对方随从面板攻击力'}>
      场攻 {pair(board_attack)}{showEffective && <small className="eff-atk"> (可攻 {pair(effective_attack)})</small>}
    </span>
    {weaponNote && <span className="weapon-badge" title="双方当前武器攻击/耐久">{weaponNote}</span>}
    <span title={fatigueTip}>
      疲劳 {pair(fatigue)}{fatigue && (fatigue[0] > 0 || fatigue[1] > 0) && next_fatigue &&
        <small> (-{next_fatigue[0]}/-{next_fatigue[1]})</small>}
    </span>
  </div>
}

function OpponentPlays({ plays, faces, inspector }: {
  plays: PublicPlay[]; faces: PublicTracker['faces']; inspector: ReturnType<typeof useCardInspector>
}) {
  // Already checked against public totals and ordered newest first. A replay
  // may start mid-match. Count observed plays only, never inferred copies.
  const seen = new Map<string, { turn: number | null; count: number }>()
  for (const { card_id, turn } of plays) {
    const row = seen.get(card_id)
    if (row) row.count++
    else seen.set(card_id, { turn, count: 1 })
  }
  return <section className="opponent-plays" aria-label="对手公开出牌">
    <header><strong>对手已出 · {seen.size} 种</strong><small>最近回合 / 出牌次数</small></header>
    {seen.size > 0 ? <ol className="deck-grid" data-single="true" aria-label="按最后一次打出从新到旧">
      {Array.from(seen, ([id, { turn, count }]) => {
        const face = faces?.[id]
        return <li key={id} data-multiple={count > 1 || undefined}>
          <span className="mana-cost">{face?.cost ?? '—'}</span>
          {inspector.label(id, face?.name || id, 'opponent-plays', 1, face?.card_type)}
          <small>{turn === null ? '—' : `T${turn}`}</small><b>×{count}</b>
        </li>
      })}
    </ol> : <p>暂无可核实的对手出牌。</p>}
    <p><small>仅统计本次同步的公开记录，可能缺少早期出牌。</small></p>
  </section>
}

export function TrackerPanel({ tracker, turn, live, reference, referenceFailed, pinned, snapshot, draws, playScope, glance, rival, dualRail }: {
  tracker: PublicTracker; turn: number; live: boolean; reference?: ReferenceState; referenceFailed?: boolean
  pinned?: boolean; snapshot?: string; draws?: DrawEvent[]; playScope?: string; glance?: boolean; rival?: boolean; dualRail?: boolean
}) {
  const [layout, chooseLayout, temporary] = useDeckSetting('hs-copilot.deck-layout.v1', ['auto', 'single', 'compact', 'table'])
  const [include, chooseDepleted, unsaved] = useDeckSetting('hs-copilot.depleted.v1', ['hide', 'show'])
  const [art, chooseArt, volatileArt] = useDeckSetting('hs-copilot.type-art.v1', ['on', 'off'])
  const [horizon, chooseHorizon, sessionOnly] = useDeckSetting('hs-copilot.draws.v1', horizons, '3')
  const [explain, setExplain] = useState(false)
  const { held_cards = [], secret_slots = [] } = tracker
  const manual = tracker.manual_reference
  const estimate = manual && live && reference?.active && reference.eligible &&
    reference.cards.reduce((n, card) => n + card.remaining, 0) === tracker.zone_counts?.own_deck
  const faces = estimate ? { ...tracker.faces, ...Object.fromEntries(reference.cards.map(c => [c.card_id, c])) }
    : tracker.faces ?? {}
  const deck = manual ? undefined : tracker.remaining_deck
  const referenceOnly = hasReferenceList(tracker)
  const oddsColumns = !manual && !referenceOnly
  const cards = estimate ? reference.cards.map(c => ({ ...c, next_draw: null, within_draws: null })) : deck?.cards || []
  const name = (id: string) => faces[id]?.name || id
  const cost = (id: string) => faces[id]?.cost ?? Infinity
  const depleted = live && deck?.exact ? deck.depleted ?? [] : []
  const empty = include === 'show' ? depleted.map(card_id => ({
    card_id, remaining: 0, next_draw: null, within_draws: null,
  })) : []
  const rows = [...cards, ...empty].sort((a, b) =>
    cost(a.card_id) - cost(b.card_id) || name(a.card_id).localeCompare(name(b.card_id), 'zh-CN'))
  const fits = useSyncExternalStore(onResize, () => fitsSingleColumn(rows.length, window.innerHeight, glance),
    () => fitsSingleColumn(rows.length, 720, glance))
  const single = layout === 'single' || (pinned && layout === 'auto' && fits)
  const compact = single || layout === 'compact' || (layout === 'auto' && rows.length > 10)
  const sideBySide = Boolean(dualRail && live && glance)
  const opponentView = live && glance && rival && !sideBySide
  const inspector = useCardInspector(
    JSON.stringify([snapshot, playScope, live, manual, layout, compact, estimate, include, opponentView, sideBySide]), art === 'on')
  const recent = live && draws ? draws : []
  const plays = publicPlays(tracker)
  const history = plays.all
  const deaths = boardHistory(tracker.death_history)
  const returns = boardHistory(tracker.return_history, row =>
    row.destination === 'HAND' || row.destination === 'DECK')
  const graveyard = boardHistory(tracker.graveyard_history, row =>
    (row.source === 'HAND' && (row.cause === null || row.cause === 'discard')) ||
    (row.source === 'DECK' && (row.cause === null || row.cause === 'burned')))
  const shuffles = boardHistory(tracker.shuffle_history, row =>
    row.source === 'HAND' || row.source === 'CREATED')
  const drawText = recent.map(e => name(e.card_id)).join('、')
  const drawCount = recentDrawCount(deck, recent)
  const rowStyle = (row: Odds, index: number) => ({
    className: !referenceOnly && row.remaining === 0 ? 'depleted' : undefined,
    'data-drawn': recent.some(e => e.card_id === row.card_id) || undefined,
    'data-multiple': !referenceOnly && row.remaining > 1 || undefined,
    'data-cost-end': index + 1 < rows.length && cost(row.card_id) !== cost(rows[index + 1].card_id) || undefined,
  })
  function played(player: PublicPlay['side']) {
    const side = playSides[player]
    const counts = player === 'me' ? tracker.own_played_counts : tracker.opponent_played_counts
    const entries = Object.entries(counts ?? {})
    return <p className="played-cards">{side} · {entries.length ? entries.map(([id, n], i) =>
      <React.Fragment key={id}>{i > 0 && '、'}{inspector.label(id, name(id), side, n)}</React.Fragment>
    ) : '暂无'}</p>
  }
  const groups = live && deck?.exact === true && Number.isSafeInteger(deck.draws) && deck.draws >= 1
    ? groupedOdds(cards) : []
  const visibleOdds = groups.length > 0
  const selectable = supportsHorizons(groups, tracker.draw_odds, deck?.draws)
  const count = selectable ? horizon : deck?.draws
  const within = (row: Odds) => selectable && row.remaining > 0
    ? tracker.draw_odds![row.remaining][horizon] : row.within_draws
  const referenceNotice = !live ? '等待日志恢复同步' : reference?.reason ||
    (referenceFailed ? '手选牌表读取失败，正在重试' : estimate ? '牌库已空' : '正在核对手选牌表')
  const ordered = tracker.hand_order_known === true && tracker.zone_counts?.opponent_hand === held_cards.length
  const slots = ordered ? held_cards : [...held_cards].sort((a, b) => b.turns - a.turns)
  const arrivals = slots.map(slot => arrivalLabel(slot, tracker.turn_number))
  const showEntry = arrivals.some(Boolean)
  const latest = plays.opponent[0]
  const sideboard = tracker.sideboard ?? []
  const resurrect = tracker.resurrect_pool
  const hasResurrect = !!resurrect && (resurrect.me.total > 0 || resurrect.opponent.total > 0)
  // Only the validated public timeline can supply a shortcut to an opponent card.
  const event = live && (drawText || latest) && <div className="draw-tools" role="status">
    {drawText ? <span title={drawText}><strong>刚抽到 · {drawText}</strong>{drawCount && <small> {drawCount}</small>}</span>
      : <><span className="last-opponent" title="最近一次有记录的对手公开出牌">
        对手已出{latest.turn !== null && ` · T${latest.turn}`}</span>
        {inspector.label(latest.card_id, name(latest.card_id), 'last-opponent')}</>}
  </div>
  const reserved = reservedHeight(glance)

  const ownDeckSection = <details open className="deck-list" data-odds={visibleOdds || undefined}
    onToggle={e => { if (!e.currentTarget.open) inspector.dismiss() }}>
    <summary>{referenceOnly ? '参考牌表' : '剩余牌表'}{!referenceOnly && cards.length > 0 && ` · ${cards.length} 种`}{' '}
      {!visibleOdds && <small>{manual ? '本局手选 · 仅估算' : !live ? '上次快照'
        : referenceOnly ? '逐牌数量待核实' : deck?.exact && !cards.length ? '牌库已空' : '牌表待核实'}</small>}</summary>
    <details className="deck-controls" key={playScope}>
      <summary title="牌表设置" aria-label="牌表设置"><SlidersHorizontal size={15} /></summary>
      <div className="deck-options">
        <label>布局<select className="deck-layout" aria-label="余牌布局" value={layout}
          onChange={e => chooseLayout(e.target.value)}>
          <option value="auto">自动</option><option value="single">单栏</option>
          <option value="compact">双栏</option><option value="table">明细</option>
        </select></label>
        {selectable && <label>概率<select aria-label="未来抽牌次数" value={horizon} onChange={e => chooseHorizon(e.target.value)}>
          {horizons.map(n => <option key={n} value={n}>{n} 抽内</option>)}
        </select></label>}
        {live && deck?.exact && <label title="按初始牌表显示已无剩余副本的牌">
          <input type="checkbox" checked={include === 'show'}
            onChange={e => chooseDepleted(e.target.checked ? 'show' : 'hide')} />
          显示耗尽牌 · {depleted.length}
        </label>}
        <label title="原创类型插图，仅作辨识，不表示稀有度">
          <input type="checkbox" checked={art === 'on'} onChange={e => chooseArt(e.target.checked ? 'on' : 'off')} />
          类型插图
        </label>
        {visibleOdds && <button type="button" className="odds-help" aria-expanded={explain}
          aria-label="抽牌概率说明" onClick={() => setExplain(!explain)}>均匀抽取 ?</button>}
      </div>
      {visibleOdds && explain && <p>从剩余 {cards.reduce((n, row) => n + row.remaining, 0)} 张中均匀抽取且不放回。
        下抽和未来 {count} 抽内分别表示下一张命中、从下一张起至少抽到一张该牌的概率。
        抽空为止，不计检索、置顶或洗入等效果。</p>}
      <p><small>悬停查牌 · 点击展开{referenceOnly ? ' · ? 表示余量未知，核实后恢复数量和概率。'
        : compact && rows.length > 0 && ' · 未标数量为 1 张'}</small></p>
    </details>
    {(temporary || unsaved || sessionOnly || volatileArt) && <p role="status">牌表设置仅本次生效。</p>}
    {rows.length > 0 && compact ? <>
      <ol className="deck-grid" data-single={single || undefined} tabIndex={0}
        aria-label={single ? '按费用从低到高' : '按费用从低到高，先左栏后右栏'}
        style={{ '--deck-rows': single ? rows.length : Math.ceil(rows.length / 2),
          '--reserved-height': `${reserved}px`, '--min-row': `${minRow}px`,
          '--preferred-height': `${pinned && layout === 'auto' ? reserved + handHeight : reserved}px` } as React.CSSProperties}>
        {rows.map((row, index) => <li key={row.card_id} {...rowStyle(row, index)}>
          <span className="mana-cost">{faces[row.card_id]?.cost ?? '—'}</span>
          {inspector.label(row.card_id, name(row.card_id), 'deck', 1, faces[row.card_id]?.card_type)}
          {referenceOnly ? <b role="img" aria-label="余量未知">?</b>
            : <b className={row.remaining === 1 ? 'single-copy' : undefined}>×{row.remaining}</b>}
        </li>)}
      </ol>
      {visibleOdds && <div className="copy-odds" title="按每种牌的剩余张数，显示均匀不放回抽取时至少抽中一张的概率">
        下抽 / {count} 抽内
        {groups.map(row => <span key={row.remaining}>
          <b>余 {row.remaining}</b> {odds(row.next_draw)} / {odds(within(row))}
        </span>)}
      </div>}
    </> : rows.length > 0 ? <div className="deck-scroll">
      <table><thead><tr><th>费用</th><th>卡牌</th><th>余</th>{oddsColumns && <><th>下抽</th><th>{count} 抽内</th></>}</tr></thead>
        <tbody>{rows.map((row, index) => <tr key={row.card_id} {...rowStyle(row, index)}>
          <td>{faces[row.card_id]?.cost ?? '—'}</td><td>{inspector.label(row.card_id, name(row.card_id))}</td>
          {referenceOnly ? <td aria-label="余量未知">?</td> : <td>×{row.remaining}</td>}
          {oddsColumns && <><td>{visibleOdds ? odds(row.next_draw) : '—'}</td>
          <td>{visibleOdds ? odds(within(row)) : '—'}</td></>}
        </tr>)}</tbody>
      </table>
    </div> : <p>{manual ? referenceNotice : deck?.exact ? '牌库已空'
      : deck?.unknown_original ? '变形前的牌名未知，暂停逐牌计数和概率。'
      : deck?.unknown_transfer ? (live ? '转手的牌尚未确认，暂停逐牌计数和概率。核实后自动恢复。' : '等待日志恢复同步')
      : '等待可识别的己方牌表'}</p>}
    {sideboard.length > 0 && <div className="live-sideboard" aria-label="套牌备牌">
      <small>备牌（牛头人 / 奇利亚斯）</small>
      <ul>{sideboard.map(row => <li key={`${row.owner_card_id ?? ''}-${row.card_id}`}>
        {inspector.label(row.card_id, name(row.card_id), 'sideboard', row.count)}
        {row.owner_card_id && <small>属 {name(row.owner_card_id)}</small>}
      </li>)}</ul>
    </div>}
  </details>

  const opponentHandSection = slots.length > 0 && <div className="held-row">
    <small>对方手牌 · {ordered ? '按槽位' : '位置未知，按停留时长'}</small>
    {showEntry && <small className="held-legend" title="起手指换牌结束时的手牌，T 为对局回合，— 表示入手时间未知">
      入手 · 持有 · 来源
    </small>}
    <ol data-timed={showEntry || undefined}>{slots.map((slot, index) => <li key={index} data-coin={slot.source === 'coin' || undefined}>
      {ordered && <b>#{index + 1}</b>}
      {showEntry && <strong className="held-arrival" title={arrivals[index] === '起手' ? '换牌结束时在手中'
        : arrivals[index] ? `${arrivals[index]} 入手` : '入手时间未知'}>{arrivals[index] ?? '—'}</strong>}
      <span>{slot.turns} 回合</span>
      <small>{sources[slot.source] || sources.unknown}</small>
      {slot.known_card_id && <div className="held-known" title="公开已知手牌">
        {inspector.label(slot.known_card_id, name(slot.known_card_id), `held-${index}`)}
      </div>}
      {!slot.known_card_id && slot.creator_card_id && <small className="held-creator" title={`由 ${name(slot.creator_card_id)} 生成`}>
        ← {name(slot.creator_card_id)}
      </small>}
    </li>)}</ol>
  </div>

  const secretSection = secret_slots.length > 0 && <div className="secret-section">
    {secret_slots.map((slot, index) => <div key={index} className="secret-card">
      <p>奥秘候选 {index + 1} · {secretSummary(slot, tracker.turn_number)}</p>
      <SecretDetails slot={slot} index={index} format={tracker.format_type} name={name} inspector={inspector} />
    </div>)}
  </div>

  return <section className="tracker-panel" data-dual={sideBySide || undefined} aria-label="公开记牌" onFocusCapture={e => revealTrackerFocus(e.target)}>
    {!pinned && <TurnStrip turn={turn} live={live} tracker={tracker} />}
    {live && <MechanicBar counters={tracker.mechanic_counters} />}
    {(!opponentView || drawText) && event}
    {sideBySide ? <div className="dual-rail-grid">
      <div className="rail-own">{ownDeckSection}</div>
      <div className="rail-opponent">
        {opponentHandSection}
        {secretSection}
        <OpponentPlays plays={plays.opponent} faces={tracker.faces} inspector={inspector} />
      </div>
    </div> : <>
      {!opponentView && ownDeckSection}
      {opponentHandSection}
      {secretSection}
      {opponentView && <OpponentPlays plays={plays.opponent} faces={tracker.faces} inspector={inspector} />}
    </>}
    <details onToggle={e => { if (!e.currentTarget.open) inspector.dismiss() }}>
      <summary>双方公开出牌{history.length > 0 && <small>{!live && '上次快照 · '}新 → 旧</small>}</summary>
      {tracker.play_history != null && <p><small>
        {history.length === 0 && (!Array.isArray(tracker.play_history) || tracker.play_history.length > 0)
          ? '逐条记录无法核对，仅显示汇总。'
          : '明细只统计已确认牌名的出牌。重连后可能缺少早期记录。'}
      </small></p>}
      {history.length > 0
        ? <HistoryList kind="play" key={playScope} entries={plays} name={name} inspector={inspector} totals={played} />
        : <>{played('me')}{played('opponent')}</>}
    </details>
    {tracker.death_history !== undefined && <details className="death-records"
      onToggle={e => { if (!e.currentTarget.open) inspector.dismiss() }}>
      <summary>随从死亡记录{deaths && ` · ${deaths.all.length}`}
        <small>{!live && '上次快照'}{!!deaths?.all.length && (live ? '新 → 旧' : ' · 新 → 旧')}</small>
      </summary>
      <p><small>仅本次同步的已确认死亡，按死亡时控制方记录，并非复活池。</small></p>
      {!deaths ? <p role="status">死亡记录无法核对。</p>
        : deaths.all.length === 0 ? <p>暂无已确认的随从死亡。</p>
        : <HistoryList kind="death" key={playScope} entries={deaths} name={name} inspector={inspector} />}
    </details>}
    {hasResurrect && <ResurrectPoolPanel key={playScope} pool={resurrect!} name={name} inspector={inspector} />}
    {tracker.return_history !== undefined && returns?.all.length !== 0 && <details className="return-records"
      onToggle={e => { if (!e.currentTarget.open) inspector.dismiss() }}>
      <summary>回手与回牌库{returns && ` · ${returns.all.length}`}
        <small>{!live && '上次快照'}{returns && (live ? '新 → 旧' : ' · 新 → 旧')}</small>
      </summary>
      {returns ? <>
        <p><small>仅列随从离场时的控制方、公开牌名和去向，不表示当前位置。</small></p>
        <HistoryList kind="return" key={playScope} entries={returns} name={name} inspector={inspector} />
      </> : <p role="status">回手与回牌库记录无法核对。</p>}
    </details>}
    {tracker.graveyard_history !== undefined && graveyard?.all.length !== 0 && <details className="graveyard-records"
      onToggle={e => { if (!e.currentTarget.open) inspector.dismiss() }}>
      <summary>手牌与牌库入墓{graveyard && ` · ${graveyard.all.length}`}
        <small>{!live && '上次快照'}{graveyard && (live ? '新 → 旧' : ' · 新 → 旧')}</small>
      </summary>
      {graveyard ? <>
        <p><small>有依据时标注弃牌或爆牌，其余只标来源。爆牌不代表手牌已满。此记录不等于复活池。</small></p>
        <HistoryList kind="graveyard" key={playScope} entries={graveyard} name={name} inspector={inspector} />
      </> : <p role="status">手牌与牌库入墓记录无法核对。</p>}
    </details>}
    {shuffles && shuffles.all.length > 0 && <details className="shuffle-records"
      onToggle={e => { if (!e.currentTarget.open) inspector.dismiss() }}>
      <summary>洗入牌库 · {shuffles.all.length}
        <small>{!live && '上次快照 · '}新 → 旧</small>
      </summary>
      <p><small>记录对局中公开的手牌洗回（如可交易）与生成洗入（如疫病、炸弹等）。</small></p>
      <HistoryList kind="shuffle" key={playScope} entries={shuffles} name={name} inspector={inspector} />
    </details>}
    {inspector.popup}
  </section>
}
