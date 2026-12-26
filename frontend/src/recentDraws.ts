import { useEffect, useState } from 'react'

export type DrawEvent = { seq: number; card_id: string }
type DrawWindow = { scope: string; seen: number; active: (DrawEvent & { until: number })[] }

export function drawScope(live: boolean, service?: string, match?: string | null, epoch?: number | null) {
  // Compact logs need not name a match. Every adapter reset advances its epoch.
  return live && service && epoch != null && Number.isSafeInteger(epoch) && epoch > 0
    ? JSON.stringify([service, match ?? null, epoch]) : undefined
}

function valid(events: DrawEvent[] | undefined): events is DrawEvent[] {
  return Array.isArray(events) && events.length <= 10 && events.every((event, i) =>
    Number.isSafeInteger(event?.seq) && event.seq > (i ? events[i - 1].seq : 0) &&
    typeof event.card_id === 'string' && !!event.card_id.trim())
}

export function advanceDraws(previous: DrawWindow | undefined, scope: string | undefined,
                             events: DrawEvent[] | undefined, now: number): DrawWindow | undefined {
  if (!scope || !valid(events)) return undefined
  const latest = events.length ? events[events.length - 1].seq : 0
  // A socket snapshot is a rolling history, including draws before we connected.
  if (previous?.scope !== scope) return { scope, seen: latest, active: [] }
  const { seen, active } = previous
  if (latest <= seen && (!active.length || active[0].until > now)) return previous
  const fresh = events.filter(event => event.seq > seen)
    .map(({ seq, card_id }) => ({ seq, card_id, until: now + 4000 }))
  return { scope, seen: Math.max(latest, seen), active: active.filter(e => e.until > now).concat(fresh) }
}

export function useRecentDraws(scope: string | undefined, events: DrawEvent[] | undefined): DrawEvent[] {
  const [draws, setDraws] = useState<DrawWindow>()
  useEffect(() => {
    const next = advanceDraws(draws, scope, events, performance.now())
    if (next !== draws) setDraws(next)
  }, [scope, events, draws])
  const deadline = draws?.active[0]?.until
  useEffect(() => {
    if (deadline == null) return
    const timer = window.setTimeout(() => {
      const now = Math.max(deadline, performance.now())
      setDraws(current => current && { ...current, active: current.active.filter(e => e.until > now) })
    }, Math.ceil(deadline - performance.now()))
    return () => window.clearTimeout(timer)
  }, [deadline])
  if (!scope || draws?.scope !== scope || !valid(events)) return []
  return draws.active.map(({ seq, card_id }) => ({ seq, card_id }))
}
