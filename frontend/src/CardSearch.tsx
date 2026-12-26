import React, { useEffect, useRef, useState } from 'react'
import { Search, X } from 'lucide-react'
import { FaceSummary } from './CardInspector'
import './cardSearch.css'

type Card = React.ComponentProps<typeof FaceSummary>['face']
type Result = Card[] | 'searching' | 'failed'
type Props = { api: string; serviceId?: string }

export function searchCards(api: string, query: string, publish: (result: Result) => void) {
  const controller = new AbortController()
  const { signal } = controller
  let timeout: ReturnType<typeof setTimeout> | undefined
  const debounce = setTimeout(async () => {
    timeout = setTimeout(() => {
      controller.abort()
      publish('failed')
    }, 3500)
    try {
      const response = await fetch(`${api}/api/knowledge/cards?q=${encodeURIComponent(query)}&limit=12`, {
        signal, cache: 'no-store', redirect: 'error', credentials: 'omit', referrerPolicy: 'no-referrer',
      })
      if (!response.ok) throw new Error()
      const { cards } = await response.json()
      if (!Array.isArray(cards)) throw new Error()
      const matches = cards.slice(0, 12).map(({ card_id, name, text, card_type, cost, attack, health, durability }) => {
        if (typeof card_id !== 'string' || !card_id.trim() ||
            [name, text, card_type].some(v => v != null && typeof v !== 'string') ||
            [cost, attack, health, durability].some(v => v != null && !Number.isSafeInteger(v))) throw new Error()
        return { card_id, name: name || card_id, text: text ?? '', card_type: card_type ?? '',
          cost: cost ?? null, attack: attack ?? null, health: health ?? null, durability: durability ?? null }
      })
      if (!signal.aborted) publish(matches)
    } catch {
      if (!signal.aborted) publish('failed')
    } finally {
      clearTimeout(timeout)
    }
  }, 200)
  return () => {
    clearTimeout(debounce)
    clearTimeout(timeout)
    controller.abort()
  }
}

export function CardMatches({ cards }: { cards: Card[] }) {
  const row = (card: Card) => <li className="list-row" key={card.card_id}><FaceSummary face={card} /></li>
  return <>
    <ul aria-label="本机卡牌匹配结果">{cards.slice(0, 3).map(row)}</ul>
    {cards.length > 3 && <details>
      <summary>更多匹配（另 {cards.length - 3} 张）</summary>
      <ul>{cards.slice(3).map(row)}</ul>
    </details>}
    {cards.length === 12 && <p>最多显示 12 张，输入更完整的名称或效果可缩小范围。</p>}
  </>
}

function Results({ api, query }: { api: string; query: string }) {
  const [result, setResult] = useState<Result>('searching')
  const [attempt, retry] = useState(0)
  useEffect(() => searchCards(api, query, setResult), [api, query, attempt])
  if (result === 'searching') return <p className="search-pending" role="status">正在查找…</p>
  if (result === 'failed' || !result.length) return <div className="search-message">
    <span role="status">{result === 'failed' ? '本机查牌失败' : '本机卡库中没有匹配的卡牌'}</span>
    <button type="button" onClick={() => {
      setResult('searching')
      retry(n => n + 1)
    }}>重新查找</button>
  </div>
  return <CardMatches cards={result} />
}

export function searchResults({ api, serviceId }: Props, value: string) {
  const query = value.trim()
  if (!query) return null
  if (!serviceId?.trim()) return <p role="status">等待本机服务连接后自动查找</p>
  // Remount before requesting, so old rows never appear under a new query or service.
  return <Results key={JSON.stringify([api, serviceId, query])} api={api} query={query} />
}

export function bindCardSearchShortcut(input: HTMLInputElement) {
  if (!window.hsCopilot) return
  const find = (event: KeyboardEvent) => {
    if (event.defaultPrevented || event.isComposing || !event.ctrlKey || event.altKey ||
        event.shiftKey || event.metaKey || event.key.toLowerCase() !== 'f') return
    const target = event.target as HTMLElement | null
    // The pure-tracker and history checkboxes often retain focus after a toggle.
    if (target !== input && (target?.isContentEditable || target?.tagName === 'TEXTAREA' ||
        target?.tagName === 'SELECT' || (target?.tagName === 'INPUT' && (target as HTMLInputElement).type !== 'checkbox'))) return
    event.preventDefault()
    input.focus()
    input.select()
  }
  window.addEventListener('keydown', find)
  return () => window.removeEventListener('keydown', find)
}

export function CardSearch(props: Props) {
  const [value, setValue] = useState('')
  const [composing, setComposing] = useState(false)
  const input = useRef<HTMLInputElement>(null)
  const desktop = typeof window !== 'undefined' && !!window.hsCopilot
  useEffect(() => {
    if (!composing && input.current) return bindCardSearchShortcut(input.current)
  }, [composing])
  const clear = () => {
    setValue('')
    input.current?.focus()
  }
  return <div className="card-search" role="search" aria-label="本机卡库">
    <div className="searchbox"><Search aria-hidden="true" size={17} />
      <input ref={input} role="searchbox" value={value} onChange={event => setValue(event.target.value)}
        aria-keyshortcuts={desktop ? 'Control+F' : undefined}
        onCompositionStart={() => setComposing(true)} onCompositionEnd={() => setComposing(false)}
        onKeyDown={e => {
          if (e.key === 'Escape' && !composing && !e.nativeEvent.isComposing && value) {
            e.preventDefault()
            clear()
          }
        }}
        autoComplete="off" spellCheck={false} aria-label="搜索本机卡牌名称或效果" placeholder="搜索本机卡牌名称或效果" />
      {desktop && !value && !composing && <kbd aria-hidden="true">Ctrl+F</kbd>}
      {value && <button type="button" aria-label="清除搜索" title="清除搜索 (Esc)" onClick={clear}>
        <X size={15} aria-hidden="true" />
      </button>}
    </div>
    {!composing && searchResults(props, value)}
  </div>
}
