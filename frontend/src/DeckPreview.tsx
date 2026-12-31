import { useEffect, useRef, useState } from 'react'
import { ReferencePicker } from './MatchReference'
import { isDeckCode, LIBRARY_KEY, readVersions, removeVersion, saveVersion, type SavedDeck } from './deckVersions'
import './deckPreview.css'

type DeckRow = {
  dbf_id: number
  owner_dbf_id: number | null
  count: number
  status: 'mapped' | 'missing' | 'ambiguous'
  name: string | null
  cost: number | null
}

type Preview = {
  format: 'standard' | 'wild'
  hero_dbf_id: number
  size: number
  cards: DeckRow[]
  sideboard: DeckRow[]
  mapped: number
  missing: number
  ambiguous: number
}

export function singleDeckCode(text: string) {
  if (text.length > 16384) throw new Error('内容过长，请只粘贴套牌码。')
  const lines = text.split(/[\r\n]/).map(line => line.trim()).filter(line => line && !line.startsWith('#'))
  if (lines.length !== 1 || !isDeckCode(lines[0])) {
    throw new Error('请粘贴一个套牌码，或包含该牌码的游戏导出文本。')
  }
  return lines[0]
}

const validId = (id: number) => Number.isSafeInteger(id) && id > 0 && id < 2 ** 31

function validRows(rows: DeckRow[], owners?: Set<number>) {
  const seen = new Set<string>()
  return rows.every(row => {
    if (!row || !validId(row.dbf_id) || ![1, 2].includes(row.count)
      || !['mapped', 'missing', 'ambiguous'].includes(row.status)
      || !(row.name === null || typeof row.name === 'string')
      || !(row.cost === null || Number.isFinite(row.cost))) return false
    const owner = row.owner_dbf_id
    if (owners ? owner == null || !owners.has(owner) : owner !== null) return false
    const key = owner + '/' + row.dbf_id
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })
}

function validPreview(data: Preview) {
  if (!['standard', 'wild'].includes(data?.format) || ![30, 40].includes(data.size)
    || !validId(data.hero_dbf_id) || !Array.isArray(data.cards) || !Array.isArray(data.sideboard)
    || !validRows(data.cards) || !validRows(data.sideboard, new Set(data.cards.map(row => row.dbf_id)))) return false
  const totals = { mapped: 0, missing: 0, ambiguous: 0 }
  for (const row of data.cards) totals[row.status] += row.count
  return totals.mapped === data.mapped && totals.missing === data.missing && totals.ambiguous === data.ambiguous
    && totals.mapped + totals.missing + totals.ambiguous === data.size
}

export async function requestPreview(api: string, text: string, signal: AbortSignal): Promise<Preview> {
  const deckstring = singleDeckCode(text)
  const response = await fetch(api + '/api/deck/preview', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    redirect: 'error', cache: 'no-store', signal, body: JSON.stringify({ deckstring }),
  })
  if (response.status === 422) {
    const { detail } = await response.json()
    throw new Error(typeof detail === 'string' ? detail : '套牌码无效。')
  }
  if (!response.ok) throw new Error('本机服务暂时无法读取牌码。')
  const data = await response.json()
  if (!validPreview(data)) throw new Error('无法确认套牌信息。')
  return data
}

function RowList({ rows, owners = [] }: { rows: DeckRow[]; owners?: DeckRow[] }) {
  const sorted = [...rows].sort((a, b) =>
    (a.cost ?? Infinity) - (b.cost ?? Infinity) || a.dbf_id - b.dbf_id)
  const ownerName = (id: number) => owners.find(card => card.dbf_id === id && card.status === 'mapped')?.name || `#${id}`
  return <ul>{sorted.map(row =>
    <li key={`${row.owner_dbf_id}-${row.dbf_id}`}>
      <span>{row.status === 'mapped' ? row.cost ?? '—' : '—'}</span>
      <span>{row.status === 'mapped' && row.name ? row.name : `#${row.dbf_id}`}
        {row.status !== 'mapped' && <small>{row.status === 'missing' ? '未收录' : '编号冲突'}</small>}
        {row.owner_dbf_id != null && <small>所属主牌 {ownerName(row.owner_dbf_id)}</small>}
      </span>
      <b>×{row.count}</b>
    </li>)}</ul>
}

function ManaCurve({ rows }: { rows: DeckRow[] }) {
  const buckets = Array.from({ length: 8 }, () => 0)
  for (const row of rows) {
    if (row.status !== 'mapped' || row.cost == null) continue
    const idx = Math.max(0, Math.min(7, Math.floor(row.cost)))
    buckets[idx] += row.count
  }
  const peak = Math.max(1, ...buckets)
  if (buckets.every(n => n === 0)) return null
  return <div className="mana-curve" aria-label="法力曲线">
    {buckets.map((count, idx) => <div key={idx} className="curve-col" title={`${idx === 7 ? '7+' : idx} 费：${count} 张`}>
      <small>{count || ''}</small>
      <div className="curve-bar"><i style={{ height: `${Math.round((count / peak) * 100)}%` }} /></div>
      <span>{idx === 7 ? '7+' : idx}</span>
    </div>)}
  </div>
}

export function DeckList({ deck }: { deck: Preview }) {
  return <div className="deck-result">
    <h3>{deck.format === 'standard' ? '标准' : '狂野'} · {deck.size} 张 <small>英雄 #{deck.hero_dbf_id}</small></h3>
    <p>主牌已映射 {deck.mapped} · 缺失 {deck.missing} · 冲突 {deck.ambiguous}</p>
    <ManaCurve rows={deck.cards} />
    <div className="deck-preview-scroll" tabIndex={0} aria-label="主牌列表">
      <RowList rows={deck.cards} />
    </div>
    {!!deck.sideboard.length && <>
      <h4>备牌 · 不计入主牌库</h4>
      <div className="deck-preview-scroll" tabIndex={0} aria-label="备牌列表">
        <RowList rows={deck.sideboard} owners={deck.cards} />
      </div>
    </>}
  </div>
}

export function DeckPreview({ api }: { api: string }) {
  const [text, setText] = useState('')
  const [deck, setDeck] = useState<Preview>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [versions, setVersions] = useState<SavedDeck[]>([])
  const [selected, setSelected] = useState<SavedDeck>()
  const [name, setName] = useState('')
  const [writing, setWriting] = useState(false)
  const [confirmRemove, setConfirmRemove] = useState(false)
  const [storageError, setStorageError] = useState('')
  const [notice, setNotice] = useState('')
  const current = useRef<AbortController | null>(null)
  function cancel() {
    current.current?.abort()
    current.current = null
  }
  useEffect(() => {
    const refresh = () => {
      try {
        setVersions(readVersions())
        setStorageError('')
      } catch (e) {
        setVersions([])
        setStorageError(e instanceof Error ? e.message : '无法读取已存版本。')
      }
    }
    const changed = (event: StorageEvent) => {
      if (event.key !== null && event.key !== LIBRARY_KEY) return
      resetPreview()
      setSelected(undefined)
      refresh()
      setNotice('其他窗口更新了套牌，请重新选择或校验。')
    }
    refresh()
    window.addEventListener('storage', changed)
    return () => {
      cancel()
      window.removeEventListener('storage', changed)
    }
  }, [])
  function resetPreview() {
    cancel()
    setBusy(false)
    setError('')
    setStorageError('')
    setDeck(undefined)
    setConfirmRemove(false)
    setNotice('')
  }
  function edit(value: string) {
    resetPreview()
    setText(value)
  }
  function choose(id: number) {
    const entry = versions.find(row => row.id === id)
    setSelected(entry)
    if (entry) void check(entry.code)
    else resetPreview()
  }
  async function updateLibrary() {
    setWriting(true)
    setNotice('')
    setStorageError('')
    try {
      if (selected && confirmRemove) {
        setVersions(await removeVersion(selected))
        resetPreview()
        setSelected(undefined)
        setNotice('已移除该版本。')
      } else if (!selected && deck) {
        setVersions(await saveVersion(name, singleDeckCode(text)))
        setNotice('已保存到当前设备。')
      }
    } catch (e) {
      setStorageError(e instanceof Error ? e.message : '套牌版本操作失败。')
    } finally {
      setWriting(false)
      setConfirmRemove(false)
    }
  }
  async function check(value: string) {
    resetPreview()
    const controller = current.current = new AbortController()
    const timeout = setTimeout(() => controller.abort(), 6000)
    setBusy(true)
    try {
      const result = await requestPreview(api, value, controller.signal)
      if (current.current !== controller) return
      if (controller.signal.aborted) throw new Error('请求超时，请重试。')
      setDeck(result)
    } catch (e) {
      if (current.current === controller) {
        setError(e instanceof Error && e.name === 'Error' ? e.message : '请检查本机服务连接后重试。')
      }
    } finally {
      clearTimeout(timeout)
      if (current.current === controller) {
        current.current = null
        setBusy(false)
      }
    }
  }
  const referenceCode = deck && deck.mapped === deck.size ? selected?.code ?? singleDeckCode(text) : undefined
  return <details className="deck-preview">
    <summary>粘贴套牌码 <small>标准 / 狂野 · 30 或 40 张{versions.length > 0 && ` · 已存 ${versions.length} 版`}</small></summary>
    <div className="deck-preview-body">
      <div>
        {!!versions.length && <label className="version-field">本机套牌
          <select value={selected?.id ?? 0} disabled={writing} onChange={e => choose(Number(e.target.value))}>
            <option value="0">粘贴新套牌 / 返回草稿</option>
            {versions.map(row => <option value={row.id} key={row.id}>#{row.id} · {row.name}</option>)}
          </select>
        </label>}
        <textarea aria-label={selected ? '已保存的套牌码' : '套牌码或游戏导出文本'} rows={4}
          value={selected?.code ?? text} readOnly={!!selected || writing} spellCheck={false}
          placeholder="粘贴一个套牌码，或游戏里复制的整段套牌文本"
          onChange={event => edit(event.target.value)} />
        <div className="button-row">
          <button className="primary-btn" disabled={(!selected && !text.trim()) || busy || writing}
            onClick={() => void check(selected?.code ?? text)}>
            {busy ? '校验中…' : selected ? '重新校验' : '校验并预览'}
          </button>
          {selected ? <>
            <button className="ghost-btn" disabled={writing} onClick={() => choose(0)}>返回草稿</button>
            <button className="ghost-btn" disabled={writing} onClick={() => setConfirmRemove(!confirmRemove)}>
              {confirmRemove ? '取消移除' : '移除'}
            </button>
          </> : <button className="ghost-btn" disabled={!text || writing} onClick={() => { edit(''); setName('') }}>清空</button>}
        </div>
        {selected && confirmRemove && <button className="ghost-btn remove-version" disabled={writing}
          onClick={() => void updateLibrary()}>确认移除 #{selected.id} · {selected.name}</button>}
        {deck && !selected && <div className="save-version">
          <div className="version-field">
            <input aria-label="本机版本名称" value={name} maxLength={24} disabled={writing}
              onChange={e => setName(e.target.value)} placeholder="版本名，如 节奏法 · 第二版" />
            <button className="ghost-btn" disabled={!name.trim() || writing} onClick={() => void updateLibrary()}>保存版本</button>
          </div>
          <p>仅在当前应用资料中保存版本号、名称和牌码，最多 60 版。</p>
        </div>}
        {notice && <p role="status">{notice}</p>}
        {storageError && <p role="alert">{storageError}</p>}
        <p>仅在本机校验牌码结构，不判断当前环境合法性。预览不会更换本局牌表或影响抽牌概率。</p>
        {error && <p role="alert">{error}</p>}
        {deck && deck.mapped !== deck.size && <p>主牌全部映射后才可手选。</p>}
        <ReferencePicker key={referenceCode ?? 'auto'} code={referenceCode} />
      </div>
      {deck && <DeckList deck={deck} />}
    </div>
  </details>
}
