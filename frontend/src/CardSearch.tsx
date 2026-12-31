import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Search, X } from 'lucide-react'
import { FaceSummary } from './CardInspector'
import './cardSearch.css'

type Card = React.ComponentProps<typeof FaceSummary>['face']
type Result = Card[] | 'searching' | 'failed'
type Props = { api: string; serviceId?: string }
export type SearchFilters = {
  constructedOnly?: boolean
  collectible?: boolean
  cardClass?: string
  cardType?: string
  cost?: string
}

const searchClasses: Record<string, string> = {
  NEUTRAL: '中立', DEATHKNIGHT: '死亡骑士', DEMONHUNTER: '恶魔猎手', DRUID: '德鲁伊',
  HUNTER: '猎人', MAGE: '法师', PALADIN: '圣骑士', PRIEST: '牧师',
  ROGUE: '潜行者', SHAMAN: '萨满祭司', WARLOCK: '术士', WARRIOR: '战士',
}
const searchTypes: Record<string, string> = {
  MINION: '随从', SPELL: '法术', WEAPON: '武器', HERO: '英雄', LOCATION: '地标',
}

function buildSearchUrl(api: string, query: string, filters?: SearchFilters) {
  let url = `${api}/api/knowledge/cards?q=${encodeURIComponent(query)}&limit=12`
  if (!filters) return url
  if (filters.constructedOnly) url += '&constructed_only=true'
  if (filters.collectible) url += '&collectible=true'
  if (filters.cardClass) url += `&card_class=${encodeURIComponent(filters.cardClass)}`
  if (filters.cardType) url += `&card_type=${encodeURIComponent(filters.cardType)}`
  if (filters.cost !== undefined && filters.cost !== '') url += `&cost=${encodeURIComponent(filters.cost)}`
  return url
}

export function searchCards(api: string, query: string, publish: (result: Result) => void, filters?: SearchFilters) {
  const controller = new AbortController()
  const { signal } = controller
  let timeout: ReturnType<typeof setTimeout> | undefined
  const debounce = setTimeout(async () => {
    timeout = setTimeout(() => {
      controller.abort()
      publish('failed')
    }, 3500)
    try {
      const response = await fetch(buildSearchUrl(api, query, filters), {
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

function Results({ api, query, filters }: { api: string; query: string; filters?: SearchFilters }) {
  const [result, setResult] = useState<Result>('searching')
  const [attempt, retry] = useState(0)
  const filterKey = JSON.stringify(filters ?? null)
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => searchCards(api, query, setResult, filters), [api, query, filterKey, attempt])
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

export function searchResults({ api, serviceId }: Props, value: string, filters?: SearchFilters) {
  const query = value.trim()
  const hasFilters = !!(filters && (filters.cardClass || filters.cardType || (filters.cost !== undefined && filters.cost !== '')))
  if (!query && !hasFilters) return null
  if (!serviceId?.trim()) return <p role="status">等待本机服务连接后自动查找</p>
  // Remount before requesting, so old rows never appear under a new query or service.
  return <Results key={JSON.stringify([api, serviceId, query, filters ?? null])} api={api} query={query} filters={filters} />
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
  const [constructedOnly, setConstructedOnly] = useState(true)
  const [cardClass, setCardClass] = useState('')
  const [cardType, setCardType] = useState('')
  const [cost, setCost] = useState('')
  const input = useRef<HTMLInputElement>(null)
  const desktop = typeof window !== 'undefined' && !!window.hsCopilot
  useEffect(() => {
    if (!composing && input.current) return bindCardSearchShortcut(input.current)
  }, [composing])
  const clear = () => {
    setValue('')
    input.current?.focus()
  }
  const activeFilters = useMemo<SearchFilters | undefined>(
    () => (constructedOnly || cardClass || cardType || cost !== '')
      ? {
          constructedOnly,
          collectible: constructedOnly,
          cardClass: cardClass || undefined,
          cardType: cardType || undefined,
          cost: cost !== '' ? cost : undefined,
        }
      : undefined,
    [constructedOnly, cardClass, cardType, cost],
  )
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
    <div className="search-filters" aria-label="构筑查牌筛选">
      <label title="排除酒馆战棋、佣兵和不可收藏衍生物">
        <input type="checkbox" checked={constructedOnly} onChange={e => setConstructedOnly(e.target.checked)} />
        仅构筑可收藏
      </label>
      <select aria-label="按职业筛选" value={cardClass} onChange={e => setCardClass(e.target.value)}>
        <option value="">全部职业</option>
        {Object.entries(searchClasses).map(([k, label]) => <option key={k} value={k}>{label}</option>)}
      </select>
      <select aria-label="按类型筛选" value={cardType} onChange={e => setCardType(e.target.value)}>
        <option value="">全部类型</option>
        {Object.entries(searchTypes).map(([k, label]) => <option key={k} value={k}>{label}</option>)}
      </select>
      <select aria-label="按费用筛选" value={cost} onChange={e => setCost(e.target.value)}>
        <option value="">全部费用</option>
        {[0, 1, 2, 3, 4, 5, 6].map(n => <option key={n} value={String(n)}>{n} 费</option>)}
        <option value="7">7+ 费</option>
      </select>
    </div>
    {!composing && searchResults(props, value, activeFilters)}
  </div>
}
