import React, { useEffect, useId, useRef, useState } from 'react'
import { Castle, ChessKnight, Crown, Sparkles, Sword, Zap } from 'lucide-react'
import { TypeLandscape } from './TypeLandscape'
import './cardInspector.css'

type CardFace = {
  card_id: string; name: string; card_type: string; text: string
  attack: number | null; health: number | null; cost: number | null; durability: number | null
}
const types: Record<string, string> = {
  MINION: '随从', SPELL: '法术', WEAPON: '武器', HERO: '英雄', HERO_POWER: '英雄技能', LOCATION: '地标',
}
const symbols = new Map([
  ['MINION', ChessKnight], ['SPELL', Sparkles], ['WEAPON', Sword],
  ['HERO', Crown], ['HERO_POWER', Zap], ['LOCATION', Castle],
])

export async function cardFace(id: string, signal: AbortSignal): Promise<CardFace | null> {
  const response = await fetch('http://127.0.0.1:8765/api/knowledge/card-face', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ card_id: id }), signal, redirect: 'error',
    cache: 'no-store', credentials: 'omit', referrerPolicy: 'no-referrer',
  })
  if (response.status === 404) return null
  if (!response.ok) throw new Error()
  const face = await response.json()
  if (face?.card_id !== id || typeof face.name !== 'string' || typeof face.text !== 'string' ||
      typeof face.card_type !== 'string' || [face.cost, face.attack, face.health, face.durability]
        .some(v => v !== null && !Number.isSafeInteger(v))) throw new Error()
  return face
}

export function FaceSummary({ face }: { face: CardFace }) {
  const text = face.text.replace(/\[x\]|<\/?(?:b|i)>/gi, '').replace(/<br\s*\/?>/gi, '\n').trim()
  return <>
    <header><b>{face.cost ?? '—'} 费</b><strong>{face.name || face.card_id}</strong>
      <small>{types[face.card_type.toUpperCase()] || face.card_type}</small></header>
    <div className="face-stats">
      {face.attack != null && <span>攻击 {face.attack}</span>}
      {face.health != null && <span>生命 {face.health}</span>}
      {face.durability != null && <span>耐久 {face.durability}</span>}
    </div>
    <div className="face-text">{text || '本地卡表未提供效果文本'}</div>
    <footer>基础卡面 · {face.card_id}</footer>
  </>
}

type Target = {
  card: string; label: string; source: string; scope: string; anchor: HTMLButtonElement; pinned: boolean
}

function Popup({ target, dismiss, id }: { target: Target; dismiss: () => void; id: string }) {
  const [face, setFace] = useState<CardFace>()
  const [hint, setHint] = useState('')
  const panel = useRef<HTMLElement>(null)
  const { anchor, card, pinned } = target
  // Promoting a preview to a dialog must not restart the local lookup.
  useEffect(() => {
    const controller = new AbortController()
    const show = window.setTimeout(async () => {
      if (!anchor.isConnected) return
      setHint('读取本机卡库…')
      const timer = window.setTimeout(() => controller.abort(), 2500)
      try {
        const next = await cardFace(card, controller.signal)
        if (controller.signal.aborted) return
        if (next) setFace(next)
        else setHint('本机卡库未收录此编号')
      } catch {
        setHint('未能读取卡面，请检查本机服务。')
      } finally {
        clearTimeout(timer)
      }
    }, 150)
    return () => {
      clearTimeout(show)
      controller.abort()
    }
  }, [anchor, card])
  useEffect(() => {
    const escape = (e: KeyboardEvent) => { if (e.key === 'Escape') dismiss() }
    const scroll = (e: Event) => { if (e.target !== panel.current) dismiss() }
    // Only a tooltip depends on the anchor's coordinates. A fixed dialog
    // reflows with the window, even if resize arrives before the card loads.
    const keyboard = !pinned && anchor.matches(':focus-visible')
    const frame = requestAnimationFrame(() => {
      window.addEventListener('scroll', scroll, true)
      // A resize queued before Tab may arrive alongside the focus scroll.
      if (keyboard) window.addEventListener('resize', dismiss)
    })
    window.addEventListener('keydown', escape)
    window.addEventListener('blur', dismiss)
    if (!pinned && !keyboard) window.addEventListener('resize', dismiss)
    return () => {
      window.removeEventListener('keydown', escape)
      window.removeEventListener('blur', dismiss)
      window.removeEventListener('resize', dismiss)
      cancelAnimationFrame(frame)
      window.removeEventListener('scroll', scroll, true)
    }
  }, [anchor, pinned, dismiss])
  useEffect(() => {
    if (pinned && hint) panel.current?.focus({ preventScroll: true })
  }, [pinned, hint])
  if ((!face && !hint) || !anchor.isConnected) return null
  const { top, bottom } = anchor.getBoundingClientRect()
  const below = innerHeight - bottom >= top
  const style = below ? { top: bottom + 7 } : { bottom: innerHeight - top + 7 }
  return <aside ref={panel} role={pinned ? 'dialog' : 'tooltip'} id={id} aria-label={target.label}
    tabIndex={pinned ? 0 : undefined} className="card-face"
    onBlur={e => { if (!e.currentTarget.contains(e.relatedTarget)) dismiss() }}
    style={pinned ? undefined : { ...style, maxHeight: Math.max(0, (below ? innerHeight - bottom : top) - 14) }}>
    {pinned && <button className="close-face" type="button" onClick={dismiss}>收起</button>}
    {face ? <FaceSummary face={face} /> : <><strong>{target.label}</strong><div>{hint}</div></>}
    {!pinned && <small className="face-hint">点击牌名可展开</small>}
  </aside>
}

// Mount only one inspector, even when a player moves from the keyboard to the mouse.
export function useCardInspector(scope: string, illustrated = true) {
  const id = useId()
  const [target, setTarget] = useState<Target>()
  const dismiss = React.useCallback(() => setTarget(undefined), [])
  useEffect(() => { setTarget(t => t?.scope === scope ? t : undefined) }, [scope])

  function label(card: string, name: string, source = 'deck', copies = 1, kind?: string) {
    const KindIcon = kind ? symbols.get(kind) : undefined
    const active = target?.scope === scope && target.card === card && target.source === source
    const show = (event: React.SyntheticEvent<HTMLButtonElement>) => {
      const pinned = event.type === 'click'
      if (pinned || (!active && !target?.pinned)) {
        setTarget({ card, source, scope, label: name, anchor: event.currentTarget, pinned })
      }
    }
    const hide = (event: React.SyntheticEvent<HTMLButtonElement>) => {
      const anchor = event.currentTarget
      setTarget(t => !t?.pinned && t?.anchor === anchor ? undefined : t)
    }
    return <button type="button" className="card-label" title={!active && source === 'deck' ? name : undefined}
      aria-label={KindIcon && kind ? `${name} · ${types[kind]}` : undefined}
      aria-describedby={active ? id : undefined}
      onMouseEnter={show} onMouseLeave={hide} onFocus={show} onBlur={hide} onClick={show}>
      {KindIcon && kind ? <>
        <span className="printed-name">{name}</span>
        <span className="printed-type" data-kind={kind} aria-hidden="true">
          {illustrated && <TypeLandscape kind={kind} card={card} />}
          <span><KindIcon size={14} /></span>
        </span>
      </> : name + (copies > 1 ? ' ×' + copies : '')}
    </button>
  }
  const popup = target?.scope === scope && <Popup key={JSON.stringify([target.source, target.card])}
    target={target} id={id} dismiss={dismiss} />
  return { label, popup, dismiss }
}
