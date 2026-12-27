import { isDeckCode } from './deckVersions'

export type ReferenceStamp = { service_id: string; state_revision: number }
export type ReferenceChange = ReferenceStamp & { deckstring: string | null }
export type ReferenceState = ReferenceStamp & {
  active: boolean
  eligible: boolean
  reason: string | null
  turn: number
  cards: { card_id: string; remaining: number; name: string; cost: number | null; card_type?: string }[]
}

const validStamp = (stamp: ReferenceStamp) => typeof stamp?.service_id === 'string' &&
  /^[0-9a-f]{32}$/.test(stamp.service_id) && Number.isSafeInteger(stamp.state_revision) && stamp.state_revision >= 0

function validState(state: ReferenceState, change?: ReferenceChange) {
  if (!validStamp(state) || typeof state.active !== 'boolean' || typeof state.eligible !== 'boolean' ||
      !Number.isSafeInteger(state.turn) || state.turn < 0 || !Array.isArray(state.cards) ||
      (state.eligible ? state.reason !== null : typeof state.reason !== 'string' || !state.reason.trim()) ||
      ((!state.active || !state.eligible) && state.cards.length)) return false
  if (change && (change.service_id !== state.service_id || change.state_revision > state.state_revision ||
      state.active !== (change.deckstring !== null))) return false
  const ids = new Set<string>()
  let total = 0
  for (const card of state.cards) {
    if (typeof card?.card_id !== 'string' || !card.card_id.trim() || ids.has(card.card_id) ||
        !Number.isSafeInteger(card.remaining) || card.remaining <= 0 || typeof card.name !== 'string' ||
        (card.cost !== null && !Number.isSafeInteger(card.cost))) return false
    ids.add(card.card_id)
    total += card.remaining
    if (total > 100) return false
  }
  return true
}

async function request(change?: ReferenceChange) {
  if (window.hsCopilot) return window.hsCopilot.deckReference(change)
  if (!['http://127.0.0.1:5173', 'http://localhost:5173'].includes(window.location.origin)) return null
  const response = await fetch('http://127.0.0.1:8765/api/tracker/reference', {
    headers: { 'Content-Type': 'application/json', 'X-Local-Reference': 'local' },
    redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(3000),
    credentials: 'omit', referrerPolicy: 'no-referrer',
    ...(change ? { method: 'POST', body: JSON.stringify(change) } : {}),
  })
  if (!response.ok && ![409, 422].includes(response.status)) return null
  return { ok: response.ok, result: await response.json() }
}

export async function deckReference(change?: ReferenceChange): Promise<ReferenceState> {
  if (change !== undefined && (!validStamp(change) || Object.keys(change).length !== 3 ||
      (change.deckstring !== null && !isDeckCode(change.deckstring)))) throw new Error('请重新校验套牌和局面。')
  const reply = await request(change).catch(() => null) as { ok: boolean; result: ReferenceState & { detail?: string } } | null
  if (reply?.ok === false && typeof reply.result?.detail === 'string') throw new Error(reply.result.detail)
  if (reply?.ok !== true || !validState(reply.result, change)) throw new Error('无法确认本局参考牌表，请刷新。')
  return reply.result
}
