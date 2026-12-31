import { useState } from 'react'

export async function importCardFile(api: string, file: File, patch: string, replace = false) {
  const cards = JSON.parse(await file.text())
  if (!Array.isArray(cards) || !cards.length) throw new Error('请选择非空 HearthstoneJSON 卡牌数组')
  const payload = replace ? { cards, patch: patch.trim(), replace: true } : { cards, patch: patch.trim() }
  const body = JSON.stringify(payload)
  if (typeof window !== 'undefined' && window.hsCopilot) {
    const { ok, result } = await window.hsCopilot.importCards(body)
    if (!ok || !result.imported) throw new Error(result.detail || '导入失败')
    return result.imported
  }
  const response = await fetch(api + '/api/knowledge/cards/import', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Card-Import': 'local' },
    body,
    redirect: 'error',
  })
  const result = await response.json()
  if (!response.ok) throw new Error(result.detail || '导入失败')
  return result.imported
}

export function CardImport({ api, onImported, disabled }: {
  api: string; onImported?: () => void; disabled?: boolean
}) {
  const [file, setFile] = useState<File>()
  const [patch, setPatch] = useState('')
  const [replace, setReplace] = useState(false)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  async function submit() {
    if (!file || busy || disabled) return
    setBusy(true)
    setMessage('正在导入…')
    try {
      const count = await importCardFile(api, file, patch, replace)
      setMessage(`已导入 ${count} 张牌`)
      onImported?.()
    } catch (error) {
      setMessage(error instanceof SyntaxError ? 'JSON 格式错误' :
        error instanceof TypeError ? '请检查服务连接和文件权限' :
        error instanceof Error ? error.message : '导入失败')
    } finally {
      setBusy(false)
    }
  }
  return <details>
    <summary>导入本地卡表</summary>
    <p className="muted">选择 HearthstoneJSON 单语言文件（推荐完整 <code>cards.json</code>，包含衍生物、幸运币与生成牌；仅 <code>cards.collectible.json</code> 会缺少衍生卡面）。</p>
    <input type="file" accept=".json,application/json" aria-label="本地卡表" disabled={busy}
      onChange={event => { setFile(event.target.files?.[0]); setMessage('') }} />
    <label className="replace-catalog">
      <input type="checkbox" checked={replace} disabled={busy} onChange={e => setReplace(e.target.checked)} />
      清空旧卡库并重新导入（跨补丁 dbfId 变更冲突时勾选）
    </label>
    <div className="form-row">
      <input aria-label="卡表版本" placeholder="版本（留空表示未知）" maxLength={64} disabled={busy}
        value={patch} onChange={event => setPatch(event.target.value)} />
      <button disabled={!file || busy || disabled} onClick={() => void submit()}>导入</button>
    </div>
    <small role="status">{message}</small>
  </details>
}
